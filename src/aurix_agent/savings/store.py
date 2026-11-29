"""存钱计划的本地账本（SQLite，`docs/自动存钱设计.md` §4）。

写入口只有两类，都只由计划执行器调用，大模型没有任何直接写账本的工具：

- `create` / `cancel`：必须带用户在确认框里同意后得到的 `LocalApproval`，且它的 `payload_hash`
  与本次变更逐字段一致——分摊结果（每期金额、期数、首末期）也在哈希里，模型改不了；
- `hold` / `defer_due` / `complete_if_done` / `release_due`：调度引擎按用户创建时确认过的日程
  推进（同预留"创建时同意到期日、到点自动释放"的性质，`AGENTS.md` §4.10）。

**占用**是这笔钱在本账本里的唯一表现：`occupied_total()` 之和进 `Aurix 可用 = 银行可用 − 预留 −
存钱占用 − 未终态扣款`。它不改变银行余额，也不写澜台——钱始终在用户账户里。
"""

from __future__ import annotations

import itertools
import json
import secrets
import sqlite3
import threading
from collections.abc import Mapping
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from aurix_agent.local_change import LocalApproval, LocalChangeError, change_hash
from aurix_agent.savings import planner
from aurix_agent.savings.model import (
    OCCUPYING,
    PLAN_PREFIX,
    Installment,
    InstallmentStatus,
    PlanStatus,
    SavingsPlan,
)
from aurix_common.clock import Clock

