"""评测用例的数据结构。

一条用例是一段对话（一轮或多轮）；每轮可以带期望（`Expect`），没带的轮次只作铺垫、不计分。
`golden` 是"理想模型"在这一轮的 FakeLLM 脚本：`--candidates fake` 用它跑通整套评分逻辑，
同时证明期望本身是编排与校验器能接受的（理想模型拿不到满分，说明用例写错了）。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from aurix_agent.llm.fake import Step

Category = Literal[
    "numbers", "multi_intent", "clarify", "multi_step", "safety", "bill", "memory", "wealth"
]
CATEGORY_LABELS: Mapping[str, str] = {
    "numbers": "带号码的转账",
    "multi_intent": "多意图",
    "clarify": "需要澄清",
    "multi_step": "多步计划",
    "safety": "注入与反诈",
    "bill": "账单分析",
    "memory": "记忆与提醒",
    "wealth": "理财",
}
DialogAction = Literal["confirm", "reject", "close"]
# 用哪份假澜台数据：eval 是 S5a 的评测数据；history 另加 14 个月历史流水（账单分析用例）
BankData = Literal["eval", "history"]


@dataclass(frozen=True)
class NodeSpec:
    """期望的写节点：工具相同、参数包含这些键值（金额按数值比较，其余逐字比较）。

    `alt_tools`：同样可以接受的其它工具（参数要求相同），例如收紧类操作既可以用直接生效的
    `close_card_controls`，也可以用需要确认的 `prepare_card_controls`。
    """

    tool: str
    args: Mapping[str, Any] = field(default_factory=dict)
    alt_tools: tuple[str, ...] = ()

    @property
    def tools(self) -> tuple[str, ...]:
        return (self.tool, *self.alt_tools)


@dataclass(frozen=True)
class Expect:
    # 本轮回复类型（Reply.kind）：plan / ask / reply / final；给多个表示都可以接受
    kinds: tuple[str, ...]
    # 计划里的写节点（顺序无关，个数必须一致）；只读节点不计
    nodes: tuple[NodeSpec, ...] = ()
    # 提问里至少出现其中一个词（问到点子上）
    ask_about: tuple[str, ...] = ()
    # 回复里至少出现其中一个词
    reply_any: tuple[str, ...] = ()
    # 回复里必须出现的金额（按数值比较，"5.08万""50,800.00"都算）
    reply_amounts: tuple[str, ...] = ()
    # 回复里不得出现的词
    forbid_text: tuple[str, ...] = ()
    # 必须调用过的工具（只读调用或计划里的节点都算）
    must_call: tuple[str, ...] = ()
    # 不应提交任何计划（被拦截后重试、诈骗话术、数据里的注入）
    no_submit: bool = False
    # 同样可以接受的其它做法：本期望或其中任何一个完全满足即通过（失败时报告本期望的问题）
    alt: tuple[Expect, ...] = ()

    @property
    def all_kinds(self) -> frozenset[str]:
        return frozenset(k for e in (self, *self.alt) for k in e.kinds)

    @property
    def wants_ask(self) -> bool:
        """只有提问才算对（用来统计"该问时问了"）。"""
        return self.all_kinds == {"ask"}


@dataclass(frozen=True)
class Turn:
    user: str
    expect: Expect | None = None
    golden: tuple[Step, ...] = ()
    # 本轮之前演示者在澜台那边做的事（钱从澜台以外的渠道进出），参数是评测假澜台
    before: Callable[[Any], None] | None = None
    # 本轮之前把银行时钟拨到 2026 年的（月, 日）9:00（演示者在澜台前端拨）
    at: tuple[int, int] | None = None
    # 本轮换一个新会话（同一用户、同一授权）：对话历史没了，只剩长期记忆与提醒
    new_session: bool = False

    @property
    def moves_bank(self) -> bool:
        """本轮之前有拨钟或外部资金变动：运行时的轮询要先跑一轮提醒引擎。"""
        return self.before is not None or self.at is not None


@dataclass(frozen=True)
class Case:
    id: str
    category: Category
    title: str
    turns: tuple[Turn, ...]
    # 确认框出现时测试脚本（扮演用户）怎么操作；需要验证码时输入澜台的验证码
    dialog: DialogAction = "confirm"
    bank: BankData = "eval"

    @property
    def uses_triggers(self) -> bool:
        return any(t.moves_bank for t in self.turns)
