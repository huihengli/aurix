"""Ref Vault 的加密持久化（断线恢复用）。

- 整个 Vault 序列化后用 Fernet（AES-128-CBC + HMAC-SHA256）加密，库里没有号码明文；
- 生命周期是会话级：会话结束时 `delete`，或自首次保存起超过 24 小时（按银行时钟）后清除；
- 密钥来自 `REF_VAULT_KEY`；未配置时使用进程内临时密钥，重启后旧记录无法解密，按不存在处理。
"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

from aurix_agent.refs.vault import RefVault
from aurix_common.clock import Clock

DEFAULT_TTL = timedelta(hours=24)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS ref_vault (
    session_id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    blob BLOB NOT NULL
)
"""


def _utc(t: datetime) -> str:
    # 统一存 UTC，字符串比较即时间比较（银行时区可能变化）
    return t.astimezone(UTC).isoformat()


def new_key() -> bytes:
    return Fernet.generate_key()


class EncryptedVaultStore:
    def __init__(
        self,
        path: str | Path,
        key: bytes,
        clock: Clock,
        ttl: timedelta = DEFAULT_TTL,
    ) -> None:
        self._fernet = Fernet(key)
        self._clock = clock
        self._ttl = ttl
        self._db = sqlite3.connect(str(path), check_same_thread=False)
        self._db.execute(_SCHEMA)
        self._db.commit()

    def close(self) -> None:
        self._db.close()

    def save(self, session_id: str, vault: RefVault) -> None:
        now = self._clock.now()
        blob = self._fernet.encrypt(json.dumps(vault.to_payload()).encode("utf-8"))
        row = self._db.execute(
            "SELECT created_at FROM ref_vault WHERE session_id = ?", (session_id,)
        ).fetchone()
        created = datetime.fromisoformat(row[0]) if row else now
        self._db.execute(
            "INSERT OR REPLACE INTO ref_vault (session_id, created_at, expires_at, blob)"
            " VALUES (?, ?, ?, ?)",
            (session_id, _utc(created), _utc(created + self._ttl), blob),
        )
        self._db.commit()

    def load(self, session_id: str) -> RefVault | None:
        row = self._db.execute(
            "SELECT expires_at, blob FROM ref_vault WHERE session_id = ?", (session_id,)
        ).fetchone()
        if row is None:
            return None
        if self._clock.now() >= datetime.fromisoformat(row[0]):
            self.delete(session_id)
            return None
        try:
            payload = json.loads(self._fernet.decrypt(row[1]))
        except InvalidToken:
            # 密钥已更换（如重启后使用了新的临时密钥）：旧记录不可恢复，直接清掉
            self.delete(session_id)
            return None
        return RefVault.from_payload(payload, self._clock)

    def delete(self, session_id: str) -> None:
        self._db.execute("DELETE FROM ref_vault WHERE session_id = ?", (session_id,))
        self._db.commit()

    def purge_expired(self) -> int:
        cur = self._db.execute(
            "DELETE FROM ref_vault WHERE expires_at <= ?", (_utc(self._clock.now()),)
        )
        self._db.commit()
        return cur.rowcount
