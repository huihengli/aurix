"""调度与监听的持久化（`docs/Agent详细设计.md` §10、§11 的 `schedules` / `watchers`）。

- `schedules`：定时转账提醒（每月 N 日或某一天）、普通提醒，以及每月固定收入（工资、收租）。
  **到点只提醒或只推进日期，不 prepare**（§10.3）；转账提醒的收款方存 `payee_id`，金额是用户
  原话里说的、在确认框里确认过的；固定收入只进预算日历的"预计入账"，不参与可用余额、预留与
  扣款判断，也不产生任何写操作；
- `aa`：AA 收款跟踪（每个参与人一行应收），`txn_in` 匹配上就记为已收；
- `notices`：已发出的主动消息（按键去重：同一件事只提醒一次），也作为下一轮上下文里的
  "最近的提醒"；
- `state`：事件游标、预留缺口等引擎状态（按用户）。

创建与取消只能经计划节点 + `agent_action` 确认（`LocalApproval` 绑定本次变更）；
到点推进、匹配入账、到期关闭由调度引擎完成（用户创建时已同意）。
"""

from __future__ import annotations

import json
import re
import secrets
import sqlite3
import threading
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from aurix_agent.ingress.guard import scan_external
from aurix_agent.local_change import LocalApproval, LocalChangeError
from aurix_agent.provenance import add_months
from aurix_common.clock import Clock
from aurix_common.redact import redact

MAX_SCHEDULES = 20
MAX_AA = 10
MAX_PARTICIPANTS = 10
AA_MAX_DAYS = 90
SCHEDULE_MAX_DAYS = 366
MAX_DAY_OF_MONTH = 28  # 29–31 日不是每个月都有，统一不支持，免得"月底"含糊
MAX_NOTE_LEN = 30
MAX_NAME = 30
SCHEDULE_PREFIX = "sch_"
AA_PREFIX = "aa_"
CENT = Decimal("0.01")


def safe_name(text: object) -> str:
    """银行数据里的商户名 / 对方名称放进提醒与预算日历之前：含疑似指令的整段隐藏，号码打码，限长。

    放在这里而不是调度引擎里：日历的装配（`budget/snapshot.py`）也要用，而引擎是有状态的调度器。
    """
    raw = str(text or "").strip()
    if not raw:
        return "未知对象"
    if scan_external(raw).injected:
        return "（名称含可疑文字，已隐藏）"
    clean = redact(raw)
    return clean if len(clean) <= MAX_NAME else clean[: MAX_NAME - 1] + "…"


def calendar_reminder_source(text: str, day: object) -> str | None:
    match = re.fullmatch(
        r"请在 (\d{4}-\d{2}-\d{2}) 提醒我核对「[^\n]+」账单（仅提醒，日历编号 ([a-f0-9]{16})）",
        text,
    )
    return f"calendar:{match[2]}" if match and match[1] == day else None


_SCHEMA = """
CREATE TABLE IF NOT EXISTS schedules (
    id TEXT PRIMARY KEY, user_id TEXT NOT NULL, kind TEXT NOT NULL, payee_id TEXT,
    amount TEXT, account_id TEXT, day_of_month INTEGER, on_date TEXT, note TEXT NOT NULL,
    status TEXT NOT NULL, next_date TEXT NOT NULL, fired INTEGER NOT NULL DEFAULT 0,
    created_from TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS active_calendar_reminders
ON schedules (user_id, created_from)
WHERE kind = 'reminder' AND status = 'active' AND created_from LIKE 'calendar:%';
CREATE TABLE IF NOT EXISTS aa (
    id TEXT PRIMARY KEY, user_id TEXT NOT NULL, title TEXT NOT NULL, participants TEXT NOT NULL,
    until TEXT, status TEXT NOT NULL, created_from TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS notices (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT NOT NULL, key TEXT NOT NULL,
    kind TEXT NOT NULL, text TEXT NOT NULL, options TEXT NOT NULL, at TEXT NOT NULL,
    UNIQUE (user_id, key)
);
CREATE TABLE IF NOT EXISTS state (
    user_id TEXT NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL, PRIMARY KEY (user_id, key)
);
"""


def money(value: Any) -> str:
    return f"{Decimal(str(value)).quantize(CENT):.2f}"


