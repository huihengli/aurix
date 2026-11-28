"""Agent 侧哈希链审计（`docs/Agent详细设计.md` §13）。

- 每条记录：`seq`、银行时间 `ts`、`trace_id`、事件类型、数据、上一条的哈希 `prev`、本条哈希 `hash`；
  `hash = sha256(规范化 JSON(除 hash 外的全部字段))`，第一条的 `prev` 为 64 个 0。
- 一个 `trace_id` 贯穿一轮对话：用户原话 → ingress → 大模型调用 → 工具网关 → 计划与校验 →
  分级与日累计 → 确认 → 澜台 `request_id` / `operation_id` → 回复。用 `trace_scope` 设置当前 trace。
- 写入前统一脱敏：令牌、密钥、完整号码、验证码一律打码，`balance_after` 字段直接丢弃；
  引用编号（`sec_acct_01`）原样保留，审计里不还原明文。
- 存储为追加写的 JSONL 文件（`path=None` 时只在内存里）。`verify_records` 逐条复核，
  能定位被篡改、删除、插入或调换的那一条。
"""

from __future__ import annotations

import contextlib
import contextvars
import hashlib
import json
import secrets
import threading
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from typing import Any

from aurix_common.clock import Clock
from aurix_common.redact import redact, redact_field

GENESIS = "0" * 64
DROPPED_KEYS = frozenset({"balance_after"})

_trace: contextvars.ContextVar[str | None] = contextvars.ContextVar("aurix_trace_id", default=None)


def new_trace_id() -> str:
    return "trc_" + secrets.token_hex(8)


def current_trace_id() -> str | None:
    return _trace.get()


@contextlib.contextmanager
def trace_scope(trace_id: str | None = None) -> Iterator[str]:
    """在一轮对话（或一次计划执行）内设置当前 trace_id。"""
    tid = trace_id or new_trace_id()
    token = _trace.set(tid)
    try:
        yield tid
    finally:
        _trace.reset(token)


class AuditEvent(StrEnum):
    USER_MESSAGE = "user_message"
    INGRESS = "ingress"
    LLM_CALL = "llm_call"
    TOOL_CALL = "tool_call"
    REF_REPAIRED = "ref_repaired"
    PLAN_SUBMITTED = "plan_submitted"
    PLAN_VALIDATED = "plan_validated"
    PLAN_REJECTED = "plan_rejected"
    POLICY_DECISION = "policy_decision"
    CONFIRMATION = "confirmation"
    OPERATION = "operation"
    RESERVATION = "reservation"
    MEMORY = "memory"  # 长期记忆变更（用户确认后）
    TRIGGER = "trigger"  # 定时提醒 / AA 跟踪的创建与取消、到点与匹配
    SAVINGS = "savings"  # 自动存钱：创建、停用、逐期占用、顺延、攒满、到期释放
    NOTICE = "notice"  # 主动消息（提醒、异常、缺口）
    BREAKER = "breaker"
    RETRY_BAN = "retry_ban"
    AUTH = "auth"  # 授权状态：业务接口回了 AUTH_*、授权探活确认已失效或被撤销
    HANDOFF = "handoff"
    REPLY = "reply"


def sanitize(value: Any) -> Any:
    """脱敏 + 转成可 JSON 序列化的形式。"""
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, bool) or value is None or isinstance(value, int | float):
        return value
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, Mapping):
        return {
            str(k): redact_field(str(k), v) if isinstance(v, str) else sanitize(v)
            for k, v in value.items()
            if str(k) not in DROPPED_KEYS
        }
    if isinstance(value, list | tuple | set | frozenset):
        return [sanitize(v) for v in value]
    if isinstance(value, StrEnum):
        return value.value
    return redact(str(value))