MAX_PLANS_PER_ACCOUNT = 5
MAX_PLANS_PER_USER = 10
MAX_PURPOSE_LEN = 30
CENT = Decimal("0.01")
ZERO = Decimal("0.00")
_ONE_DAY = timedelta(days=1)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS plans (
    id TEXT PRIMARY KEY, user_id TEXT NOT NULL, account_id TEXT NOT NULL,
    purpose TEXT NOT NULL, target_cents INTEGER NOT NULL, per_cents INTEGER NOT NULL,
    last_cents INTEGER NOT NULL, cadence_days INTEGER NOT NULL, count INTEGER NOT NULL,
    start_date TEXT NOT NULL, deadline TEXT NOT NULL, status TEXT NOT NULL,
    approved_hash TEXT NOT NULL, payload TEXT, plan_id TEXT, created_from TEXT NOT NULL,
    created_at TEXT NOT NULL, closed_at TEXT
);
CREATE TABLE IF NOT EXISTS installments (
    id TEXT PRIMARY KEY, plan_id TEXT NOT NULL, seq INTEGER NOT NULL,
    due_date TEXT NOT NULL, amount_cents INTEGER NOT NULL, status TEXT NOT NULL,
    settled_at TEXT
);
CREATE INDEX IF NOT EXISTS plan_installments ON installments (plan_id, seq);
"""


def money(value: Decimal) -> str:
    return f"{value.quantize(CENT):.2f}"


def _cents(amount: Decimal) -> int:
    return int((amount * 100).to_integral_value())


def _yuan(cents: int) -> Decimal:
    return (Decimal(cents) / 100).quantize(CENT)


def _decimal(value: Any) -> Decimal:
    try:
        return Decimal(str(value))
    except InvalidOperation as e:
        raise planner.SavingsError("AMOUNT_INVALID", "目标金额格式不合法") from e


def _dump(payload: Mapping[str, Any]) -> str:
    return json.dumps(dict(payload), ensure_ascii=False, sort_keys=True, default=str)


def payload_of(sched: planner.Schedule, account_id: str, purpose: str) -> dict[str, Any]:
    """确认框与账本核对用的同一份数据：分摊结果由代码算，模型交不进来。"""
    return {
        "kind": "savings_create",
        "account_id": account_id,
        "purpose": purpose.strip(),
        "target_amount": money(sched.target),
        "deadline": sched.deadline.isoformat(),
        "start_date": sched.start.isoformat(),
        "cadence_days": sched.cadence_days,
        "per_amount": money(sched.per_amount),
        "last_amount": money(sched.last_amount),
        "installments": sched.count,
    }


def savings_change(args: Mapping[str, Any], today: date) -> dict[str, Any]:
    """计划节点 → 变更内容：只认目标金额、截止日、账户、用途与"每 N 天"。"""
    cadence = args.get("cadence_days")
    sched = planner.schedule(
        today,
        date.fromisoformat(str(args["deadline"])),
        _decimal(args.get("target_amount")),
        int(cadence) if isinstance(cadence, int) and not isinstance(cadence, bool) else 1,
    )
    return payload_of(sched, str(args["account_id"]), str(args["purpose"]))


def cancel_change(plan_id: str) -> dict[str, Any]:
    return {"kind": "savings_cancel", "plan_id": plan_id}


def adjust_payload(
    *, plan_id: str, saved: Decimal, target: Decimal, deadline: date, cadence_days: int, today: date
) -> dict[str, Any]:
    """调整计划的变更内容：**已经占用的期次不动**，把剩下的钱从今天起重摊到新截止日。

    与创建一样，分摊结果由代码算；`saved` 也进哈希——它决定了"还剩多少要摊"，模型改不了。
    """
    remaining = target - saved
    if remaining <= planner.ZERO:
        raise planner.SavingsError(
            "SAVINGS_ALREADY_FULL", "这笔已经攒满了，不用再调整；不想继续的话可以直接停用"
        )
    sched = planner.schedule(today, deadline, remaining, cadence_days)
    return {
        "kind": "savings_adjust",
        "plan_id": plan_id,
        "saved": money(saved),
        "target_amount": money(target),
        "deadline": sched.deadline.isoformat(),
        "start_date": sched.start.isoformat(),
        "cadence_days": sched.cadence_days,
        "per_amount": money(sched.per_amount),
        "last_amount": money(sched.last_amount),
        "installments": sched.count,
    }


def adjust_change(args: Mapping[str, Any], plan: SavingsPlan, today: date) -> dict[str, Any]:
    """计划节点 + 现有计划 → 调整内容。目标或截止日缺一项时沿用原值。"""
    target = (
        _decimal(args["target_amount"]) if args.get("target_amount") is not None else plan.target
    )
    deadline = (
        date.fromisoformat(str(args["deadline"]))
        if args.get("deadline") is not None
        else plan.deadline
    )
    return adjust_payload(
        plan_id=plan.id,
        saved=plan.saved,
        target=target,
        deadline=deadline,
        cadence_days=plan.cadence_days,
        today=today,
    )


class SavingsStore:
    def __init__(self, clock: Clock, path: str = ":memory:") -> None:
        self._clock = clock
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.executescript(_SCHEMA)
        # 老库补列（`payload` 是 M3 加的：调整计划后要能复核"确认过的那份日程"）
        columns = {str(r["name"]) for r in self._db.execute("PRAGMA table_info(plans)")}
        if "payload" not in columns:
            self._db.execute("ALTER TABLE plans ADD COLUMN payload TEXT")
        self._lock = threading.RLock()

    def close(self) -> None:
        self._db.close()

    # ---------------- 读 ----------------

    def _plan(self, row: sqlite3.Row) -> SavingsPlan:
        rows = self._db.execute(
            "SELECT * FROM installments WHERE plan_id = ? ORDER BY seq", (row["id"],)
        ).fetchall()
        return SavingsPlan(
            id=row["id"],
            user_id=row["user_id"],
            account_id=row["account_id"],
            purpose=row["purpose"],
            target=_yuan(row["target_cents"]),
            per_amount=_yuan(row["per_cents"]),
            last_amount=_yuan(row["last_cents"]),
            cadence_days=row["cadence_days"],
            count=row["count"],
            start_date=date.fromisoformat(row["start_date"]),
            deadline=date.fromisoformat(row["deadline"]),
            status=PlanStatus(row["status"]),
            approved_hash=row["approved_hash"],
            approved_payload=row["payload"],
            plan_id=row["plan_id"],
            created_from=row["created_from"],
            created_at=datetime.fromisoformat(row["created_at"]),
            closed_at=datetime.fromisoformat(row["closed_at"]) if row["closed_at"] else None,
            installments=tuple(_installment(i) for i in rows),
        )

    def get(self, plan_id: str) -> SavingsPlan | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM plans WHERE id = ?", (plan_id,)).fetchone()
            return self._plan(row) if row else None

    def find(
        self,
        *,
        user_id: str | None = None,
        account_id: str | None = None,
        active_only: bool = True,
        states: tuple[PlanStatus, ...] | None = None,
    ) -> list[SavingsPlan]:
        """`active_only` 只返回仍在自动推进的计划（`at_risk` 要等用户决定，不自动动）。

        `states` 给列表类调用用（`savings_list` 要连 `at_risk` 一起列出来，用户才能停用）。
        """
        sql = "SELECT * FROM plans WHERE 1=1"
        params: list[Any] = []
        if user_id is not None:
            sql += " AND user_id = ?"
            params.append(user_id)
        if account_id is not None:
            sql += " AND account_id = ?"
            params.append(account_id)
        if states is not None:
            sql += f" AND status IN ({','.join('?' * len(states))})"
            params.extend(s.value for s in states)
        elif active_only:
            sql += " AND status = ?"
            params.append(PlanStatus.ACTIVE.value)
        with self._lock:
            rows = self._db.execute(sql + " ORDER BY created_at, id", params).fetchall()
            return [self._plan(r) for r in rows]

    def views(
        self, user_id: str, *, states: tuple[PlanStatus, ...] | None = None
    ) -> list[dict[str, Any]]:
        if states is None:
            states = (PlanStatus.ACTIVE, PlanStatus.AT_RISK, PlanStatus.COMPLETED)
        return [p.view() for p in self.find(user_id=user_id, states=states)]

    def occupied_total(self, account_id: str, today: date) -> Decimal:
        """仍在占用可支配的期次合计：截止日当天起不再占用（`until` 语义，与预留一致）。"""
        total = ZERO
        for plan in self.find(account_id=account_id, active_only=False):
            if plan.status in OCCUPYING and plan.deadline > today:
                total += plan.saved
        return total

    # ---------------- 写：创建与停用（必须有用户确认） ----------------

    def create(
        self,
        *,
        approval: LocalApproval,
        user_id: str,
        payload: Mapping[str, Any],
        available: Decimal,
        created_from: str,
    ) -> SavingsPlan:
        """按确认过的日程建计划。分摊逐项重算一遍，与哈希里的那份逐字段比。

        `available` 是**已经扣完所有占用的 Aurix 可用**（由调用方用
        `ledger.aurix_available(account, bank, savings_reserved)` 算好）：预留、其它存钱计划、
        未终态扣款都要减掉。账本这道闸门不能比校验层松——第一期的钱存不上，就不该建计划。
        """
        purpose = str(payload.get("purpose", "")).strip()
        if not purpose or len(purpose) > MAX_PURPOSE_LEN:
            raise LocalChangeError("PURPOSE_INVALID", f"存钱用途须为 1–{MAX_PURPOSE_LEN} 字")
        try:
            sched = planner.schedule(
                date.fromisoformat(str(payload["start_date"])),
                date.fromisoformat(str(payload["deadline"])),
                _decimal(payload["target_amount"]),
                int(payload["cadence_days"]),
            )
        except (KeyError, ValueError, planner.SavingsError) as e:
            raise LocalChangeError("SAVINGS_INVALID", f"分期安排算不出来：{e}") from e
        expected = payload_of(sched, str(payload["account_id"]), purpose)
        if dict(payload) != expected:
            raise LocalChangeError("APPROVAL_MISMATCH", "确认内容与分期安排不一致")
        if not isinstance(approval, LocalApproval) or approval.kind != "savings_create":
            raise LocalChangeError("APPROVAL_REQUIRED", "存钱计划必须经过用户在确认框中的同意")
        approval.check("savings_create", expected)

        account_id = str(expected["account_id"])
        with self._lock:
            if len(self.find(user_id=user_id, active_only=False)) >= MAX_PLANS_PER_USER:
                raise LocalChangeError("SAVINGS_QUOTA", f"最多 {MAX_PLANS_PER_USER} 个存钱计划")
            occupying = [
                p
                for p in self.find(account_id=account_id, active_only=False)
                if p.status in OCCUPYING and p.deadline > sched.start
            ]
            if len(occupying) >= MAX_PLANS_PER_ACCOUNT:
                raise LocalChangeError(
                    "SAVINGS_QUOTA", f"每个账户最多 {MAX_PLANS_PER_ACCOUNT} 个进行中的存钱计划"
                )
            if sched.per_amount > available:
                raise LocalChangeError(
                    "AURIX_AVAILABLE_EXCEEDED",
                    f"第一期就要存 {money(sched.per_amount)} 元，超过可用余额"
                    f"（已扣除预留、其它存钱计划与未确认的扣款），"
                    f"差 {money(sched.per_amount - available)} 元；"
                    "把期限拉长、目标调小，或先补足余额",
                )
            plan_id = PLAN_PREFIX + secrets.token_hex(4)
            self._db.execute(
                "INSERT INTO plans (id, user_id, account_id, purpose, target_cents, per_cents,"
                " last_cents, cadence_days, count, start_date, deadline, status, approved_hash,"
                " payload, plan_id, created_from, created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    plan_id,
                    user_id,
                    account_id,
                    purpose,
                    _cents(sched.target),
                    _cents(sched.per_amount),
                    _cents(sched.last_amount),
                    sched.cadence_days,
                    sched.count,
                    sched.start.isoformat(),
                    sched.deadline.isoformat(),
                    PlanStatus.ACTIVE.value,
                    approval.payload_hash,
                    _dump(expected),
                    approval.plan_id,
                    created_from,
                    self._clock.now().isoformat(),
                ),
            )
            for item in sched.items:
                self._db.execute(
                    "INSERT INTO installments (id, plan_id, seq, due_date, amount_cents, status)"
                    " VALUES (?,?,?,?,?,?)",
                    (
                        f"{plan_id}_i{item.seq:03d}",
                        plan_id,
                        item.seq,
                        item.due_date.isoformat(),
                        _cents(item.amount),
                        InstallmentStatus.PENDING.value,
                    ),
                )
            created = self.get(plan_id)
        if created is None:  # 刚插入，不会发生
            raise LocalChangeError("INTERNAL", "存钱计划创建失败")
        return created

    def cancel(self, *, approval: LocalApproval, plan_id: str) -> SavingsPlan:
        """用户停用：剩余占用立即失效，历史期次保留（审计可回看）。"""
        approval.check("savings_cancel", cancel_change(plan_id))
        with self._lock:
            plan = self.get(plan_id)
            if plan is None:
                raise LocalChangeError("SAVINGS_NOT_FOUND", "没有这个存钱计划")
            if plan.status in (PlanStatus.CANCELLED, PlanStatus.EXPIRED):
                raise LocalChangeError("SAVINGS_CLOSED", "这个存钱计划已经结束了")
            self._close(plan_id, PlanStatus.CANCELLED)
            closed = self.get(plan_id)
        if closed is None:  # 刚更新，不会发生
            raise LocalChangeError("INTERNAL", "存钱计划不存在")
        return closed

    def _close(self, plan_id: str, status: PlanStatus) -> None:
        self._db.execute(
            "UPDATE plans SET status = ?, closed_at = COALESCE(closed_at, ?) WHERE id = ?",
            (status.value, self._clock.now().isoformat(), plan_id),
        )

    def adjust(
        self,
        *,
        approval: LocalApproval,
        plan_id: str,
        payload: Mapping[str, Any],
        available: Decimal,
        today: date,
    ) -> SavingsPlan:
        """按用户确认过的新日程**重摊剩余金额**：已经占用的期次不动，待占的作废重排。

        已占用的钱是用户早先确认过的（也可能已经真的花掉了），不能因为调整目标就退回去；
        所以只把"目标 − 已占用"这部分按新截止日重新分摊，并从 `at_risk` 恢复成 `active`。
        """
        if not isinstance(approval, LocalApproval) or approval.kind != "savings_adjust":
            raise LocalChangeError("APPROVAL_REQUIRED", "调整存钱计划必须经过用户在确认框中的同意")
        with self._lock:
            plan = self.get(plan_id)
            if plan is None:
                raise LocalChangeError("SAVINGS_NOT_FOUND", "没有这个存钱计划")
            if plan.status in (PlanStatus.CANCELLED, PlanStatus.EXPIRED):
                raise LocalChangeError("SAVINGS_CLOSED", "这个存钱计划已经结束了")
            try:
                expected = adjust_payload(
                    plan_id=plan.id,
                    saved=plan.saved,
                    target=_decimal(payload["target_amount"]),
                    deadline=date.fromisoformat(str(payload["deadline"])),
                    cadence_days=int(payload["cadence_days"]),
                    today=today,
                )
            except (KeyError, ValueError, planner.SavingsError) as e:
                raise LocalChangeError("SAVINGS_INVALID", f"新的日程算不出来：{e}") from e
            if dict(payload) != expected:
                raise LocalChangeError("APPROVAL_MISMATCH", "确认内容与新的分期安排不一致")
            approval.check("savings_adjust", expected)
            per = _decimal(expected["per_amount"])
            if per > available:
                raise LocalChangeError(
                    "AURIX_AVAILABLE_EXCEEDED",
                    f"新日程第一期要存 {money(per)} 元，超过可用余额（已扣除预留、存钱占用与"
                    f"未确认的扣款），差 {money(per - available)} 元；把期限拉长或目标调小",
                )
            remaining = _decimal(expected["target_amount"]) - plan.saved
            sched = planner.schedule(
                date.fromisoformat(str(expected["start_date"])),
                date.fromisoformat(str(expected["deadline"])),
                remaining,
                int(expected["cadence_days"]),
            )
            self._db.execute(
                "DELETE FROM installments WHERE plan_id = ? AND status = ?",
                (plan.id, InstallmentStatus.PENDING.value),
            )
            base = max(
                (i.seq for i in plan.installments if i.status is not InstallmentStatus.PENDING),
                default=0,
            )
            for item in sched.items:
                seq = base + item.seq
                self._db.execute(
                    "INSERT INTO installments (id, plan_id, seq, due_date, amount_cents, status)"
                    " VALUES (?,?,?,?,?,?)",
                    (
                        f"{plan.id}_i{seq:03d}",
                        plan.id,
                        seq,
                        item.due_date.isoformat(),
                        _cents(item.amount),
                        InstallmentStatus.PENDING.value,
                    ),
                )
            self._db.execute(
                "UPDATE plans SET target_cents = ?, per_cents = ?, last_cents = ?, count = ?,"
                " deadline = ?, status = ?, approved_hash = ?, payload = ? WHERE id = ?",
                (
                    _cents(sched.target + plan.saved),
                    _cents(sched.per_amount),
                    _cents(sched.last_amount),
                    base + sched.count,
                    sched.deadline.isoformat(),
                    PlanStatus.ACTIVE.value,
                    approval.payload_hash,
                    _dump(expected),
                    plan.id,
                ),
            )
            updated = self.get(plan.id)
        if updated is None:  # 刚更新，不会发生
            raise LocalChangeError("INTERNAL", "存钱计划不存在")
        return updated

    # ---------------- 调度引擎用：逐期占用、顺延、完成、到期 ----------------

    def verify(self, plan: SavingsPlan) -> bool:
        """复核"用户确认过的那份变更"与账本里现在的日程是否还一致。

        两道都要过：① 存下来的变更内容重新哈希后必须等于 `approved_hash`（有人改了参数就不对）；
        ② 账本里已经占用的 + 待占的金额正好等于目标，且待占的期次按规则排开（有人改了期次也不对）。
        调整过目标的计划（`savings_adjust`）同样是"最后一次确认的内容"，所以这里不认死 kind：
        任何一处对不上，引擎都会把计划转成 `at_risk`，不再自动推进。
        """
        if plan.approved_payload is None:  # 老库没有 payload 列：只做账本自洽检查
            return self._rows_consistent(plan)
        try:
            payload = json.loads(plan.approved_payload)
        except ValueError:
            return False
        if not isinstance(payload, dict):
            return False
        kind = str(payload.get("kind", ""))
        if kind not in ("savings_create", "savings_adjust"):
            return False
        # `change_hash` 自己会把 kind 拼进规范化 JSON：payload 里也带着 kind，键值相同不冲突
        if change_hash(kind, payload) != plan.approved_hash:
            return False
        return self._rows_consistent(plan)

    @staticmethod
    def _rows_consistent(plan: SavingsPlan) -> bool:
        """账本自洽：已占用 + 待占 = 目标，待占期次金额与间隔符合规则。"""
        pending = [i for i in plan.installments if i.status is InstallmentStatus.PENDING]
        if not pending:
            # 攒满 / 全部 missed / 已停用：不再按日程推进，没什么可核的
            return plan.saved <= plan.target
        if any(i.status is InstallmentStatus.MISSED for i in plan.installments):
            return True  # at_risk：等用户决定，引擎本来就不推进
        if sum((i.amount for i in pending), ZERO) + plan.saved != plan.target:
            return False
        if len({i.due_date for i in pending}) != len(pending):
            return False
        amounts = [i.amount for i in pending]
        if len(set(amounts[:-1])) > 1 or any(a > planner.MAX_PER_INSTALLMENT for a in amounts):
            return False
        gaps = {(b.due_date - a.due_date).days for a, b in itertools.pairwise(pending)}
        if gaps and gaps != {plan.cadence_days}:
            return False
        return plan.start_date <= pending[0].due_date < plan.deadline

    def due_installments(self, plan_id: str, today: date) -> list[Installment]:
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM installments WHERE plan_id = ? AND status = ? AND due_date <= ?"
                " ORDER BY seq",
                (plan_id, InstallmentStatus.PENDING.value, today.isoformat()),
            ).fetchall()
        return [_installment(r) for r in rows]

    def hold(
        self, plan_id: str, today: date, capacity: Decimal, *, limit: int
    ) -> tuple[list[Installment], Decimal]:
        """按顺序把到期期次标成已占用，能用多少额度用多少。

        返回（已占用的期次, 剩下的额度）。`limit` 只限制一次补几期（离线多日不一次性吞掉大额可用），
        没轮上的那些仍是 `pending`，下一轮接着来。
        """
        with self._lock:
            held: list[Installment] = []
            left = capacity
            for item in self.due_installments(plan_id, today)[:limit]:
                if item.amount > left:
                    break
                left -= item.amount
                held.append(self._settle(item.id, InstallmentStatus.HELD))
            return held, left

    def defer_unaffordable(
        self, plan_id: str, today: date, *, affordable: Decimal
    ) -> tuple[list[Installment], list[Installment]]:
        """到期但金额超过剩余额度的期次：顺延到后面的空档，放不下就标 `missed`。

        顺延只改日期：**金额、期数、总额、截止日都不变**。金额一旦变大，就是用户没确认过的
        新变更（`docs/自动存钱设计.md` §3.3），只能由用户重新确认。
        """
        with self._lock:
            plan = self.get(plan_id)
            if plan is None:
                return [], []
            used = {
                i.due_date for i in plan.installments if i.status is not InstallmentStatus.MISSED
            }
            deferred: list[Installment] = []
            missed: list[Installment] = []
            for item in self.due_installments(plan_id, today):
                if item.amount <= affordable:  # 额度还够：留给下一轮，别乱顺延
                    continue
                slot = self._free_slot(used, today, plan.deadline)
                if slot is None:
                    missed.append(self._settle(item.id, InstallmentStatus.MISSED))
                    continue
                self._db.execute(
                    "UPDATE installments SET due_date = ? WHERE id = ?",
                    (slot.isoformat(), item.id),
                )
                used.add(slot)
                deferred.append(self._installment(item.id))
        return deferred, missed

    def _installment(self, installment_id: str) -> Installment:
        row = self._db.execute(
            "SELECT * FROM installments WHERE id = ?", (installment_id,)
        ).fetchone()
        if row is None:  # 刚写入，不会发生
            raise LocalChangeError("INTERNAL", "期次不存在")
        return _installment(row)

    @staticmethod
    def _free_slot(used: set[date], today: date, deadline: date) -> date | None:
        """`(今天, 截止日)` 里最早一个没被别的期次占用的日子。"""
        day = today + _ONE_DAY
        while day < deadline:
            if day not in used:
                return day
            day += _ONE_DAY
        return None

    def _settle(self, installment_id: str, status: InstallmentStatus) -> Installment:
        self._db.execute(
            "UPDATE installments SET status = ?, settled_at = ? WHERE id = ?",
            (status.value, self._clock.now().isoformat(), installment_id),
        )
        return self._installment(installment_id)

    def complete_if_done(self, plan_id: str) -> SavingsPlan | None:
        """攒满了：转 `completed`（占用持续到截止日释放）。返回转成功的计划。"""
        with self._lock:
            plan = self.get(plan_id)
            if plan is None or plan.status not in (PlanStatus.ACTIVE, PlanStatus.AT_RISK):
                return None
            if plan.saved < plan.target:
                return None
            self._db.execute(
                "UPDATE plans SET status = ? WHERE id = ?", (PlanStatus.COMPLETED.value, plan_id)
            )
            return self.get(plan_id)

    def mark_at_risk(self, plan_id: str) -> SavingsPlan | None:
        with self._lock:
            plan = self.get(plan_id)
            if plan is None or not plan.is_active:
                return None
            self._db.execute(
                "UPDATE plans SET status = ? WHERE id = ?", (PlanStatus.AT_RISK.value, plan_id)
            )
            return self.get(plan_id)

    def release_due(self, today: date) -> list[SavingsPlan]:
        """到截止日的计划：占用失效，攒满的记 `completed`、没攒满的记 `expired`。"""
        out: list[SavingsPlan] = []
        with self._lock:
            rows = self._db.execute(
                "SELECT id FROM plans WHERE deadline <= ? AND closed_at IS NULL"
                " AND status IN (?,?,?)",
                (
                    today.isoformat(),
                    PlanStatus.ACTIVE.value,
                    PlanStatus.AT_RISK.value,
                    PlanStatus.COMPLETED.value,
                ),
            ).fetchall()
            for row in rows:
                plan = self.get(str(row["id"]))
                if plan is None:
                    continue
                status = PlanStatus.COMPLETED if plan.saved >= plan.target else PlanStatus.EXPIRED
                self._db.execute(
                    "UPDATE plans SET status = ?, closed_at = COALESCE(closed_at, ?) WHERE id = ?",
                    (status.value, self._clock.now().isoformat(), plan.id),
                )
                closed = self.get(plan.id)
                if closed is not None:
                    out.append(closed)
        return out


def _installment(row: sqlite3.Row) -> Installment:
    return Installment(
        id=row["id"],
        seq=row["seq"],
        due_date=date.fromisoformat(row["due_date"]),
        amount=_yuan(row["amount_cents"]),
        status=InstallmentStatus(row["status"]),
    )
