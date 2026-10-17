"""执行器审计链（确认执行器设计 §9）。

三层防护里的前两层在这里（第三层"外部锚定"随 S5 做，见实施计划）：

1. **哈希链 + 签名检查点**：每条记录 `seq / ts(银行时间) / event / fields / prev / hash`，
   `hash = sha256(prev + 规范化 JSON)`。每次进程启动生成一对 Ed25519 密钥（私钥只在内存），
   公钥写进本段的第一条 `audit_key` 记录；每 N 条、收到见证、进程退出时追加一条 `checkpoint`，
   用私钥签"序号 + 链头哈希"。进程退出后私钥就没了，之前的段谁也改不了还让签名对得上；
   重启后旧段仍能用记录里的公钥校验。
2. **见证运行时审计**：运行时定期把自己审计链的（序号, 链头哈希）报过来，记成 `witness` 并立即
   签检查点。运行时之后即使被攻破，也改不了已被见证的那段历史（`verify_audit` 拿运行时的
   审计文件逐条对照）。

边界（要如实说明）：能改整个文件的人可以连 `audit_key` 一起换成自己的密钥、整段重造。
这只能靠把公钥指纹 / 检查点锚定到 Aurix 之外来发现（第三层）。

不记录：令牌、验证码、完整视图明文（含余额）。写入前去掉敏感键、对字符串跑脱敏；
哈希、签名、公钥这类摘要字段按 `redact_field` 原样保留，否则会被误当成号码打码。
"""

from __future__ import annotations

import base64
import hashlib
import json
import threading
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from aurix_common.clock import Clock
from aurix_common.redact import redact, redact_field

GENESIS = "0" * 64
CHECKPOINT_EVERY = 50
_SIG_DOMAIN = "aurix-executor-audit/v1"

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


def _sanitize(value: Any, depth: int = 0, key: str = "") -> Any:
    if depth > 8:
        return None
    if isinstance(value, dict):
        return {
            str(k): _sanitize(v, depth + 1, str(k))
            for k, v in value.items()
            if str(k) not in _FORBIDDEN_KEYS
        }
    if isinstance(value, list | tuple):
        return [_sanitize(v, depth + 1, key) for v in value]
    if isinstance(value, str):
        return redact_field(key, value)
    if isinstance(value, int | float | bool) or value is None:
        return value
    return redact(str(value))


def _digest(prev: str, body: dict[str, Any]) -> str:
    raw = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256((prev + raw).encode()).hexdigest()


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode()


def checkpoint_message(key_id: str, upto_seq: int, upto_hash: str) -> bytes:
    return f"{_SIG_DOMAIN}|{key_id}|{upto_seq}|{upto_hash}".encode()


class CheckpointSigner:
    """本进程的签名密钥。私钥只在内存里，不落盘、不导出。"""

    def __init__(self) -> None:
        self._key = Ed25519PrivateKey.generate()
        raw = self._key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
        self.public_key = _b64(raw)
        # 公钥指纹：给用户核对 / 锚定到外部用
        self.key_id = hashlib.sha256(raw).hexdigest()[:32]

    def __repr__(self) -> str:
        return f"CheckpointSigner(key_id={self.key_id})"

    def sign(self, upto_seq: int, upto_hash: str) -> str:
        return _b64(self._key.sign(checkpoint_message(self.key_id, upto_seq, upto_hash)))


class AuditLog:
    """追加写的哈希链。`path` 为 None 时只在内存中保留；不给 signer 时不签检查点。"""

    def __init__(
        self,
        clock: Clock,
        path: Path | None = None,
        *,
        signer: CheckpointSigner | None = None,
        checkpoint_every: int = CHECKPOINT_EVERY,
    ) -> None:
        self._clock = clock
        self._path = path
        self._signer = signer
        self._every = checkpoint_every
        self._lock = threading.Lock()
        self.records: list[dict[str, Any]] = []
        self._prev = GENESIS
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.exists():
                self.records = list(read_records(path))
                if self.records:
                    self._prev = str(self.records[-1].get("hash", GENESIS))
        self._last_signed = 0
        if signer is not None:
            with self._lock:
                self._write(
                    "audit_key", key_id=signer.key_id, public_key=signer.public_key, alg="ed25519"
                )

    @property
    def key_id(self) -> str | None:
        return self._signer.key_id if self._signer else None

    def append(self, event: str, **fields: Any) -> dict[str, Any]:
        with self._lock:
            record = self._write(event, **fields)
            if self._signer is not None and record["seq"] - self._last_signed >= self._every:
                self._checkpoint("periodic")
            return record

    def checkpoint(self, reason: str) -> dict[str, Any] | None:
        """立即签一个检查点（收到见证、进程退出时调用）。没有新记录时不重复签。"""
        with self._lock:
            return self._checkpoint(reason)

    def events(self, event: str | None = None) -> list[dict[str, Any]]:
        return [r for r in self.records if event is None or r["event"] == event]

    # ---- 内部（持锁调用） ----

    def _checkpoint(self, reason: str) -> dict[str, Any] | None:
        if self._signer is None or not self.records:
            return None
        upto = self.records[-1]
        if upto["seq"] <= self._last_signed or upto["event"] == "checkpoint":
            return None
        sig = self._signer.sign(upto["seq"], upto["hash"])
        record = self._write(
            "checkpoint",
            key_id=self._signer.key_id,
            upto_seq=upto["seq"],
            upto_hash=upto["hash"],
            reason=reason,
            sig=sig,
        )
        self._last_signed = record["seq"]
        return record

    def _write(self, event: str, **fields: Any) -> dict[str, Any]:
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


