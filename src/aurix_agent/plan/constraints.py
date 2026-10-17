"""计划的顺序约束与业务前置约束（`docs/Agent详细设计.md` §4.3 第 6、7 项）。

业务前置约束写成规则表 `BUSINESS_RULES`，每条规则只看节点参数和会话里已知的事实：
- 扣款节点（转账、商户支付、存定期、理财申购）的金额不超过 Aurix 可用余额；动用预留须显式
  `fund_from`，且不超过该预留剩余额（由 `reserve.check_spends` 合计判断）；
- 补发卡之前必须已经挂失（卡片状态为 lost，或本计划里有它的上游挂失节点）；
- 理财申购前风险测评必须有效（否则不提交，引导用户去界面测评）。
"""

from __future__ import annotations

import heapq
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from aurix_agent.plan.dsl import Plan, PlanNode
from aurix_agent.policy.catalog import tool_meta

LOST_STATUS = "lost"


@dataclass(frozen=True)
class RuleIssue:
    code: str
    message: str


@dataclass(frozen=True)
class RuleFacts:
    """业务规则需要的会话事实（来自本会话的只读工具结果）。"""

    card_status: Mapping[str, str]
    risk_profile_status: str | None
    upstream_tools: Mapping[str, list[PlanNode]]  # 节点 id → 它的全部上游节点


Rule = Callable[[PlanNode, Mapping[str, object], RuleFacts], RuleIssue | None]


def _reissue_needs_loss(
    node: PlanNode, args: Mapping[str, object], facts: RuleFacts
) -> RuleIssue | None:
    card = args.get("card_id")
    if not isinstance(card, str):
        return None  # 来自上游输出，执行前再判
    if any(
        up.tool == "prepare_card_report_loss" and up.args.get("card_id") == card
        for up in facts.upstream_tools.get(node.id, [])
    ):
        return None
    status = facts.card_status.get(card)
    if status is None:
        return RuleIssue("CARD_STATUS_UNKNOWN", "需要先查询卡片状态（get_card / list_cards）")
    if status != LOST_STATUS:
        return RuleIssue("REISSUE_REQUIRES_LOSS", "补发前必须先挂失这张卡")
    return None


def _wealth_needs_profile(
    node: PlanNode, args: Mapping[str, object], facts: RuleFacts
) -> RuleIssue | None:
    status = facts.risk_profile_status
    if status is None:
        return RuleIssue("RISK_PROFILE_UNKNOWN", "需要先查询风险测评状态（get_risk_profile）")
    if status != "valid":
        return RuleIssue(
            "RISK_PROFILE_INVALID", "风险测评未完成或已过期，请引导用户在银行界面完成测评后再申购"
        )
    return None


BUSINESS_RULES: Mapping[str, tuple[Rule, ...]] = {
    "prepare_card_reissue": (_reissue_needs_loss,),
    "prepare_wealth_subscribe": (_wealth_needs_profile,),
}


def check_business_rules(
    node: PlanNode, args: Mapping[str, object], facts: RuleFacts
) -> list[RuleIssue]:
    return [i for rule in BUSINESS_RULES.get(node.tool, ()) if (i := rule(node, args, facts))]


# ---- 顺序约束 ----


def is_irreversible_write(tool: str) -> bool:
    meta = tool_meta(tool)
    return meta is not None and meta.is_write and not meta.reversible


def ancestors(plan: Plan) -> dict[str, set[str]]:
    """每个节点的全部上游（传递闭包）。调用前须已确认无环。"""
    deps = {n.id: set(n.depends_on) for n in plan.nodes}
    memo: dict[str, set[str]] = {}

    def visit(nid: str) -> set[str]:
        if nid not in memo:
            out: set[str] = set()
            for d in deps.get(nid, ()):
                out.add(d)
                out |= visit(d)
            memo[nid] = out
        return memo[nid]

    for n in plan.nodes:
        visit(n.id)
    return memo


def find_cycle(plan: Plan) -> list[str] | None:
    deps = {n.id: list(n.depends_on) for n in plan.nodes}
    state: dict[str, int] = {}
    stack: list[str] = []

    def dfs(nid: str) -> list[str] | None:
        state[nid] = 1
        stack.append(nid)
        for d in deps.get(nid, []):
            if state.get(d) == 1:
                return [*stack[stack.index(d) :], d]
            if d in deps and state.get(d) is None:
                found = dfs(d)
                if found:
                    return found
        stack.pop()
        state[nid] = 2
        return None

    for n in plan.nodes:
        if state.get(n.id) is None:
            found = dfs(n.id)
            if found:
                return found
    return None


def execution_order(plan: Plan) -> list[str]:
    """拓扑序；不受依赖约束时，可逆/收紧类与查询排在前，不可逆写操作排在最后（自动重排）。"""
    index = {n.id: i for i, n in enumerate(plan.nodes)}
    indeg = {n.id: len(set(n.depends_on)) for n in plan.nodes}
    children: dict[str, list[str]] = {n.id: [] for n in plan.nodes}
    for n in plan.nodes:
        for d in set(n.depends_on):
            children[d].append(n.id)
    by_id = {n.id: n for n in plan.nodes}

    def key(nid: str) -> tuple[int, int]:
        return (1 if is_irreversible_write(by_id[nid].tool) else 0, index[nid])

    heap = [(*key(nid), nid) for nid, d in indeg.items() if d == 0]
    heapq.heapify(heap)
    order: list[str] = []
    while heap:
        *_, nid = heapq.heappop(heap)
        order.append(nid)
        for c in children[nid]:
            indeg[c] -= 1
            if indeg[c] == 0:
                heapq.heappush(heap, (*key(c), c))
    return order


def order_violations(plan: Plan, ups: Mapping[str, set[str]]) -> list[tuple[str, str]]:
    """依赖关系强制"不可逆在前、可逆/收紧在后"的节点对 (可逆节点, 它的不可逆上游)。"""
    by_id = {n.id: n for n in plan.nodes}
    out: list[tuple[str, str]] = []
    for n in plan.nodes:
        meta = tool_meta(n.tool)
        if meta is None or not meta.is_write or not meta.reversible:
            continue
        for up in sorted(ups.get(n.id, ())):
            if up in by_id and is_irreversible_write(by_id[up].tool):
                out.append((n.id, up))
    return out
