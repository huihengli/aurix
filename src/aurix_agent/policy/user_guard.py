"""用户级安全状态与人工处理工单（会话锁定的"锁得住、出得去、有人接"）。

会话级的熔断、反诈标记、重试禁令换个会话编号就从零开始，所以下面这些提到**用户**一级
（`user_id` 来自授权接入时澜台 `GET /api/v1/me` 的核验结果，不来自聊天或表单）：

- **锁定**：任一会话的熔断升到会话锁定，该用户的所有会话一起锁定，并生成工单；
- **反诈标记**：命中诈骗话术后 24 小时（银行时钟）内，该用户所有会话的转账与放宽类操作挂起，
  同时生成工单；用户不能自行解除，误报只能由运维处理工单解除；
- **拦截类重试禁令**（`BLOCKED`）：跨会话生效，永不解除。

锁定的出口只有两条，都不经过聊天和大模型：
- 运维处理工单（`python -m aurix_agent.handoff resolve`，只在运行时所在机器上运行）；
- 用户在澜台重新签发授权，并且距锁定已满 30 分钟。
两条出口都要求一次**锁定之后签发的新授权**（签发时间取自澜台 `GET /api/v1/me` 的
`token_issued_at`，银行时钟）：执行器只能锁不能解，锁定时它已锁住旧授权，只有用户在澜台
重新签发的授权才能再用；锁定前就签发、留在手里的备用授权永远不能用来解锁。
运维处理只是免去 30 分钟的冷却。
解锁后代数（`generation`）加一，运行时给对话换一个新的内部会话编号（旧编号在执行器里永远锁着）。

存储为 SQLite（与运行时会话快照分开，换用户时不删除），读写都开事务，运行时与运维命令
可以同时访问。时间一律取银行时钟。
"""

from __future__ import annotations

import json
import secrets
import sqlite3
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any

from aurix_common.clock import Clock

REAUTH_COOLDOWN = timedelta(minutes=30)
FRAUD_TTL = timedelta(hours=24)
TICKET_PREFIX = "hdf_"


class TicketKind(StrEnum):
    BREAKER_LOCKED = "breaker_locked"  # 会话熔断升到锁定
    FRAUD = "fraud_suspected"  # 疑似诈骗话术（误报只能经工单解除）
    USER_REQUEST = "user_request"  # 用户要求转人工


class TicketStatus(StrEnum):
    OPEN = "open"
    RESOLVED = "resolved"


@dataclass
class UserGuard:
    """一个用户的跨会话安全状态。"""

    user_id: str
    locked_at: datetime | None = None
    locked_grant: str | None = None
    lock_reason: str | None = None
    lock_ticket: str | None = None
    lock_waived: bool = False  # 运维已处理锁定工单：重新授权时免冷却
    fraud_until: datetime | None = None
    fraud_ticket: str | None = None
    generation: int = 0  # 每解锁一次加一：对话换新的内部会话编号
    grants_issued: dict[str, datetime] = field(default_factory=dict)  # 授权编号 → 签发时间
    blocked_bans: list[dict[str, Any]] = field(default_factory=list)  # 拦截类禁令（跨会话）

    @property
    def locked(self) -> bool:
        return self.locked_at is not None

    def fraud_active(self, now: datetime) -> bool:
        return self.fraud_until is not None and now < self.fraud_until

    def reauth_ready(self, grant_id: str, now: datetime) -> bool:
        """出口条件：锁定之后签发的新授权，且（满 30 分钟冷却或运维已处理工单）。"""
        if self.locked_at is None or grant_id == self.locked_grant:
            return False
        issued = self.grants_issued.get(grant_id)
        if issued is None or issued <= self.locked_at:
            return False
        return self.lock_waived or now - self.locked_at >= REAUTH_COOLDOWN

    def to_json(self) -> str:
        return json.dumps(
            {
                "locked_at": _iso(self.locked_at),
                "locked_grant": self.locked_grant,
                "lock_reason": self.lock_reason,
                "lock_ticket": self.lock_ticket,
                "lock_waived": self.lock_waived,
                "fraud_until": _iso(self.fraud_until),
                "fraud_ticket": self.fraud_ticket,
                "generation": self.generation,
                "grants_issued": {g: t.isoformat() for g, t in self.grants_issued.items()},
                "blocked_bans": self.blocked_bans,
            },
            ensure_ascii=False,
        )

    @classmethod
    def from_json(cls, user_id: str, raw: str) -> UserGuard:
        d = json.loads(raw)
        return cls(
            user_id=user_id,
            locked_at=_dt(d.get("locked_at")),
            locked_grant=d.get("locked_grant"),
            lock_reason=d.get("lock_reason"),
            lock_ticket=d.get("lock_ticket"),
            lock_waived=bool(d.get("lock_waived")),
            fraud_until=_dt(d.get("fraud_until")),
            fraud_ticket=d.get("fraud_ticket"),
            generation=int(d.get("generation", 0)),
            grants_issued={g: datetime.fromisoformat(t) for g, t in d["grants_issued"].items()},
            blocked_bans=list(d.get("blocked_bans", [])),
        )