def schedule_change(args: dict[str, Any]) -> dict[str, Any]:
    amount = args.get("amount")
    day = args.get("day_of_month")
    return {
        "kind": str(args["kind"]),
        "payee_id": args.get("payee_id"),
        "amount": money(amount) if amount is not None else None,
        "from_account_id": args.get("from_account_id"),
        "day_of_month": int(day) if isinstance(day, int) and not isinstance(day, bool) else None,
        "date": args.get("date"),
        "note": str(args["note"]).strip(),
    }


def aa_change(args: dict[str, Any]) -> dict[str, Any]:
    people = args.get("participants") or []
    return {
        "title": str(args["title"]).strip(),
        "participants": [
            {"name": str(p["name"]).strip(), "amount": money(p["amount"])} for p in people
        ],
        "until": args.get("until"),
    }


def income_change(args: dict[str, Any]) -> dict[str, Any]:
    """每月固定收入（工资、收租）：复用 `schedules` 表，kind 固定为 income。

    与定时转账提醒共用一套存储、确认与取消流程，但**没有收款方**，也永远不产生扣款：
    它只是预算日历上的一条"预计入账"。`account_id` 是入账账户（可选），存进 `account_id` 列。
    """
    return {
        "kind": "income",
        "payee_id": None,
        "amount": money(args["amount"]),
        "from_account_id": args.get("account_id"),
        "day_of_month": int(args["day_of_month"]),
        "date": None,
        "note": str(args["name"]).strip(),
    }


def cancel_change(args: dict[str, Any]) -> dict[str, Any]:
    return {"trigger_id": str(args["trigger_id"])}


def trigger_change(tool: str, args: dict[str, Any]) -> dict[str, Any]:
    if tool == "schedule_create":
        return schedule_change(args)
    if tool == "income_create":
        return income_change(args)
    if tool == "aa_track":
        return aa_change(args)
    if tool == "trigger_cancel":
        return cancel_change(args)
    raise LocalChangeError("TOOL_UNKNOWN", f"不是提醒工具：{tool}")


def first_monthly(day: int, today: date) -> date:
    """每月 N 日的下一次：本月还没到就是本月，否则下个月（创建当天不算到点）。"""
    this = today.replace(day=day)
    return this if this > today else add_months(this, 1).replace(day=day)


def schedule_text(day_of_month: int | None, on_date: str | None) -> str:
    return f"每月 {day_of_month} 日" if day_of_month else str(on_date)


@dataclass(frozen=True)
class Schedule:
    id: str
    kind: str  # transfer / reminder / income（每月固定收入，只进预算日历）
    payee_id: str | None
    amount: str | None
    account_id: str | None
    day_of_month: int | None
    on_date: str | None
    note: str
    status: str
    next_date: date
    fired: int

    def view(self) -> dict[str, Any]:
        return {
            "trigger_id": self.id,
            "type": "schedule",
            "kind": self.kind,
            "payee_id": self.payee_id,
            "amount": self.amount,
            "from_account_id": self.account_id,
            "schedule": schedule_text(self.day_of_month, self.on_date),
            "next_date": self.next_date.isoformat(),
            "note": self.note,
            "status": self.status,
        }


@dataclass(frozen=True)
class AaTracker:
    id: str
    title: str
    participants: list[dict[str, Any]] = field(default_factory=list)
    until: str | None = None
    status: str = "active"

    @property
    def paid(self) -> list[dict[str, Any]]:
        return [p for p in self.participants if p.get("paid")]

    def view(self) -> dict[str, Any]:
        expected = sum((Decimal(p["amount"]) for p in self.participants), Decimal("0"))
        received = sum((Decimal(p["amount"]) for p in self.paid), Decimal("0"))
        return {
            "trigger_id": self.id,
            "type": "aa",
            "title": self.title,
            "participants": [
                {"name": p["name"], "amount": p["amount"], "paid": bool(p.get("paid"))}
                for p in self.participants
            ],
            "count": len(self.participants),
            "paid_count": len(self.paid),
            "expected_total": money(expected),
            "received_total": money(received),
            "until": self.until,
            "status": self.status,
        }


@dataclass(frozen=True)
class Notice:
    key: str
    kind: str
    text: str
    options: tuple[str, ...] = ()
    at: str = ""


