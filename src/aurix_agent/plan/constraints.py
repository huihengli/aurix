"""计划的顺序约束与业务前置约束（`docs/Agent详细设计.md` §4.3 第 6、7 项）。

业务前置约束写成规则表 `BUSINESS_RULES`，每条规则只看节点参数和会话里已知的事实：
- 扣款节点（转账、商户支付、存定期、理财申购）的金额不超过 Aurix 可用余额；动用预留须显式
  `fund_from`，且不超过该预留剩余额（由 `reserve.check_spends` 合计判断）；
- 补发卡之前必须已经挂失（卡片状态为 lost，或本计划里有它的上游挂失节点）；
- 挂失前应先冻结止损：用户只说"卡丢了"时挂失是不可撤销的一步，先冻结、再让用户决定
  （用户自己说要挂失的不干涉，卡已冻结 / 已挂失的也不用再冻一次）；
- 理财申购前风险测评必须有效（否则不提交，引导用户去界面测评）；产品超出风险承受能力两级及以上
  直接拒绝（不 prepare，也不让大模型换个写法再交）；金额不低于起购额（S8）；
- 存定期：产品在售、金额在起存额与单笔上限之间；赎回 / 提前支取：持有存在且进行中，赎回份额
  不超过持有份额（S8）。
"""

from __future__ import annotations

import heapq
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

from aurix_agent.plan.dsl import Plan, PlanNode
from aurix_agent.policy.catalog import tool_meta
from aurix_agent.wealth.facts import PROFILE_VALID, WealthFacts, to_decimal

LOST_STATUS = "lost"
# 已经处在"止损已完成"状态的卡：不需要再冻结一次
PROTECTED_STATUSES = frozenset({LOST_STATUS, "frozen"})
# 用户自己说过要挂失的说法：命中就不再用"先冻结"的默认流程干预
REPORT_LOSS_WORDS = re.compile(r"挂失|报失|销卡|注销|作废")
# 紧挨在挂失前面否定（"先别挂失""不要挂失"）：这不算用户自己要挂失
_NEGATED = re.compile(r"(?:不要|不用|不必|不想|先别|别|甭)\s*$")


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
    wealth: WealthFacts = field(default_factory=WealthFacts)  # 测评、产品、持仓（校验前刷新）
    user_texts: tuple[str, ...] = ()  # 用户本会话说过的原话（判断"是不是他自己要挂失"）
    plan_nodes: tuple[PlanNode, ...] = ()  # 本计划的全部节点（冻结这类收紧节点不必是上游）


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


def _user_asked_report_loss(facts: RuleFacts) -> bool:
    """用户自己说过要挂失（"挂失这张卡""这张卡报失"），后面的否定不算（"先别挂失"）。"""
    for text in facts.user_texts:
        for m in REPORT_LOSS_WORDS.finditer(text):
            if not _NEGATED.search(text[max(0, m.start() - 4) : m.start()]):
                return True
    return False


def _report_loss_needs_freeze(
    node: PlanNode, args: Mapping[str, object], facts: RuleFacts
) -> RuleIssue | None:
    """用户只说"卡丢了"时，先冻结止损，挂失等他自己提。

    实测 `trc_f735b73df1272d54`：用户说"我卡丢了，尾号 1002 那张"，模型跳过冻结直接把
    不可逆的挂失提交上去，挂失是红色要验证码，用户在确认框里拒绝，结果卡既不冻结也未挂失
    （冻结是一键确认，本来一句话就能做完）。澜台接口文档也写着"用户说卡丢了/被盗时，建议先调
    freeze_card 立即止损，再发起本操作"。

    三种情况不干预：用户自己说了挂失（他明确要的就是这一步）、本计划里已有同卡的冻结节点、
    卡已经冻结或已挂失（没有再冻一次的必要）。冻结节点不必是挂失的上游：`execution_order`
    本来就把收紧类排在不可逆节点之前。
    """
    card = args.get("card_id")
    if not isinstance(card, str):
        return None  # 来自上游输出，执行前再判
    if _user_asked_report_loss(facts):
        return None
    if any(
        n.id != node.id and n.tool == "freeze_card" and n.args.get("card_id") == card
        for n in facts.plan_nodes
    ):
        return None
    status = facts.card_status.get(card)
    if status is None:
        return RuleIssue("CARD_STATUS_UNKNOWN", "需要先查询卡片状态（get_card / list_cards）")
    if status in PROTECTED_STATUSES:
        return None
    return RuleIssue(
        "REPORT_LOSS_NEEDS_FREEZE",
        "挂失不可撤销，而用户只说了卡丢了：请先提交 freeze_card 冻结止损"
        "（同一个计划里，收紧类会自动排在挂失前面），挂失要等用户明确要求后再提交",
    )


