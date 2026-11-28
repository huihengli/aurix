"""扣款前强制检查（`docs/Agent详细设计.md` §17.4）。

| 情况 | 结果 |
|---|---|
| 没有 `fund_from`，金额 ≤ Aurix 可用 | 通过 |
| 没有 `fund_from`，金额 > Aurix 可用 | 拒绝，告诉用户差额与占用资金的预留 |
| 有 `fund_from`，预留有效、同一账户、金额 ≤ remaining | 通过 |
| 有 `fund_from`，预留不存在 / 已关闭 / 账户不符 / 超过 remaining | 拒绝 |

"Aurix 可用"里除了预留还有自动存钱计划的占用（`savings.SavingsStore`）：存的也是在账本里被占住的
额度，扣款时同样不能动用（`docs/自动存钱设计.md` §3.2）。

同一批里的多笔按账户（无 fund_from）、按预留（有 fund_from）合计后再比较，计划内两笔
合起来超额同样被拒。计划校验时做一次，计划执行器在**每个节点 prepare 之前**按最新余额再做一次。
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from aurix_agent.reserve.ledger import ReservationLedger
from aurix_agent.savings.store import SavingsStore

ZERO = Decimal("0.00")


@dataclass(frozen=True)
class SpendRequest:
    key: str  # 调用方的标识（计划节点 id）
    account_id: str
    amount: Decimal
    fund_from: str | None = None


@dataclass(frozen=True)
class SpendIssue:
    key: str
    code: str
    message: str
    shortfall: Decimal | None = None


def check_spends(
    ledger: ReservationLedger,
    requests: Sequence[SpendRequest],
    bank_available: Mapping[str, Decimal],
    *,
    savings: SavingsStore | None = None,
    today: date | None = None,
) -> list[SpendIssue]:
    issues: list[SpendIssue] = []
    by_account: dict[str, list[SpendRequest]] = defaultdict(list)
    by_reservation: dict[str, list[SpendRequest]] = defaultdict(list)
    ledger.expire_due()

    for req in requests:
        if req.fund_from is None:
            by_account[req.account_id].append(req)
        else:
            by_reservation[req.fund_from].append(req)

    for account_id, reqs in by_account.items():
        bank = bank_available.get(account_id)
        if bank is None:
            issues.extend(
                SpendIssue(r.key, "BALANCE_UNKNOWN", "需要先查询付款账户的余额（get_balance）")
                for r in reqs
            )
            continue
        occupied = (
            savings.occupied_total(account_id, today) if savings is not None and today else ZERO
        )
        available = ledger.aurix_available(account_id, bank, occupied)
        need = sum((r.amount for r in reqs), ZERO)
        if need > available:
            shortfall = need - available
            held = ledger.find(account_id=account_id)
            note = (
                "；其中预留占用：" + "、".join(f"「{r.purpose}」{r.remaining:.2f} 元" for r in held)
                if held
                else ""
            )
            if occupied > ZERO:
                note += f"；自动存钱占用 {occupied:.2f} 元"
            msg = f"金额超过 Aurix 可用余额，差 {shortfall:.2f} 元{note}"
            issues.extend(
                SpendIssue(r.key, "AURIX_AVAILABLE_EXCEEDED", msg, shortfall) for r in reqs
            )

    for rsv_id, reqs in by_reservation.items():
        r = ledger.get(rsv_id)
        code, msg = "", ""
        if r is None:
            code, msg = "RESERVATION_NOT_FOUND", "预留不存在"
        elif not r.is_active:
            code, msg = "RESERVATION_CLOSED", f"预留已{_STATUS_TEXT.get(r.status.value, '关闭')}"
        elif any(q.account_id != r.account_id for q in reqs):
            code, msg = "RESERVATION_ACCOUNT_MISMATCH", "预留不属于该付款账户"
        else:
            need = sum((q.amount for q in reqs), ZERO)
            if need > r.remaining:
                code = "RESERVATION_EXCEEDED"
                msg = f"超过预留「{r.purpose}」的剩余额度 {r.remaining:.2f} 元"
        if code:
            issues.extend(SpendIssue(q.key, code, msg) for q in reqs)
    return issues


_STATUS_TEXT = {"used_up": "用完", "released": "释放", "expired": "到期"}
