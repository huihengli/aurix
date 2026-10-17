"""执行器审计链（确认执行器设计 §9）。

每条记录：`seq / ts(银行时间) / event / fields / prev / hash`，`hash = sha256(prev + 规范化 JSON)`，
改动任何一条都会让它及其后所有记录校验失败，`verify_chain` 返回第一条被篡改的序号。

不记录：令牌、验证码、完整视图明文（含余额）。写入前再做一遍兜底：
去掉敏感键、对所有字符串跑 `redact()`。
"""

from __future__ import annotations

import hashlib
import json
import threading
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from aurix_common.clock import Clock
from aurix_common.redact import redact

GENESIS = "0" * 64

# 不论出现在哪一层都不写入审计的键
_FORBIDDEN_KEYS = frozenset(
    {
        "otp",
        "code_value",
        "token",
        "executor_token",
        "agent_token",
        "runtime_key",
        "secret",
        "summary",
        "balance_after",
        "nonce",
        "ui_session",
    }
)


def _sanitize(value: Any, depth: int = 0) -> Any:
    if depth > 8:
        return None
    if isinstance(value, dict):
        return {
            str(k): _sanitize(v, depth + 1)
            for k, v in value.items()
            if str(k) not in _FORBIDDEN_KEYS
        }
    if isinstance(value, list | tuple):
        return [_sanitize(v, depth + 1) for v in value]
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, int | float | bool) or value is None:
        return value
    return redact(str(value))


def _digest(prev: str, body: dict[str, Any]) -> str:
    raw = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256((prev + raw).encode()).hexdigest()


class AuditLog:
    """追加写的哈希链。`path` 为 None 时只在内存中保留（测试用）。"""

    def __init__(self, clock: Clock, path: Path | None = None) -> None:
        self._clock = clock
        self._path = path
        self._lock = threading.Lock()
        self.records: list[dict[str, Any]] = []
        self._prev = GENESIS
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.exists():
                self.records = list(read_records(path))
                if self.records:
                    self._prev = str(self.records[-1].get("hash", GENESIS))

    def append(self, event: str, **fields: Any) -> dict[str, Any]:
        with self._lock:
            body = {
                "seq": len(self.records) + 1,
                "ts": self._clock.now().isoformat(),
                "event": event,
                "fields": _sanitize(fields),
                "prev": self._prev,
            }
            record = {**body, "hash": _digest(self._prev, body)}
            self.records.append(record)
            self._prev = record["hash"]
            if self._path is not None:
                with self._path.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(record, ensure_ascii=False) + "\n")
            return record

    def events(self, event: str | None = None) -> list[dict[str, Any]]:
        return [r for r in self.records if event is None or r["event"] == event]


def read_records(path: Path) -> Iterable[dict[str, Any]]:
    with path.open(encoding="utf-8") as f:
        for line in f:
            if line.strip():
                yield json.loads(line)


def verify_chain(records: Iterable[dict[str, Any]]) -> int | None:
    """校验哈希链。全部完好返回 None，否则返回第一条有问题的记录的 seq（从 1 起）。"""
    prev = GENESIS
    for i, rec in enumerate(records, start=1):
        body = {k: rec.get(k) for k in ("seq", "ts", "event", "fields", "prev")}
        if rec.get("seq") != i or rec.get("prev") != prev or rec.get("hash") != _digest(prev, body):
            return i
        prev = str(rec["hash"])
    return None