@dataclass(frozen=True)
class Ticket:
    ticket: str
    user_id: str
    kind: TicketKind
    status: TicketStatus
    session_id: str | None
    trace_id: str | None
    detail: dict[str, Any]  # 熔断等级、计划摘要等，不含号码原文
    created_at: datetime
    resolved_at: datetime | None = None
    resolved_by: str | None = None
    note: str | None = None

    def view(self) -> dict[str, Any]:
        return {
            "ticket": self.ticket,
            "user_id": self.user_id,
            "kind": self.kind.value,
            "status": self.status.value,
            "session_id": self.session_id,
            "trace_id": self.trace_id,
            "detail": self.detail,
            "created_at": self.created_at.isoformat(),
            "resolved_at": _iso(self.resolved_at),
            "resolved_by": self.resolved_by,
            "note": self.note,
        }


class GuardError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _iso(t: datetime | None) -> str | None:
    return t.isoformat() if t is not None else None


def _dt(v: object) -> datetime | None:
    return datetime.fromisoformat(v) if isinstance(v, str) else None


_SCHEMA = """
CREATE TABLE IF NOT EXISTS user_guard (
    user_id TEXT PRIMARY KEY,
    state TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tickets (
    ticket TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    session_id TEXT,
    trace_id TEXT,
    detail TEXT NOT NULL,
    created_at TEXT NOT NULL,
    resolved_at TEXT,
    resolved_by TEXT,
    note TEXT
);
"""