# ---------------- 校验 ----------------


@dataclass
class AuditReport:
    total: int
    chain_bad_seq: int | None = None
    problems: list[str] = field(default_factory=list)
    key_ids: list[str] = field(default_factory=list)  # 各段的公钥指纹（按出现顺序）
    last_signed_seq: int = 0  # 最后一个有效检查点覆盖到的序号
    witnesses: int = 0
    runtime_verified_upto: int = 0  # 运行时审计里已被见证且对得上的最大序号

    @property
    def ok(self) -> bool:
        return self.chain_bad_seq is None and not self.problems

    @property
    def unsigned_tail(self) -> int:
        """最后一个检查点之后、还没被签名覆盖的记录数（进程异常退出时会有）。"""
        return self.total - self.last_signed_seq


def _verify_sig(public_key: str, key_id: str, rec: dict[str, Any]) -> bool:
    f = rec.get("fields") or {}
    try:
        raw = base64.urlsafe_b64decode(public_key)
        if hashlib.sha256(raw).hexdigest()[:32] != key_id:
            return False
        Ed25519PublicKey.from_public_bytes(raw).verify(
            base64.urlsafe_b64decode(str(f.get("sig", ""))),
            checkpoint_message(key_id, int(f["upto_seq"]), str(f["upto_hash"])),
        )
    except (InvalidSignature, ValueError, KeyError, TypeError):
        return False
    return True


def verify_audit(
    records: Sequence[dict[str, Any]],
    runtime_records: Sequence[dict[str, Any]] | None = None,
    *,
    expected_key_ids: Sequence[str] = (),
    expected_checkpoints: Sequence[str] = (),
) -> AuditReport:
    """校验执行器审计：哈希链、每个检查点的签名，以及（给了运行时审计时）每条见证。

    运行时审计链本身是否完整，用 `python -m aurix_agent.audit verify` 校验；这里只确认
    被见证过的（序号, 链头哈希）在运行时文件里原样存在。

    外部锚定（第三层）：`expected_key_ids` 是用户在授权接入页 / 计划结果里记下的公钥指纹，
    `expected_checkpoints` 是记下的检查点哈希。整段替换审计（换新密钥重造）后指纹对不上；
    截掉记下的检查点之后，文件里就找不到它。
    """
    report = AuditReport(total=len(records), chain_bad_seq=verify_chain(records))
    by_seq = {r.get("seq"): r for r in records}
    keys: dict[str, str] = {}
    active: str | None = None
    for rec in records:
        f = rec.get("fields") or {}
        seq = rec.get("seq")
        if rec.get("event") == "audit_key":
            active = str(f.get("key_id"))
            keys[active] = str(f.get("public_key"))
            report.key_ids.append(active)
        elif rec.get("event") == "checkpoint":
            key_id = str(f.get("key_id"))
            if key_id != active or key_id not in keys:
                report.problems.append(f"第 {seq} 条检查点的签名密钥不是本段的公钥")
            elif not _verify_sig(keys[key_id], key_id, rec):
                report.problems.append(f"第 {seq} 条检查点签名无效")
            else:
                target = by_seq.get(f.get("upto_seq"))
                if target is None or target.get("hash") != f.get("upto_hash"):
                    report.problems.append(
                        f"第 {seq} 条检查点与第 {f.get('upto_seq')} 条记录对不上"
                    )
                else:
                    report.last_signed_seq = max(report.last_signed_seq, int(f["upto_seq"]))
    witnesses = [r for r in records if r.get("event") == "witness"]
    report.witnesses = len(witnesses)
    if runtime_records is not None:
        rt = {r.get("seq"): r for r in runtime_records}
        for w in witnesses:
            f = w.get("fields") or {}
            rt_rec = rt.get(f.get("seq"))
            if rt_rec is None:
                report.problems.append(
                    f"运行时审计缺少已被见证的第 {f.get('seq')} 条（被截断或删除）"
                )
            elif rt_rec.get("hash") != f.get("head"):
                report.problems.append(
                    f"运行时审计第 {f.get('seq')} 条与见证时的链头不符（见证之后被改写）"
                )
            else:
                report.runtime_verified_upto = max(report.runtime_verified_upto, int(f["seq"]))
    for w in witnesses:
        if isinstance(w.get("seq"), int) and w["seq"] > report.last_signed_seq:
            report.problems.append(f"第 {w['seq']} 条见证没有被签名检查点覆盖")
    for key_id in expected_key_ids:
        if key_id not in report.key_ids:
            report.problems.append(
                f"记下的公钥指纹 {key_id[:16]}… 不在审计里（审计可能被整段替换）"
            )
    signed = {
        str(r.get("hash")) for r in records if r.get("event") == "checkpoint" and r.get("hash")
    }
    for cp in expected_checkpoints:
        if cp not in signed:
            report.problems.append(f"记下的检查点 {cp[:16]}… 不在审计里（审计可能被截断或替换）")
    return report