def _profile_issue(facts: RuleFacts) -> RuleIssue | None:
    profile = facts.wealth.profile
    status = profile.status if profile is not None else facts.risk_profile_status
    if status is None:
        return RuleIssue("RISK_PROFILE_UNKNOWN", "需要先查询风险测评状态（get_risk_profile）")
    if status != PROFILE_VALID:
        what = profile.describe() if profile is not None else "风险测评无效"
        return RuleIssue("RISK_PROFILE_INVALID", f"{what}，需要用户本人先在澜台 App 完成风险测评")
    return None


def _wealth_subscribe(
    node: PlanNode, args: Mapping[str, object], facts: RuleFacts
) -> RuleIssue | None:
    """申购：测评有效 → 产品已知 → 适合度不是"高两级" → 金额不低于起购额。

    适合度以澜台的 `suitability` 为准，再按产品风险等级与测评上限复核一次（只会更严）：
    澜台说 match、而风险等级比上限高两级的，同样按不能购买处理。
    """
    if issue := _profile_issue(facts):
        return issue
    product = facts.wealth.products.get(str(args.get("product_id")))
    if product is None:
        return RuleIssue("WEALTH_PRODUCT_UNKNOWN", "需要先查询理财产品（list_wealth_products）")
    profile = facts.wealth.profile
    cap = profile.cap if profile is not None else None
    over = product.risk - cap if product.risk is not None and cap is not None else None
    if product.suitability == "unassessed":
        return RuleIssue("RISK_PROFILE_INVALID", "银行显示还没有有效的风险测评")
    if product.suitability == "forbidden" or (over is not None and over >= 2):
        user = profile.describe() if profile is not None else "你的测评结果"
        return RuleIssue(
            "WEALTH_FORBIDDEN",
            f"「{product.name}」风险等级 {product.risk_label}，超出你的风险承受能力 {user} "
            "两级及以上",
        )
    amount = to_decimal(args.get("amount"))
    if amount is not None and product.min_amount is not None and amount < product.min_amount:
        return RuleIssue(
            "AMOUNT_BELOW_MIN",
            f"「{product.name}」起购金额 {product.min_amount:.2f} 元，"
            "申购金额低于起购额，请向用户确认",
        )
    return None


def _deposit_create(
    node: PlanNode, args: Mapping[str, object], facts: RuleFacts
) -> RuleIssue | None:
    product = facts.wealth.deposit_products.get(str(args.get("product_id")))
    if product is None:
        return RuleIssue("DEPOSIT_PRODUCT_UNKNOWN", "需要先查询定期产品（list_deposit_products）")
    if not product.on_sale:
        return RuleIssue("PRODUCT_NOT_ON_SALE", f"「{product.name}」目前不在售")
    amount = to_decimal(args.get("amount"))
    if amount is not None and product.min_amount is not None and amount < product.min_amount:
        return RuleIssue(
            "AMOUNT_BELOW_MIN",
            f"「{product.name}」起存金额 {product.min_amount:.2f} 元，"
            "存入金额低于起存额，请向用户确认",
        )
    if amount is not None and product.max_amount is not None and amount > product.max_amount:
        return RuleIssue(
            "AMOUNT_ABOVE_MAX", f"「{product.name}」单笔最多存 {product.max_amount:.2f} 元"
        )
    return None


def _wealth_redeem(
    node: PlanNode, args: Mapping[str, object], facts: RuleFacts
) -> RuleIssue | None:
    holding = facts.wealth.holdings.get(str(args.get("holding_id")))
    if holding is None:
        return RuleIssue("HOLDING_UNKNOWN", "需要先查询理财持仓（list_wealth_holdings）")
    if not holding.active:
        return RuleIssue("HOLDING_INACTIVE", "这笔理财持仓已经赎回或不可赎回")
    shares = to_decimal(args.get("shares"))
    if shares is not None and holding.shares is not None and shares > holding.shares:
        return RuleIssue(
            "SHARES_EXCEED_HOLDING",
            f"赎回份额超过持有份额（持有 {holding.shares} 份），请向用户确认",
        )
    return None


def _early_withdraw(
    node: PlanNode, args: Mapping[str, object], facts: RuleFacts
) -> RuleIssue | None:
    holding = facts.wealth.deposit_holdings.get(str(args.get("holding_id")))
    if holding is None:
        return RuleIssue("HOLDING_UNKNOWN", "需要先查询定期持有（list_deposit_holdings）")
    if not holding.active:
        return RuleIssue("HOLDING_INACTIVE", "这笔定期已经到期兑付或已支取")
    return None


BUSINESS_RULES: Mapping[str, tuple[Rule, ...]] = {
    "prepare_card_reissue": (_reissue_needs_loss,),
    "prepare_card_report_loss": (_report_loss_needs_freeze,),
    "prepare_wealth_subscribe": (_wealth_subscribe,),
    "prepare_deposit": (_deposit_create,),
    "prepare_wealth_redeem": (_wealth_redeem,),
    "prepare_early_withdraw": (_early_withdraw,),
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
