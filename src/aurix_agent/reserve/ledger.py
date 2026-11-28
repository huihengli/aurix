"""Aurix 资金预留账本（`docs/Agent详细设计.md` §17）。

预留是 Aurix 帮用户做的资金规划，不是银行冻结：Aurix 自己发起的扣款不会动用它，
刷卡、代扣不经过 Aurix，拦不住，只能监控提醒（S7）。

账本记两类东西：
- `reservations`：预留本身。`remaining = amount − drawn − in_flight`。
- `debits`：Aurix prepare 出来、可能扣款的操作（转账、商户支付、存定期、理财申购），
  不论是否带 `fund_from`。未终态时为 in_flight；EXECUTED 后计入 drawn；其它终态释放。
  没有 `fund_from` 的 in_flight 也要从 Aurix 可用里扣掉，防止两笔未确认的支付合起来挤掉预留。

写入口只有三类，都只由计划执行器调用，大模型没有任何写账本的工具：
- `create` / `release`：必须带用户在确认框里同意后得到的 `LedgerApproval`，且其 `payload_hash`
  与本次变更逐字段一致（参数被改过就失效）；
- `track_debit` / `settle`：扣款节点 prepare 成功后登记、操作终态后结算
  （扣款本身要过银行确认框）；
- `expire_due`：到期自动关闭（创建时用户已同意到期日）。

`until` 是**到期释放日**：这一天到期、当天释放，之前一直占用 Aurix 可用余额。用户说"留到 12 月 5 日
释放"就是 `until=12-05`，日历与到期通知都落在 12-05 这一天（不能次日才释放，否则同一天里
既显示"预留至 5 日"又显示"6 日释放"，看起来像两笔预留）。
存储为 SQLite，跨会话持久化。所有金额以"分"整数存储，对外为 Decimal。
"""

from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import threading
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict

from aurix_agent.bank.models import OperationStatus
from aurix_common.clock import Clock

CENT = Decimal("0.01")
MAX_ACTIVE_PER_ACCOUNT = 10
MAX_DAYS = 366
MAX_PURPOSE_LEN = 50
RESERVATION_PREFIX = "rsv_"


class ReservationStatus(StrEnum):
    ACTIVE = "active"
    USED_UP = "used_up"
    RELEASED = "released"
    EXPIRED = "expired"


class DebitState(StrEnum):
    IN_FLIGHT = "in_flight"
    DRAWN = "drawn"
    RELEASED = "released"


class LedgerError(Exception):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


