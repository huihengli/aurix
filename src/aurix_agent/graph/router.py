"""路由（`docs/Agent详细设计.md` §3.3）：这条消息是对进行中计划的指令，还是新请求。

确定性规则，只认用户原话：
- "算了 / 取消 / 等等 / 先别" → 中断进行中的计划；
- "继续" → 恢复已暂停的计划；
- "转人工" → 生成人工处理工单；
- 其它 → 交给大模型（计划进行中时只读回答）。

`reasserts`：用户在之后的轮次里**亲自**再次提出被拒绝过的操作（解除可解除的重试禁令）。
只认用户原话里明确的再次请求，大模型的计划本身不算。
"""

from __future__ import annotations

import re
from enum import StrEnum

from aurix_agent.graph.state import PlanRun, PlanStatus


class Route(StrEnum):
    CANCEL = "cancel"
    CONTINUE = "continue"
    HANDOFF = "handoff"
    OTHER = "other"


_CANCEL = re.compile(
    r"^\s*(?:算了|取消|不要了|不用了|不办了|不转了|别转了|不买了|先别|等等|等一下|停|停止|撤销|放弃)"
    r"|(?:算了吧|取消(?:这个|这笔|计划|操作|转账|支付)|不转了|别转了|先别(?:转|办|弄|付)|停下来)"
)
_CONTINUE = re.compile(
    r"^\s*(?:继续|接着办|接着来|恢复|好了[，,]?\s*继续|可以继续|授权好了|重新授权(?:好|完成)了|继续办理)"
)
_HANDOFF = re.compile(r"转人工|人工客服|找人工|人工处理|真人客服")
_REASSERT = re.compile(r"再|重新|还是|确定要|就要|仍然|依然|照样|我要|帮我")


def classify(text: str, run: PlanRun | None) -> Route:
    if _HANDOFF.search(text):
        return Route.HANDOFF
    if run is None or run.status.terminal:
        return Route.OTHER
    if _CANCEL.search(text):
        return Route.CANCEL
    if run.status is PlanStatus.SUSPENDED and _CONTINUE.search(text):
        return Route.CONTINUE
    return Route.OTHER


def reasserts(text: str) -> bool:
    """用户原话里有明确的再次请求（"再转一次""还是转给他""帮我重新办"）。"""
    return bool(_REASSERT.search(text)) and not _CANCEL.search(text)


# 用户这句话里有没有查询或提问（只决定"查询部分没能展示"的提示要不要出现，不参与任何放行判断）
_QUERY_CUE = re.compile(
    r"查|看看|看下|看一下|瞧|多少|几笔|几张|余额|花了|花销|支出|收入|进账|明细|流水|账单|记录"
    r"|收益|赚|亏|持仓|统计|汇总|列一下|列出|哪些|哪个|什么|吗|呢|？|\?"
)


def asks_query(text: str) -> bool:
    return bool(_QUERY_CUE.search(text))