def _canonical(record: Mapping[str, Any]) -> str:
    return json.dumps(record, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def record_hash(record: Mapping[str, Any]) -> str:
    body = {k: v for k, v in record.items() if k != "hash"}
    return hashlib.sha256(_canonical(body).encode()).hexdigest()


class AuditLog:
    def __init__(self, clock: Clock, path: str | Path | None = None) -> None:
        self._clock = clock
        self._path = Path(path) if path is not None else None
        self._lock = threading.Lock()
        self._records: list[dict[str, Any]] = []
        if self._path is not None and self._path.exists():
            self._records = list(read_records(self._path))
        self._head = self._records[-1]["hash"] if self._records else GENESIS

    @property
    def head(self) -> str:
        """最新一条的哈希。可以定期抄送到别处，防止整条链被重算。"""
        return self._head

    @property
    def size(self) -> int:
        """已写入的记录数，也就是最新一条的序号。"""
        return len(self._records)

    def records(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self._records]

    def append(
        self,
        event: AuditEvent | str,
        data: Mapping[str, Any] | None = None,
        *,
        trace_id: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            record: dict[str, Any] = {
                "seq": len(self._records) + 1,
                "ts": self._clock.now().isoformat(),
                "trace_id": trace_id or current_trace_id(),
                "event": str(event.value if isinstance(event, AuditEvent) else event),
                "data": sanitize(dict(data or {})),
                "prev": self._head,
            }
            record["hash"] = record_hash(record)
            if self._path is not None:
                with self._path.open("a", encoding="utf-8") as f:
                    f.write(_canonical(record) + "\n")
            self._records.append(record)
            self._head = record["hash"]
            return dict(record)

    def trace(self, trace_id: str) -> list[dict[str, Any]]:
        """按 trace_id 回放一轮完整的决策链路。"""
        return [dict(r) for r in self._records if r.get("trace_id") == trace_id]


def read_records(path: str | Path) -> Iterator[dict[str, Any]]:
    with Path(path).open(encoding="utf-8") as f:
        for line in f:
            if line.strip():
                yield json.loads(line)


class AuditProblem(StrEnum):
    TAMPERED = "TAMPERED"  # 记录内容与其哈希不符，或被改后重算了哈希
    MISSING = "MISSING"  # 序号不连续：中间有记录被删除
    REORDERED = "REORDERED"  # 序号倒退或重复：插入或调换
    HEAD_MISMATCH = "HEAD_MISMATCH"  # 末尾记录与外部抄存的 head 不符（被截断或整链重算）


@dataclass(frozen=True)
class AuditVerification:
    ok: bool
    checked: int
    bad_seq: int | None = None  # 定位到的那条记录的序号
    problem: AuditProblem | None = None
    message: str = ""


def verify_records(
    records: Iterable[Mapping[str, Any]], *, expected_head: str | None = None
) -> AuditVerification:
    prev_hash = GENESIS
    prev_seq = 0
    prev_rec: Mapping[str, Any] | None = None
    checked = 0
    items = list(records)
    for rec in items:
        checked += 1
        seq = rec.get("seq")
        if not isinstance(seq, int):
            return AuditVerification(False, checked, None, AuditProblem.TAMPERED, "记录缺少序号")
        if rec.get("hash") != record_hash(rec):
            return AuditVerification(
                False, checked, seq, AuditProblem.TAMPERED, "记录内容与哈希不符"
            )
        if seq <= prev_seq:
            return AuditVerification(False, checked, seq, AuditProblem.REORDERED, "序号重复或倒退")
        if seq != prev_seq + 1:
            if any(r.get("seq") == prev_seq + 1 for r in items[checked:]):
                return AuditVerification(
                    False, checked, seq, AuditProblem.REORDERED, f"第 {seq} 条出现在错误的位置"
                )
            return AuditVerification(
                False, checked, prev_seq + 1, AuditProblem.MISSING, f"缺少第 {prev_seq + 1} 条"
            )
        if rec.get("prev") != prev_hash:
            # 序号连续而链接断开：上一条被改过并重算了自己的哈希
            bad = prev_rec.get("seq") if prev_rec is not None else seq
            return AuditVerification(
                False,
                checked,
                bad if isinstance(bad, int) else seq,
                AuditProblem.TAMPERED,
                "记录被改写后重算了哈希，与下一条的链接对不上",
            )
        prev_hash, prev_seq, prev_rec = str(rec["hash"]), seq, rec
    if expected_head is not None and prev_hash != expected_head:
        return AuditVerification(
            False, checked, prev_seq or None, AuditProblem.HEAD_MISMATCH, "末尾与抄存的链头不符"
        )
    return AuditVerification(True, checked)


def verify_file(path: str | Path, *, expected_head: str | None = None) -> AuditVerification:
    return verify_records(read_records(path), expected_head=expected_head)