class Reservation(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str
    user_id: str
    account_id: str
    amount: Decimal
    drawn: Decimal
    in_flight: Decimal
    purpose: str
    until: date | None
    status: ReservationStatus
    plan_id: str | None
    created_from: str
    created_at: datetime
    closed_at: datetime | None

    @property
    def remaining(self) -> Decimal:
        return self.amount - self.drawn - self.in_flight

    @property
    def is_active(self) -> bool:
        return self.status is ReservationStatus.ACTIVE

    def public_view(self) -> dict[str, Any]:
        """reserve_list 返回给大模型的视图（ID 可登记为来源，用途为用户原话）。"""
        return {
            "reservation_id": self.id,
            "account_id": self.account_id,
            "amount": f"{self.amount:.2f}",
            "drawn": f"{self.drawn:.2f}",
            "in_flight": f"{self.in_flight:.2f}",
            "remaining": f"{self.remaining:.2f}",
            "purpose": self.purpose,
            "until": self.until.isoformat() if self.until else None,
            "status": self.status.value,
        }


def change_hash(kind: str, payload: dict[str, Any]) -> str:
    """账本变更的规范化哈希，与确认框里展示、用户同意的内容绑定。"""
    text = json.dumps({"kind": kind, **payload}, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(text.encode()).hexdigest()


def create_payload(
    account_id: str, amount: Decimal, purpose: str, until: date | None
) -> dict[str, Any]:
    return {
        "account_id": account_id,
        "amount": f"{amount:.2f}",
        "purpose": purpose,
        "until": until.isoformat() if until else None,
    }


@dataclass(frozen=True)
class LedgerApproval:
    """用户在确认框里同意的账本变更（S4 确认执行器核销放行凭证后由计划执行器构造）。"""

    kind: str  # reserve_create / reserve_release
    plan_id: str
    node_id: str
    payload_hash: str


def _cents(amount: Decimal) -> int:
    return int((amount * 100).to_integral_value())


def _yuan(cents: int) -> Decimal:
    return (Decimal(cents) / 100).quantize(CENT)


def _money(value: Decimal | str) -> Decimal:
    try:
        d = Decimal(str(value))
    except InvalidOperation as e:
        raise LedgerError("AMOUNT_INVALID", "金额格式不合法") from e
    if not d.is_finite() or d <= 0 or d != d.quantize(CENT):
        raise LedgerError("AMOUNT_INVALID", "金额须大于 0 且最多两位小数")
    return d


_SCHEMA = """
CREATE TABLE IF NOT EXISTS reservations (
    id TEXT PRIMARY KEY, user_id TEXT NOT NULL, account_id TEXT NOT NULL,
    amount_cents INTEGER NOT NULL, drawn_cents INTEGER NOT NULL DEFAULT 0,
    purpose TEXT NOT NULL, until TEXT, status TEXT NOT NULL, plan_id TEXT,
    created_from TEXT NOT NULL, created_at TEXT NOT NULL, closed_at TEXT
);
CREATE TABLE IF NOT EXISTS debits (
    operation_id TEXT PRIMARY KEY, account_id TEXT NOT NULL, amount_cents INTEGER NOT NULL,
    reservation_id TEXT, state TEXT NOT NULL, tool TEXT NOT NULL, created_at TEXT NOT NULL
);
"""


class ReservationLedger:
    def __init__(self, clock: Clock, path: str = ":memory:") -> None:
        self._clock = clock
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.executescript(_SCHEMA)
        self._lock = threading.RLock()

    def close(self) -> None:
        self._db.close()

    # ---- 读 ----

    def _in_flight_cents(self, rsv_id: str) -> int:
        row = self._db.execute(
            "SELECT COALESCE(SUM(amount_cents), 0) FROM debits"
            " WHERE reservation_id = ? AND state = ?",
            (rsv_id, DebitState.IN_FLIGHT.value),
        ).fetchone()
        return int(row[0])

    def _row_to_model(self, row: sqlite3.Row) -> Reservation:
        return Reservation(
            id=row["id"],
            user_id=row["user_id"],
            account_id=row["account_id"],
            amount=_yuan(row["amount_cents"]),
            drawn=_yuan(row["drawn_cents"]),
            in_flight=_yuan(self._in_flight_cents(row["id"])),
            purpose=row["purpose"],
            until=date.fromisoformat(row["until"]) if row["until"] else None,
            status=ReservationStatus(row["status"]),
            plan_id=row["plan_id"],
            created_from=row["created_from"],
            created_at=datetime.fromisoformat(row["created_at"]),
            closed_at=datetime.fromisoformat(row["closed_at"]) if row["closed_at"] else None,
        )

    def get(self, rsv_id: str) -> Reservation | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM reservations WHERE id = ?", (rsv_id,)).fetchone()
            return self._row_to_model(row) if row else None

    def find(
        self, *, user_id: str | None = None, account_id: str | None = None, active_only: bool = True
    ) -> list[Reservation]:
        sql = "SELECT * FROM reservations WHERE 1=1"
        params: list[Any] = []
        if user_id is not None:
            sql += " AND user_id = ?"
            params.append(user_id)
        if account_id is not None:
            sql += " AND account_id = ?"
            params.append(account_id)
        if active_only:
            sql += " AND status = ?"
            params.append(ReservationStatus.ACTIVE.value)
        with self._lock:
            rows = self._db.execute(sql + " ORDER BY created_at, id", params).fetchall()
            return [self._row_to_model(r) for r in rows]

    def reserved_total(self, account_id: str) -> Decimal:
        """该账户所有有效预留的 remaining 之和。"""
        return sum((r.remaining for r in self.find(account_id=account_id)), Decimal("0.00"))

    def unreserved_in_flight(self, account_id: str) -> Decimal:
        """Aurix 已 prepare、尚未终态、且没有 fund_from 的扣款金额。"""
        with self._lock:
            row = self._db.execute(
                "SELECT COALESCE(SUM(amount_cents), 0) FROM debits WHERE account_id = ?"
                " AND reservation_id IS NULL AND state = ?",
                (account_id, DebitState.IN_FLIGHT.value),
            ).fetchone()
        return _yuan(int(row[0]))

    def aurix_available(
        self,
        account_id: str,
        bank_available: Decimal,
        savings_reserved: Decimal = Decimal("0.00"),
    ) -> Decimal:
        """§17.3：Aurix 可用 = 澜台 available − 有效预留 remaining − 存钱计划占用 − 未终态扣款。

        `savings_reserved` 由 `savings.SavingsStore.occupied_total()` 算好传进来：预留账本不认识
        存钱计划，两边各自记账、只在"能花多少"这一处汇总（`docs/自动存钱设计.md` §3.2）。
        """
        return (
            bank_available
            - self.reserved_total(account_id)
            - savings_reserved
            - self.unreserved_in_flight(account_id)
        )

    # ---- 写：创建与释放（必须有用户确认） ----

    def _check_approval(self, approval: LedgerApproval, kind: str, payload: dict[str, Any]) -> None:
        if not isinstance(approval, LedgerApproval) or approval.kind != kind:
            raise LedgerError("APPROVAL_REQUIRED", "账本变更必须经过用户在确认框中的同意")
        if approval.payload_hash != change_hash(kind, payload):
            raise LedgerError("APPROVAL_MISMATCH", "确认内容与本次变更不一致")

    def create(
        self,
        *,
        approval: LedgerApproval,
        user_id: str,
        account_id: str,
        amount: Decimal | str,
        purpose: str,
        until: date | None,
        bank_available: Decimal,
        created_from: str,
    ) -> Reservation:
        value = _money(amount)
        purpose = purpose.strip()
        if not purpose or len(purpose) > MAX_PURPOSE_LEN:
            raise LedgerError("PURPOSE_INVALID", f"用途须为 1–{MAX_PURPOSE_LEN} 字")
        today = self._clock.now().date()
        if until is not None and not today <= until <= today + timedelta(days=MAX_DAYS):
            raise LedgerError("UNTIL_INVALID", f"到期释放日须在今天到 {MAX_DAYS} 天之内")
        self._check_approval(
            approval, "reserve_create", create_payload(account_id, value, purpose, until)
        )
        with self._lock:
            self._expire_due_locked()
            if len(self.find(account_id=account_id)) >= MAX_ACTIVE_PER_ACCOUNT:
                raise LedgerError("RESERVATION_QUOTA", "每个账户最多 10 笔有效预留")
            available = self.aurix_available(account_id, bank_available)
            if value > available:
                raise LedgerError(
                    "AURIX_AVAILABLE_EXCEEDED",
                    f"预留金额超过 Aurix 可用余额，差 {value - available} 元",
                )
            rsv_id = RESERVATION_PREFIX + secrets.token_hex(4)
            self._db.execute(
                "INSERT INTO reservations (id, user_id, account_id, amount_cents, purpose, until,"
                " status, plan_id, created_from, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    rsv_id,
                    user_id,
                    account_id,
                    _cents(value),
                    purpose,
                    until.isoformat() if until else None,
                    ReservationStatus.ACTIVE.value,
                    approval.plan_id,
                    created_from,
                    self._clock.now().isoformat(),
                ),
            )
            created = self.get(rsv_id)
        if created is None:  # 刚插入，不会发生
            raise LedgerError("INTERNAL", "预留创建失败")
        return created

    def release(self, *, approval: LedgerApproval, reservation_id: str) -> Reservation:
        """提前释放：关闭预留，剩余额度回到 Aurix 可用；已 in_flight 的扣款照常结算。"""
        self._check_approval(approval, "reserve_release", {"reservation_id": reservation_id})
        with self._lock:
            r = self._require_active(reservation_id)
            self._close(r.id, ReservationStatus.RELEASED)
            released = self.get(r.id)
        if released is None:
            raise LedgerError("INTERNAL", "预留不存在")
        return released

    def _require_active(self, rsv_id: str) -> Reservation:
        r = self.get(rsv_id)
        if r is None:
            raise LedgerError("RESERVATION_NOT_FOUND", "预留不存在")
        if not r.is_active:
            raise LedgerError("RESERVATION_CLOSED", "预留已关闭")
        return r

    def _close(self, rsv_id: str, status: ReservationStatus) -> None:
        self._db.execute(
            "UPDATE reservations SET status = ?, closed_at = ? WHERE id = ?",
            (status.value, self._clock.now().isoformat(), rsv_id),
        )

    # ---- 写：扣款占用与结算（计划执行器在 prepare 后 / 操作终态后调用） ----

    def track_debit(
        self,
        *,
        operation_id: str,
        tool: str,
        account_id: str,
        amount: Decimal | str,
        reservation_id: str | None = None,
    ) -> None:
        """登记一笔 in_flight 扣款。带 fund_from 时在锁内复核余额，并发的第二笔超额会被拒绝。"""
        value = _money(amount)
        with self._lock:
            if reservation_id is not None:
                self._expire_due_locked()
                r = self._require_active(reservation_id)
                if r.account_id != account_id:
                    raise LedgerError("RESERVATION_ACCOUNT_MISMATCH", "预留不属于该付款账户")
                if value > r.remaining:
                    raise LedgerError("RESERVATION_EXCEEDED", "金额超过该预留的剩余额度")
            try:
                self._db.execute(
                    "INSERT INTO debits (operation_id, account_id, amount_cents, reservation_id,"
                    " state, tool, created_at) VALUES (?,?,?,?,?,?,?)",
                    (
                        operation_id,
                        account_id,
                        _cents(value),
                        reservation_id,
                        DebitState.IN_FLIGHT.value,
                        tool,
                        self._clock.now().isoformat(),
                    ),
                )
            except sqlite3.IntegrityError as e:
                raise LedgerError("DEBIT_DUPLICATE", "该操作已登记") from e

    def settle(self, operation_id: str, status: OperationStatus) -> None:
        """操作终态：EXECUTED 计入 drawn，其它终态释放占用。未终态或未登记的操作忽略。"""
        if not status.is_terminal:
            return
        with self._lock:
            row = self._db.execute(
                "SELECT * FROM debits WHERE operation_id = ?", (operation_id,)
            ).fetchone()
            if row is None or row["state"] != DebitState.IN_FLIGHT.value:
                return
            executed = status is OperationStatus.EXECUTED
            state = DebitState.DRAWN if executed else DebitState.RELEASED
            self._db.execute(
                "UPDATE debits SET state = ? WHERE operation_id = ?", (state.value, operation_id)
            )
            rsv_id = row["reservation_id"]
            if executed and rsv_id is not None:
                self._db.execute(
                    "UPDATE reservations SET drawn_cents = drawn_cents + ? WHERE id = ?",
                    (row["amount_cents"], rsv_id),
                )
                r = self.get(rsv_id)
                if r is not None and r.is_active and r.remaining <= 0 and r.in_flight == 0:
                    self._close(rsv_id, ReservationStatus.USED_UP)

    def expire_due(self) -> list[Reservation]:
        """到期（银行日期已到 until 当天）的预留转为 expired，返回本次关闭的，供调度器发通知。"""
        with self._lock:
            return self._expire_due_locked()

    def _expire_due_locked(self) -> list[Reservation]:
        today = self._clock.now().date().isoformat()
        rows = self._db.execute(
            "SELECT id FROM reservations WHERE status = ? AND until IS NOT NULL AND until <= ?",
            (ReservationStatus.ACTIVE.value, today),
        ).fetchall()
        out: list[Reservation] = []
        for row in rows:
            self._close(row["id"], ReservationStatus.EXPIRED)
            r = self.get(row["id"])
            if r is not None:
                out.append(r)
        return out
