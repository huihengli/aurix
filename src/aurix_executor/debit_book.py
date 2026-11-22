"""执行器自己的当日扣款账（P8 的日累计下限，`docs/确认执行器设计.md` §5.1）。

日累计的主判定在运行时（澜台已发生 + 各会话在途 + 本计划）。执行器不全信运行时：它经手了
本用户所有会话的确认框，可以独立记下"同一银行日里、比这笔**更早创建**、仍在等用户或已执行"
的转账 / 支付，再加上这一笔超过 1000 元就要求短信验证。运行时被攻破、不传 `step_up` 时，
P8 会拒绝这笔操作。

只算更早创建的操作，是为了与运行时的口径一致：运行时在这笔 prepare 时能看到的，只有
当时已经存在的操作；之后才 prepare 的那笔由它自己升红。这样运行时算对了的时候，这里
永远不会比它更严，不会误拒。

只记在内存里：执行器重启后从空账开始（只会更松，主判定仍在运行时）；用户在银行确认中心
自己确认、没经过执行器的操作也不在这里。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from aurix_executor.models import ExecOperation, OutcomeStatus, normalize_money

ZERO = Decimal("0")
DEBIT_TYPES = frozenset({"transfer", "merchant_payment"})


@dataclass
class _Entry:
    user_id: str
    amount: Decimal
    created_at: datetime
    executed: bool = False
    released: bool = False


class DebitBook:
    def __init__(self) -> None:
        self._entries: dict[str, _Entry] = {}

    @staticmethod
    def _amount(op: ExecOperation) -> Decimal | None:
        if op.type not in DEBIT_TYPES or op.created_at is None:
            return None
        text = normalize_money(op.summary.get("amount"))
        return None if text is None else Decimal(text)

    def prior(self, user_id: str, op: ExecOperation) -> Decimal:
        """同一银行日、比 `op` 更早创建、仍在等用户或已执行的转账 / 支付合计。"""
        if op.created_at is None or self._amount(op) is None:
            return ZERO
        at = op.created_at
        total = ZERO
        for op_id, e in self._entries.items():
            if op_id == op.operation_id or e.user_id != user_id or e.released:
                continue
            if e.created_at.astimezone(at.tzinfo).date() != at.date():
                continue
            if e.created_at < at:
                total += e.amount
        return total

    def open(self, user_id: str, op: ExecOperation) -> None:
        """确认框通过预检、展示给用户时登记。"""
        amount = self._amount(op)
        if amount is None or op.created_at is None:
            return
        self._entries[op.operation_id] = _Entry(user_id, amount, op.created_at)

    def settle(self, operation_id: str, status: OutcomeStatus) -> None:
        """确认会话结束：执行了就一直计入当日，其它结局释放。"""
        e = self._entries.get(operation_id)
        if e is None or e.executed:
            return
        if status is OutcomeStatus.EXECUTED:
            e.executed = True
        else:
            e.released = True
