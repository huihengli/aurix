"""Aurix 预留的缺口监控与代扣预测（`docs/Agent详细设计.md` §17.5）。

Aurix 管得住自己发起的扣款（扣款前按"Aurix 可用"强制检查），管不住刷卡、自动代扣和用户在银行
App 里的操作。这些扣款之后，若澜台可用余额低于有效预留的剩余合计，就出现了缺口：只能提醒。

- `ShortfallMonitor.evaluate`：按账户比较"澜台可用"与"预留剩余合计"。同一缺口只提醒一次，
  缺口加深再提醒，恢复时提醒一次（状态按账户存在 `TriggerStore` 里，重启不会重复提醒）；
- `mandate_gap`：代扣预测，扣款日前若"可用 − 预留合计 < 本次代扣金额"，返回会挤占的预留金额。
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from aurix_agent.reserve.ledger import ReservationLedger
from aurix_agent.triggers.store import Notice, TriggerStore, money

ZERO = Decimal("0.00")


@dataclass(frozen=True)
class Shortfall:
    account_id: str
    available: Decimal
    reserved: Decimal

    @property
    def gap(self) -> Decimal:
        return max(self.reserved - self.available, ZERO)


def mandate_gap(
    ledger: ReservationLedger, account_id: str, available: Decimal, amount: Decimal
) -> Decimal:
    """这笔代扣扣完后会挤占多少预留（0 表示不会动到预留）。"""
    reserved = ledger.reserved_total(account_id)
    if reserved <= 0:
        return ZERO
    return max(amount - (available - reserved), ZERO).quantize(Decimal("0.01"))


class ShortfallMonitor:
    def __init__(self, ledger: ReservationLedger, triggers: TriggerStore, user_id: str) -> None:
        self.ledger = ledger
        self.triggers = triggers
        self.user_id = user_id

    def accounts(self) -> list[str]:
        """有有效预留的账户：只有它们需要盯余额。"""
        return sorted({r.account_id for r in self.ledger.find(user_id=self.user_id)})

    def evaluate(
        self, account_id: str, available: Decimal, *, label: str, cause: str | None = None
    ) -> Notice | None:
        """`label` 是账户的展示名（如"活期账户（尾号1001）"）；`cause` 是导致缺口的那笔扣款。"""
        s = Shortfall(account_id, available, self.ledger.reserved_total(account_id))
        key = f"shortfall:{account_id}"
        prev_raw = self.triggers.get_state(self.user_id, key)
        prev = Decimal(prev_raw) if prev_raw is not None else None
        now = self.triggers.now().isoformat()
        if s.gap > 0:
            if prev is not None and s.gap <= prev:
                if s.gap < prev:  # 缺口变小但没补齐：记下新的值，之后再加深时照常提醒
                    self.triggers.set_state(self.user_id, key, str(s.gap))
                return None
            self.triggers.set_state(self.user_id, key, str(s.gap))
            why = f"，可能是「{cause}」这笔扣款导致的" if cause else ""
            # 不写可用余额本身：提醒会落盘、进上下文，余额只在本轮 get_balance 里出现（§2.1、§9）
            text = (
                f"⚠️ 预留缺口提醒：{label}的可用余额已低于你在 Aurix 的预留合计"
                f" {money(s.reserved)} 元，缺 {money(s.gap)} 元{why}。"
                "我发起的扣款不会动用预留，但刷卡、自动代扣不经过我，拦不住；"
                "建议补充资金，或调整预留。"
            )
            return Notice(f"{key}:{s.gap}:{now}", "reserve_shortfall", text)
        if prev is not None:
            self.triggers.set_state(self.user_id, key, None)
            text = f"✅ 预留缺口已恢复：{label}的可用余额已不低于你在 Aurix 的预留合计。"
            return Notice(f"{key}:recovered:{prev}:{now}", "reserve_shortfall", text)
        return None
