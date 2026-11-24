"""对话历史（聊天页回看最近几次对话）的加密持久化。

与 `graph/persist.py` 的会话快照分开存，因为两者目的与寿命不同：
- 快照给"恢复运行状态"用：含号码原文（`NodeRun.bank_args`）、放行凭证与引用 Vault，
  自首次保存起 24 小时，会话结束或换用户即删；
- 这里只存"用户当时看到的文字"（已渲染成尾号、已脱敏），自最近一轮起保留 3 天，供聊天页回看。

分开的好处：快照过期不该让历史一起消失；历史也不该把号码原文多留两天。

几点约定：
- 每条消息整行 Fernet 加密（与 Ref Vault 同一把 `REF_VAULT_KEY`），库里没有对话明文；
- `base_id` 是聊天页的对话编号。用户被锁后重新授权时，运行时会把内部会话编号换成
  `{base_id}-g{代数}`；历史按 `base_id` 归类，同一段对话不会裂成两段（`base_id_of`）；
- 容量有上限（每个用户 20 段、每段 200 轮），到期或超限即删，不做无限增长；
- 写入的内容必须已经渲染过：这里不还原引用编号，也不做脱敏（渲染时已经做过）。
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet, InvalidToken

from aurix_common.clock import Clock

# 自最近一轮对话起保留多久（按银行时钟）。演示脚本跨天用得上，再长就没有必要了
HISTORY_TTL = timedelta(days=3)
MAX_CONVERSATIONS = 20  # 每个用户最多回看的对话段数，超出删最久没动过的
MAX_TURNS = 200  # 每段对话最多保留的轮数，超出删最早的
SUMMARY_CHARS = 60  # 对话摘要（第一句用户原话）的截断长度

_SCHEMA = """
CREATE TABLE IF NOT EXISTS conversation (
    base_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    created_bank TEXT NOT NULL,
    updated_bank TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    PRIMARY KEY (base_id, user_id)
);
CREATE TABLE IF NOT EXISTS turn_record (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    base_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    at TEXT NOT NULL,
    blob BLOB NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_turn_owner ON turn_record (base_id, user_id, seq);
"""

_GENERATION = re.compile(r"-g\d+$")


def base_id_of(session_id: str) -> str:
    """内部会话编号 → 聊天页的对话编号：解锁后编号带 `-g{代数}`，历史要归到同一段。"""
    return _GENERATION.sub("", session_id)


def _utc(t: datetime) -> str:
    # 统一存 UTC，字符串比较即时间比较（银行时区可能变化）
    return t.astimezone(UTC).isoformat()


class HistoryStore:
    """`DATA_DIR/history.sqlite3`：对话历史（Fernet 密文），只给聊天页回看用。

    只读回看：这里的记录不参与任何判定，也不会被重新喂给大模型（上下文只取会话状态里的
    `history`，见 `graph/context.py`）。删掉整段历史只影响回看，不影响会话本身。
    """

    def __init__(
        self,
        path: str | Path,
        key: bytes,
        clock: Clock,
        ttl: timedelta = HISTORY_TTL,
    ) -> None:
        self._fernet = Fernet(key)
        self._clock = clock
        self._ttl = ttl
        self._db = sqlite3.connect(str(path), check_same_thread=False)
        self._db.executescript(_SCHEMA)
        self._db.commit()

    def close(self) -> None:
        self._db.close()

    # ==================================================================
    # 写
    # ==================================================================

    def append(
        self,
        *,
        session_id: str,
        user_id: str,
        user: str,
        assistant: str,
        trace_id: str | None = None,
        kind: str | None = None,
        options: list[str] | None = None,
        plan: dict[str, Any] | None = None,
        plan_view: dict[str, Any] | None = None,
        cards: list[dict[str, Any]] | None = None,
        fallback: bool = False,
    ) -> None:
        """记一轮对话。`user` 与 `assistant` 必须已经渲染过（尾号、通知），不接受号码原文。

        `plan_view` 是给回看画计划卡的脱敏预览（节点、分级、日累计），刷新后仍能展开 DAG。
        """
        now = self._clock.now()
        base = base_id_of(session_id)
        payload = {
            "user": user,
            "assistant": assistant,
            "trace_id": trace_id,
            "kind": kind,
            "options": list(options or []),
            "plan": plan,
            "plan_view": plan_view,
            "cards": list(cards or []),
            "fallback": fallback,
        }
        blob = self._fernet.encrypt(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
        row = self._db.execute(
            "SELECT created_at, created_bank FROM conversation WHERE base_id = ? AND user_id = ?",
            (base, user_id),
        ).fetchone()
        created = (row[0], row[1]) if row else (_utc(now), now.isoformat())
        self._db.execute(
            "INSERT OR REPLACE INTO conversation"
            " (base_id, user_id, created_at, updated_at, created_bank, updated_bank, expires_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                base,
                user_id,
                created[0],
                _utc(now),
                created[1],
                now.isoformat(),
                _utc(now + self._ttl),
            ),
        )
        self._db.execute(
            "INSERT INTO turn_record (base_id, user_id, at, blob) VALUES (?, ?, ?, ?)",
            (base, user_id, now.isoformat(), blob),
        )
        self._trim_turns(base, user_id)
        self._trim_conversations(user_id)
        self._db.commit()

    def _trim_turns(self, base: str, user_id: str) -> None:
        self._db.execute(
            "DELETE FROM turn_record WHERE base_id = ? AND user_id = ? AND seq NOT IN ("
            " SELECT seq FROM turn_record WHERE base_id = ? AND user_id = ?"
            " ORDER BY seq DESC LIMIT ?)",
            (base, user_id, base, user_id, MAX_TURNS),
        )

    def _trim_conversations(self, user_id: str) -> None:
        rows = self._db.execute(
            "SELECT base_id FROM conversation WHERE user_id = ?"
            " ORDER BY updated_at DESC LIMIT -1 OFFSET ?",
            (user_id, MAX_CONVERSATIONS),
        ).fetchall()
        for (base,) in rows:
            self.delete(str(base), user_id)

    # ==================================================================
    # 读
    # ==================================================================

    def conversations(self, user_id: str, limit: int = 10) -> list[dict[str, Any]]:
        """该用户最近活跃的对话（新到旧）。摘要是这段对话里的第一句用户原话。

        第一轮就解不开的对话（多半是换了 `REF_VAULT_KEY`，那把钥匙已经没了）不再列出来，
        顺手删掉——留着只会显示成"有轮数、没内容"的空壳，用户看到的是"历史坏了"。
        只有个别轮次损坏的对话仍然保留，`turns()` 跳过坏行。
        """
        self.purge_expired()
        rows = self._db.execute(
            "SELECT c.base_id, c.created_bank, c.updated_bank, c.expires_at,"
            " (SELECT COUNT(*) FROM turn_record t"
            "  WHERE t.base_id = c.base_id AND t.user_id = c.user_id)"
            " FROM conversation c WHERE c.user_id = ?"
            " ORDER BY c.updated_at DESC LIMIT ?",
            (user_id, max(0, limit)),
        ).fetchall()
        out: list[dict[str, Any]] = []
        unreadable: list[str] = []
        for base, created, updated, expires, turns in rows:
            first = self._db.execute(
                "SELECT blob FROM turn_record"
                " WHERE base_id = ? AND user_id = ? ORDER BY seq LIMIT 1",
                (base, user_id),
            ).fetchone()
            summary = ""
            if first is not None:
                payload = self._decrypt(first[0])
                if payload is None:
                    unreadable.append(str(base))
                    continue
                summary = " ".join(str(payload.get("user") or "").split())[:SUMMARY_CHARS]
            out.append(
                {
                    "session_id": str(base),
                    "created_at": str(created),
                    "updated_at": str(updated),
                    "expires_at": str(expires),
                    "turns": int(turns),
                    "summary": summary,
                }
            )
        for base in unreadable:
            self.delete(base, user_id)
        return out

    def turns(self, session_id: str, user_id: str, limit: int = MAX_TURNS) -> list[dict[str, Any]]:
        """一段对话的消息（旧到新）。解密不了的记录跳过，不把回看接口打挂。"""
        self.purge_expired()
        rows = self._db.execute(
            "SELECT seq, at, blob FROM turn_record WHERE base_id = ? AND user_id = ?"
            " ORDER BY seq DESC LIMIT ?",
            (base_id_of(session_id), user_id, max(0, limit)),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for seq, at, blob in reversed(rows):
            payload = self._decrypt(blob)
            if payload is None:
                continue
            out.append(
                {
                    "seq": int(seq),
                    "at": str(at),
                    "user": str(payload.get("user") or ""),
                    "assistant": str(payload.get("assistant") or ""),
                    "trace_id": payload.get("trace_id"),
                    "kind": payload.get("kind"),
                    "options": [str(o) for o in (payload.get("options") or [])],
                    "plan": payload.get("plan"),
                    "plan_view": payload.get("plan_view"),
                    "cards": list(payload.get("cards") or []),
                    "fallback": payload.get("fallback") is True,
                }
            )
        return out

    def count(self, session_id: str, user_id: str) -> int:
        row = self._db.execute(
            "SELECT COUNT(*) FROM turn_record WHERE base_id = ? AND user_id = ?",
            (base_id_of(session_id), user_id),
        ).fetchone()
        return int(row[0]) if row is not None else 0

    def _decrypt(self, blob: bytes) -> dict[str, Any] | None:
        try:
            payload = json.loads(self._fernet.decrypt(blob))
        except (InvalidToken, ValueError):
            # 密钥换了（例如这次启动用的是新的临时密钥）或记录损坏：跳过，不崩
            return None
        return payload if isinstance(payload, dict) else None

    # ==================================================================
    # 清理
    # ==================================================================

    def delete(self, base_id: str, user_id: str) -> None:
        self._db.execute(
            "DELETE FROM turn_record WHERE base_id = ? AND user_id = ?", (base_id, user_id)
        )
        self._db.execute(
            "DELETE FROM conversation WHERE base_id = ? AND user_id = ?", (base_id, user_id)
        )
        self._db.commit()

    def delete_other_users(self, user_id: str) -> int:
        """换了用户的授权：旧用户的历史一律不能再看（与快照的 `delete_other_users` 同理）。"""
        rows = self._db.execute(
            "SELECT base_id, user_id FROM conversation WHERE user_id != ?", (user_id,)
        ).fetchall()
        for base, uid in rows:
            self.delete(str(base), str(uid))
        return len(rows)

    def purge_expired(self) -> int:
        now = _utc(self._clock.now())
        rows = self._db.execute(
            "SELECT base_id, user_id FROM conversation WHERE expires_at <= ?", (now,)
        ).fetchall()
        for base, uid in rows:
            self.delete(str(base), str(uid))
        # 没有对话行归属的残留消息（上一次清理被打断时留下的）
        self._db.execute(
            "DELETE FROM turn_record WHERE base_id NOT IN (SELECT base_id FROM conversation)"
        )
        self._db.commit()
        return len(rows)