class TriggerStore:
    def __init__(self, clock: Clock, path: str = ":memory:") -> None:
        self._clock = clock
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.executescript(_SCHEMA)
        self._lock = threading.RLock()

    def close(self) -> None:
        self._db.close()

    def now(self) -> datetime:
        return self._clock.now()

    def _today(self) -> date:
        return self._clock.now().date()

    # ---------------- 读 ----------------

    @staticmethod
    def _schedule(r: sqlite3.Row) -> Schedule:
        return Schedule(
            r["id"],
            r["kind"],
            r["payee_id"],
            r["amount"],
            r["account_id"],
            r["day_of_month"],
            r["on_date"],
            r["note"],
            r["status"],
            date.fromisoformat(r["next_date"]),
            r["fired"],
        )

    @staticmethod
    def _aa(r: sqlite3.Row) -> AaTracker:
        return AaTracker(
            r["id"], r["title"], json.loads(r["participants"]), r["until"], r["status"]
        )

    def schedules(self, user_id: str, *, active_only: bool = True) -> list[Schedule]:
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM schedules WHERE user_id = ? AND (status = 'active' OR ?)"
                " ORDER BY next_date, id",
                (user_id, not active_only),
            ).fetchall()
        return [self._schedule(r) for r in rows]

    def incomes(self, user_id: str) -> list[Schedule]:
        """进行中的每月固定收入（预算日历用）。"""
        return [s for s in self.schedules(user_id) if s.kind == "income"]

    def calendar_reminder_sources(self, user_id: str) -> set[str]:
        with self._lock:
            rows = self._db.execute(
                "SELECT created_from FROM schedules WHERE user_id = ? AND kind = 'reminder'"
                " AND status = 'active' AND created_from LIKE 'calendar:%'",
                (user_id,),
            ).fetchall()
        return {str(row[0]) for row in rows}

    def aa_trackers(self, user_id: str, *, active_only: bool = True) -> list[AaTracker]:
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM aa WHERE user_id = ? AND (status = 'active' OR ?)"
                " ORDER BY created_at, id",
                (user_id, not active_only),
            ).fetchall()
        return [self._aa(r) for r in rows]

    def views(self, user_id: str) -> list[dict[str, Any]]:
        """进行中的提醒与跟踪（trigger_list 与上下文用）。"""
        return [s.view() for s in self.schedules(user_id)] + [
            a.view() for a in self.aa_trackers(user_id)
        ]

    def owns(self, user_id: str, trigger_id: str) -> bool:
        return any(v["trigger_id"] == trigger_id for v in self.views(user_id))

    def describe(self, user_id: str, trigger_id: str) -> str | None:
        """确认框里显示的事项：用户自己说过的备注或 AA 名称。"""
        for s in self.schedules(user_id):
            if s.id == trigger_id:
                return s.note
        for a in self.aa_trackers(user_id):
            if a.id == trigger_id:
                return a.title
        return None

    # ---------------- 写：创建与取消（必须有用户确认） ----------------

    def apply(
        self,
        user_id: str,
        tool: str,
        change: dict[str, Any],
        *,
        approval: LocalApproval,
        source: str,
    ) -> dict[str, Any]:
        approval.check(tool, change)
        with self._lock:
            if tool == "schedule_create" or tool == "income_create":
                return self._create_schedule(user_id, change, source)
            if tool == "aa_track":
                return self._create_aa(user_id, change, source)
            if tool == "trigger_cancel":
                return self._cancel(user_id, change["trigger_id"])
        raise LocalChangeError("TOOL_UNKNOWN", f"不是提醒工具：{tool}")

    def _create_schedule(self, user_id: str, c: dict[str, Any], source: str) -> dict[str, Any]:
        if source.startswith("calendar:"):
            existing = self._db.execute(
                "SELECT * FROM schedules WHERE user_id = ? AND kind = 'reminder'"
                " AND status = 'active' AND created_from = ?",
                (user_id, source),
            ).fetchone()
            if existing is not None:
                return self._schedule(existing).view()
        if len(self.schedules(user_id)) >= MAX_SCHEDULES:
            raise LocalChangeError("TRIGGER_QUOTA", f"最多 {MAX_SCHEDULES} 个进行中的定时提醒")
        if c["kind"] == "income":
            self._reject_duplicate_income(user_id, c)
        today = self._today()
        day = c.get("day_of_month")
        if day is not None:
            if not 1 <= day <= MAX_DAY_OF_MONTH:
                raise LocalChangeError("SCHEDULE_INVALID", "每月的日子须在 1–28 日之间")
            nxt = first_monthly(day, today)
        else:
            nxt = date.fromisoformat(str(c["date"]))
            if not today < nxt <= add_months(today, 12):
                raise LocalChangeError("SCHEDULE_INVALID", "提醒日期须在明天到一年之内")
        sid = SCHEDULE_PREFIX + secrets.token_hex(4)
        inserted = self._db.execute(
            "INSERT INTO schedules (id, user_id, kind, payee_id, amount, account_id, day_of_month,"
            " on_date, note, status, next_date, created_from, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT (user_id, created_from) WHERE kind = 'reminder'"
            " AND status = 'active' AND created_from LIKE 'calendar:%' DO NOTHING",
            (
                sid,
                user_id,
                c["kind"],
                c.get("payee_id"),
                c.get("amount"),
                c.get("from_account_id"),
                day,
                c.get("date") if day is None else None,
                c["note"],
                "active",
                nxt.isoformat(),
                source,
                self._clock.now().isoformat(),
            ),
        )
        if inserted.rowcount == 0:
            row = self._db.execute(
                "SELECT * FROM schedules WHERE user_id = ? AND kind = 'reminder'"
                " AND status = 'active' AND created_from = ?",
                (user_id, source),
            ).fetchone()
            if row is None:
                raise LocalChangeError("SCHEDULE_CHANGED", "提醒状态已变化，请刷新预算日历")
            return self._schedule(row).view()
        return next(s.view() for s in self.schedules(user_id) if s.id == sid)

    def _reject_duplicate_income(self, user_id: str, c: dict[str, Any]) -> None:
        """同名、同一天、同金额的固定收入已经存在时不再重复创建。

        日历上的手动入口是表单拼话术：连点两下会提交两次，用户确认两遍之后理应只得到一条。
        金额要改，先停用旧的那条再加新的（v1 不做修改工具）。
        """
        for s in self.schedules(user_id):
            if (
                s.kind == "income"
                and s.day_of_month == c.get("day_of_month")
                and s.amount == c.get("amount")
                and s.note == c["note"]
            ):
                raise LocalChangeError(
                    "INCOME_DUPLICATE",
                    f"已经有一条一样的固定收入了：每月 {s.day_of_month} 日「{s.note}」"
                    f"{s.amount} 元。要改金额或日期，请先停用这一条再新增",
                )

    def _create_aa(self, user_id: str, c: dict[str, Any], source: str) -> dict[str, Any]:
        if len(self.aa_trackers(user_id)) >= MAX_AA:
            raise LocalChangeError("TRIGGER_QUOTA", f"最多 {MAX_AA} 个进行中的 AA 跟踪")
        people = c["participants"]
        if not 1 <= len(people) <= MAX_PARTICIPANTS:
            raise LocalChangeError("AA_INVALID", f"AA 参与人须为 1–{MAX_PARTICIPANTS} 人")
        aid = AA_PREFIX + secrets.token_hex(4)
        rows = [{"name": p["name"], "amount": p["amount"], "paid": False} for p in people]
        self._db.execute(
            "INSERT INTO aa (id, user_id, title, participants, until, status, created_from,"
            " created_at) VALUES (?,?,?,?,?,?,?,?)",
            (
                aid,
                user_id,
                c["title"],
                json.dumps(rows, ensure_ascii=False),
                c.get("until"),
                "active",
                source,
                self._clock.now().isoformat(),
            ),
        )
        return next(a.view() for a in self.aa_trackers(user_id) if a.id == aid)

    def _cancel(self, user_id: str, trigger_id: str) -> dict[str, Any]:
        table = "schedules" if trigger_id.startswith(SCHEDULE_PREFIX) else "aa"
        cur = self._db.execute(
            f"UPDATE {table} SET status = 'cancelled'"  # noqa: S608 表名只有两个固定值
            " WHERE id = ? AND user_id = ? AND status = 'active'",
            (trigger_id, user_id),
        )
        if cur.rowcount == 0:
            raise LocalChangeError("TRIGGER_NOT_FOUND", "没有这个进行中的提醒或跟踪")
        return {"trigger_id": trigger_id, "status": "cancelled"}

    # ---------------- 调度引擎用：到点推进、匹配入账、到期 ----------------

    def due_schedules(self, user_id: str, today: date) -> list[Schedule]:
        return [s for s in self.schedules(user_id) if s.next_date <= today]

    def advance(self, schedule: Schedule, today: date) -> None:
        """到点提醒过了：每月的推到下一个还没到的日子，一次性的结束。离线很久只补提醒一次。"""
        with self._lock:
            if schedule.day_of_month is None:
                self._db.execute(
                    "UPDATE schedules SET status = 'done', fired = fired + 1 WHERE id = ?",
                    (schedule.id,),
                )
                return
            nxt = schedule.next_date
            while nxt <= today:
                nxt = add_months(nxt, 1).replace(day=schedule.day_of_month)
            self._db.execute(
                "UPDATE schedules SET next_date = ?, fired = fired + 1 WHERE id = ?",
                (nxt.isoformat(), schedule.id),
            )

    def mark_paid(
        self, user_id: str, counterparty: str, amount: Decimal, at: str
    ) -> list[tuple[AaTracker, dict[str, Any]]]:
        """一笔入账：对方名称包含参与人的称呼、金额等于应收时记为已收（每笔只匹配一人）。"""
        with self._lock:
            for a in self.aa_trackers(user_id):
                for p in a.participants:
                    if p.get("paid") or p["name"] not in counterparty:
                        continue
                    if Decimal(p["amount"]) != amount:
                        continue
                    p.update({"paid": True, "paid_at": at})
                    done = all(x.get("paid") for x in a.participants)
                    self._db.execute(
                        "UPDATE aa SET participants = ?, status = ? WHERE id = ?",
                        (
                            json.dumps(a.participants, ensure_ascii=False),
                            "completed" if done else "active",
                            a.id,
                        ),
                    )
                    updated = AaTracker(
                        a.id, a.title, a.participants, a.until, "completed" if done else "active"
                    )
                    return [(updated, p)]
        return []

    def expire_aa(self, user_id: str, today: date) -> list[AaTracker]:
        out: list[AaTracker] = []
        with self._lock:
            for a in self.aa_trackers(user_id):
                if a.until is not None and date.fromisoformat(a.until) < today:
                    self._db.execute("UPDATE aa SET status = 'expired' WHERE id = ?", (a.id,))
                    out.append(AaTracker(a.id, a.title, a.participants, a.until, "expired"))
        return out

    # ---------------- 主动消息与引擎状态 ----------------

    def notify_once(self, user_id: str, notice: Notice) -> bool:
        """登记一条主动消息；同一个键已经提醒过就返回 False（不重复提醒）。"""
        with self._lock:
            try:
                self._db.execute(
                    "INSERT INTO notices (user_id, key, kind, text, options, at)"
                    " VALUES (?,?,?,?,?,?)",
                    (
                        user_id,
                        notice.key,
                        notice.kind,
                        notice.text,
                        json.dumps(list(notice.options), ensure_ascii=False),
                        self._clock.now().isoformat(),
                    ),
                )
            except sqlite3.IntegrityError:
                return False
        return True

    def notified(self, user_id: str, key: str) -> bool:
        with self._lock:
            row = self._db.execute(
                "SELECT 1 FROM notices WHERE user_id = ? AND key = ?", (user_id, key)
            ).fetchone()
        return row is not None

    def recent_notices(self, user_id: str, since: datetime, limit: int = 5) -> list[Notice]:
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM notices WHERE user_id = ? AND at >= ? ORDER BY seq DESC LIMIT ?",
                (user_id, since.isoformat(), limit),
            ).fetchall()
        return [
            Notice(r["key"], r["kind"], r["text"], tuple(json.loads(r["options"])), r["at"])
            for r in reversed(rows)
        ]

    def get_state(self, user_id: str, key: str) -> str | None:
        with self._lock:
            row = self._db.execute(
                "SELECT value FROM state WHERE user_id = ? AND key = ?", (user_id, key)
            ).fetchone()
        return str(row["value"]) if row else None

    def set_state(self, user_id: str, key: str, value: str | None) -> None:
        with self._lock:
            if value is None:
                self._db.execute("DELETE FROM state WHERE user_id = ? AND key = ?", (user_id, key))
            else:
                self._db.execute(
                    "INSERT INTO state (user_id, key, value) VALUES (?,?,?)"
                    " ON CONFLICT (user_id, key) DO UPDATE SET value = excluded.value",
                    (user_id, key, value),
                )
