"""按用户共享的在途扣款表（日累计的跨会话部分，`docs/Agent架构设计.md` §4.2）。

每个会话的待处理操作表（`PendingOperations`）只认识本会话 prepare 出来的操作。同一用户在
两个会话里几乎同时各 prepare 一笔 600 元：澜台的 `today_transferred_out` 只统计已执行的转账，
两边都看不到对方，各判黄级，合计 1200 元却一次短信验证都没有（安全自评 K15）。

这里把每个会话里"计入日累计"的未终态操作按用户汇总：
- 会话的待处理操作表每次登记 / 更新状态都同步写到这里（`PendingOperations.subscribe`）；
- 日累计 = 澜台已发生 + **本用户其它会话的在途金额** + 本会话在途 + 本计划；
- 同一用户的"刷新当日数据 → 复核 → prepare → 登记"由 `lock(user_id)` 串行，后到的会话
  一定能看到先到会话刚 prepare 的金额。锁在 prepare 返回后立即释放，不等用户点确认框。

宁可多算：过了 `expires_at` 才不再计入（澜台的操作到期自然失效）；会话被换出内存后，
它的操作即使在银行界面被确认，这里也只会在到期前多算一会儿——只会更严，不会更松。
存储为 SQLite，运行时重启后仍在。
"""

from __future__ import annotations

import asyncio
import sqlite3
import threading
from datetime import datetime, timedelta
from decimal import Decimal

from aurix_agent.bank.models import OperationStatus
from aurix_agent.bank.registry import PendingOperation
from aurix_agent.policy.catalog import tool_meta
from aurix_common.clock import Clock

ZERO = Decimal("0")
KEEP = timedelta(days=2)  # 终态 / 过期记录保留多久（只为排查，不参与计算）

_SCHEMA = """
CREATE TABLE IF NOT EXISTS inflight (
    operation_id TEXT PRIMARY KEY, user_id TEXT NOT NULL, session_id TEXT NOT NULL,
    tool TEXT NOT NULL, amount_cents INTEGER NOT NULL, status TEXT NOT NULL,
    active INTEGER NOT NULL, expires_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS inflight_user ON inflight (user_id, active);
"""


def counts(op: PendingOperation) -> bool:
    """只登记计入日累计的转账 / 支付，且金额已知。"""
    meta = tool_meta(op.tool)
    return meta is not None and meta.counts_daily_cumulative and op.amount is not None


class InflightDebits:
    def __init__(self, clock: Clock, path: str = ":memory:") -> None:
        self._clock = clock
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.executescript(_SCHEMA)
        self._mutex = threading.Lock()
        self._locks: dict[str, asyncio.Lock] = {}

    def close(self) -> None:
        self._db.close()

    def lock(self, user_id: str) -> asyncio.Lock:
        """同一用户跨会话的 prepare 锁：从复核日累计到 prepare 结果登记完成。"""
        lk = self._locks.get(user_id)
        if lk is None:
            lk = self._locks[user_id] = asyncio.Lock()
        return lk

    def record(self, user_id: str, session_id: str, op: PendingOperation) -> None:
        """登记或刷新一笔操作（待处理操作表的监听器）。"""
        if not counts(op) or op.amount is None:
            return
        cents = int((op.amount * 100).to_integral_value())
        with self._mutex:
            self._db.execute(
                "INSERT INTO inflight (operation_id, user_id, session_id, tool, amount_cents,"
                " status, active, expires_at) VALUES (?,?,?,?,?,?,?,?)"
                " ON CONFLICT(operation_id) DO UPDATE SET status = excluded.status,"
                " active = excluded.active, expires_at = excluded.expires_at",
                (
                    op.operation_id,
                    user_id,
                    session_id,
                    op.tool,
                    cents,
                    op.status.value,
                    0 if op.is_terminal else 1,
                    op.expires_at.timestamp(),
                ),
            )

    def elsewhere(self, user_id: str, session_id: str, now: datetime | None = None) -> Decimal:
        """本用户**其它会话**里未终态、未过期的转账 / 支付金额合计。"""
        at = (now or self._clock.now()).timestamp()
        with self._mutex:
            self._db.execute(
                "DELETE FROM inflight WHERE expires_at < ?", (at - KEEP.total_seconds(),)
            )
            row = self._db.execute(
                "SELECT COALESCE(SUM(amount_cents), 0) FROM inflight"
                " WHERE user_id = ? AND session_id != ? AND active = 1 AND expires_at > ?",
                (user_id, session_id, at),
            ).fetchone()
        return Decimal(int(row[0])) / 100

    def status_of(self, operation_id: str) -> OperationStatus | None:
        """测试与排查用。"""
        with self._mutex:
            row = self._db.execute(
                "SELECT status FROM inflight WHERE operation_id = ?", (operation_id,)
            ).fetchone()
        return OperationStatus(row[0]) if row else None
