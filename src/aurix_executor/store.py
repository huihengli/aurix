"""确认会话持久化（确认执行器设计 §7"执行器进程重启"）。

只保存恢复所需的最少信息：请求、用户、状态、写回结果。不保存令牌、验证码、nonce、完整视图。
重启后：已结束的会话照样能回答重复请求（P3）；未结束的会话标为 SUSPENDED，
等用户重新授权（令牌只在内存里，重启后必然失效）后重新 GET，终态直接写回，
非终态换新 nonce 重新弹框。
"""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime
from pathlib import Path

from aurix_executor.models import ConfirmationOutcome, ConfirmationRequest
from aurix_executor.workflow import ConfirmationSession, SessionState


class SessionStore:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(str(path), check_same_thread=False)
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS confirmations ("
            " id TEXT PRIMARY KEY, operation_id TEXT, user_id TEXT, grant_id TEXT,"
            " state TEXT, request TEXT, outcome TEXT, signals TEXT, created_at TEXT)"
        )
        self._db.commit()

    def save(self, s: ConfirmationSession) -> None:
        with self._lock:
            self._db.execute(
                "INSERT OR REPLACE INTO confirmations VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    s.id,
                    s.operation_id,
                    s.user_id,
                    s.grant_id,
                    s.state.value,
                    s.request.model_dump_json(),
                    s.outcome.model_dump_json() if s.outcome else None,
                    json.dumps(s.signals),
                    s.created_at.isoformat(),
                ),
            )
            self._db.commit()

    def load(self) -> list[ConfirmationSession]:
        with self._lock:
            rows = self._db.execute(
                "SELECT id, user_id, grant_id, state, request, outcome, signals, created_at"
                " FROM confirmations"
            ).fetchall()
        sessions: list[ConfirmationSession] = []
        for cid, user_id, grant_id, state, request, outcome, signals, created_at in rows:
            s = ConfirmationSession(
                id=cid,
                request=ConfirmationRequest.model_validate_json(request),
                user_id=user_id,
                grant_id=grant_id,
                created_at=datetime.fromisoformat(created_at),
                state=SessionState(state),
                outcome=ConfirmationOutcome.model_validate_json(outcome) if outcome else None,
                signals=list(json.loads(signals or "[]")),
            )
            if s.outcome is not None:
                s.state = SessionState.CLOSED
            sessions.append(s)
        return sessions

    def close(self) -> None:
        with self._lock:
            self._db.close()