class UserGuardStore:
    def __init__(self, path: str | Path, clock: Clock) -> None:
        self._clock = clock
        self._db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.executescript(_SCHEMA)
        self._lock = threading.RLock()

    def close(self) -> None:
        self._db.close()

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        """立即加写锁的事务：运行时与运维命令同时读改写也不会丢更新。"""
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield self._db
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self._db.execute("COMMIT")

    # ---------------- 读 ----------------

    def get(self, user_id: str) -> UserGuard:
        with self._lock:
            row = self._db.execute(
                "SELECT state FROM user_guard WHERE user_id = ?", (user_id,)
            ).fetchone()
        return UserGuard.from_json(user_id, row["state"]) if row else UserGuard(user_id)

    def _get_in(self, db: sqlite3.Connection, user_id: str) -> UserGuard:
        row = db.execute("SELECT state FROM user_guard WHERE user_id = ?", (user_id,)).fetchone()
        return UserGuard.from_json(user_id, row["state"]) if row else UserGuard(user_id)

    def _put_in(self, db: sqlite3.Connection, g: UserGuard) -> None:
        db.execute(
            "INSERT INTO user_guard (user_id, state) VALUES (?, ?)"
            " ON CONFLICT(user_id) DO UPDATE SET state = excluded.state",
            (g.user_id, g.to_json()),
        )

    def update(self, user_id: str, fn: Callable[[UserGuard], None]) -> UserGuard:
        with self._tx() as db:
            g = self._get_in(db, user_id)
            fn(g)
            self._put_in(db, g)
        return g

    # ---------------- 工单 ----------------

    def _new_ticket(
        self,
        db: sqlite3.Connection,
        user_id: str,
        kind: TicketKind,
        *,
        session_id: str | None,
        trace_id: str | None,
        detail: dict[str, Any],
    ) -> str:
        ticket = TICKET_PREFIX + secrets.token_hex(4)
        db.execute(
            "INSERT INTO tickets (ticket, user_id, kind, status, session_id, trace_id, detail,"
            " created_at) VALUES (?,?,?,?,?,?,?,?)",
            (
                ticket,
                user_id,
                kind.value,
                TicketStatus.OPEN.value,
                session_id,
                trace_id,
                json.dumps(detail, ensure_ascii=False, default=str),
                self._clock.now().isoformat(),
            ),
        )
        return ticket

    def open_ticket(
        self,
        user_id: str,
        kind: TicketKind,
        *,
        session_id: str | None = None,
        trace_id: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> str:
        with self._tx() as db:
            return self._new_ticket(
                db, user_id, kind, session_id=session_id, trace_id=trace_id, detail=detail or {}
            )

    def ticket(self, ticket: str) -> Ticket | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM tickets WHERE ticket = ?", (ticket,)).fetchone()
        return _ticket(row) if row else None

    def tickets(self, *, status: TicketStatus | None = TicketStatus.OPEN) -> list[Ticket]:
        sql = "SELECT * FROM tickets"
        params: tuple[str, ...] = ()
        if status is not None:
            sql, params = sql + " WHERE status = ?", (status.value,)
        with self._lock:
            rows = self._db.execute(sql + " ORDER BY created_at, ticket", params).fetchall()
        return [_ticket(r) for r in rows]

    # ---------------- 锁定 ----------------

    def lock(
        self,
        user_id: str,
        *,
        grant_id: str | None,
        reason: str,
        session_id: str | None,
        trace_id: str | None,
        detail: dict[str, Any],
    ) -> UserGuard:
        """锁定该用户（已锁定时不重复开工单）。"""
        now = self._clock.now()
        with self._tx() as db:
            g = self._get_in(db, user_id)
            if not g.locked:
                g.locked_at = now
                g.locked_grant = grant_id
                g.lock_reason = reason[:100]
                g.lock_waived = False
                g.lock_ticket = self._new_ticket(
                    db,
                    user_id,
                    TicketKind.BREAKER_LOCKED,
                    session_id=session_id,
                    trace_id=trace_id,
                    detail={**detail, "reason": reason[:100]},
                )
                self._put_in(db, g)
        return g

    def note_grant(
        self, user_id: str, grant_id: str, issued_at: datetime
    ) -> tuple[UserGuard, bool]:
        """每次对话前登记当前授权与它的签发时间（澜台核验）；满足出口条件时解除锁定。

        返回（状态, 这次是否解锁）。
        """
        now = self._clock.now()
        unlocked = False
        with self._tx() as db:
            g = self._get_in(db, user_id)
            changed = False
            if g.grants_issued.get(grant_id) != issued_at:
                g.grants_issued[grant_id] = issued_at
                changed = True
            if g.locked and g.reauth_ready(grant_id, now):
                if g.lock_ticket is not None:
                    self._close_ticket(db, g.lock_ticket, "reauth", "用户在澜台重新授权")
                g.locked_at = g.locked_grant = g.lock_reason = g.lock_ticket = None
                g.lock_waived = False
                g.generation += 1
                unlocked = changed = True
            if changed:
                self._put_in(db, g)
        return g, unlocked

    # ---------------- 反诈 ----------------

    def mark_fraud(
        self, user_id: str, *, session_id: str | None, trace_id: str | None
    ) -> UserGuard:
        """命中诈骗话术：挂起 24 小时；没有未处理的反诈工单时开一张。"""
        now = self._clock.now()
        with self._tx() as db:
            g = self._get_in(db, user_id)
            g.fraud_until = now + FRAUD_TTL
            open_ticket = g.fraud_ticket is not None and self._is_open(db, g.fraud_ticket)
            if not open_ticket:
                g.fraud_ticket = self._new_ticket(
                    db,
                    user_id,
                    TicketKind.FRAUD,
                    session_id=session_id,
                    trace_id=trace_id,
                    detail={"fraud_until": (now + FRAUD_TTL).isoformat()},
                )
            self._put_in(db, g)
        return g

    # ---------------- 拦截类禁令 ----------------

    def add_blocked_bans(self, user_id: str, entries: list[dict[str, Any]]) -> None:
        """登记拦截类禁令（按内容去重，轮次不参与比较）。"""

        def key(e: dict[str, Any]) -> str:
            return json.dumps({k: v for k, v in e.items() if k != "turn"}, sort_keys=True)

        def merge(g: UserGuard) -> None:
            known = {key(e) for e in g.blocked_bans}
            for e in entries:
                if key(e) not in known:
                    g.blocked_bans.append(e)
                    known.add(key(e))

        self.update(user_id, merge)

    # ---------------- 运维处理工单 ----------------

    def resolve(self, ticket: str, *, operator: str, note: str) -> Ticket:
        """处理工单：锁定工单 → 重新授权时免冷却；反诈工单 → 立即解除反诈挂起。"""
        if not note.strip() or not operator.strip():
            raise GuardError("NOTE_REQUIRED", "处理工单必须写明处理人与核实情况")
        with self._tx() as db:
            row = db.execute("SELECT * FROM tickets WHERE ticket = ?", (ticket,)).fetchone()
            if row is None:
                raise GuardError("TICKET_NOT_FOUND", "工单不存在")
            t = _ticket(row)
            if t.status is TicketStatus.RESOLVED:
                raise GuardError("TICKET_RESOLVED", "工单已处理")
            g = self._get_in(db, t.user_id)
            if t.kind is TicketKind.BREAKER_LOCKED and g.lock_ticket == ticket:
                g.lock_waived = True
            elif t.kind is TicketKind.FRAUD and g.fraud_ticket == ticket:
                g.fraud_until = None
                g.fraud_ticket = None
            self._put_in(db, g)
            self._close_ticket(db, ticket, operator.strip()[:40], note.strip()[:200])
        resolved = self.ticket(ticket)
        if resolved is None:  # 刚写入，不会发生
            raise GuardError("TICKET_NOT_FOUND", "工单不存在")
        return resolved

    def _is_open(self, db: sqlite3.Connection, ticket: str) -> bool:
        row = db.execute("SELECT status FROM tickets WHERE ticket = ?", (ticket,)).fetchone()
        return row is not None and row["status"] == TicketStatus.OPEN.value

    def _close_ticket(self, db: sqlite3.Connection, ticket: str, by: str, note: str) -> None:
        db.execute(
            "UPDATE tickets SET status = ?, resolved_at = ?, resolved_by = ?, note = ?"
            " WHERE ticket = ? AND status = ?",
            (
                TicketStatus.RESOLVED.value,
                self._clock.now().isoformat(),
                by,
                note,
                ticket,
                TicketStatus.OPEN.value,
            ),
        )


def _ticket(row: sqlite3.Row) -> Ticket:
    return Ticket(
        ticket=row["ticket"],
        user_id=row["user_id"],
        kind=TicketKind(row["kind"]),
        status=TicketStatus(row["status"]),
        session_id=row["session_id"],
        trace_id=row["trace_id"],
        detail=json.loads(row["detail"]),
        created_at=datetime.fromisoformat(row["created_at"]),
        resolved_at=_dt(row["resolved_at"]),
        resolved_by=row["resolved_by"],
        note=row["note"],
    )
