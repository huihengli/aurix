"""会话级登记表：ID 登记表与待处理操作表。

- ID 登记表：澜台返回里出现过的各类 ID。计划校验（S3）据此拒绝大模型自己拼出来的 ID。
  只登记**响应**里的 ID，不登记请求参数里的；只看 `id`、`*_id`、`replaced_by` 这类 ID 字段，
  备注、对方名称等自由文本里像 ID 的字符串不登记（防间接注入）。
- 待处理操作表：Aurix 自己 prepare 出来的操作。确认执行器预检 P1 只认这里的操作，
  get_operation 查到的、不是 Aurix 发起的操作不会被加进来。
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any

from aurix_agent.bank.models import OperationStatus, OperationView, RequiredAction


class IdKind(StrEnum):
    ACCOUNT = "account"
    PAYEE = "payee"
    CARD = "card"
    OPERATION = "operation"
    DEPOSIT_PRODUCT = "deposit_product"
    DEPOSIT_HOLDING = "deposit_holding"
    WEALTH_PRODUCT = "wealth_product"
    WEALTH_HOLDING = "wealth_holding"
    MANDATE = "mandate"
    MERCHANT = "merchant"
    TRANSACTION = "transaction"
    USER = "user"
    GRANT = "grant"


# 澜台 ID 前缀（种子数据与 new_id 调用）
ID_PREFIXES: dict[str, IdKind] = {
    "acc": IdKind.ACCOUNT,
    "pye": IdKind.PAYEE,
    "crd": IdKind.CARD,
    "op": IdKind.OPERATION,
    "prd": IdKind.DEPOSIT_PRODUCT,
    "hld": IdKind.DEPOSIT_HOLDING,
    "wp": IdKind.WEALTH_PRODUCT,
    "whd": IdKind.WEALTH_HOLDING,
    "apy": IdKind.MANDATE,
    "mch": IdKind.MERCHANT,
    "txn": IdKind.TRANSACTION,
    "usr": IdKind.USER,
    "grt": IdKind.GRANT,
}

_ID_SHAPE = re.compile(r"^([a-z]+)_[A-Za-z0-9]{1,40}$")
_EXTRA_ID_KEYS = frozenset({"replaced_by"})


def id_kind(value: str) -> IdKind | None:
    m = _ID_SHAPE.match(value)
    return ID_PREFIXES.get(m.group(1)) if m else None


def _is_id_key(key: str) -> bool:
    return key == "id" or key.endswith("_id") or key in _EXTRA_ID_KEYS


@dataclass(frozen=True)
class IdRecord:
    id: str
    kind: IdKind
    tool: str  # 首次出现在哪个工具的返回里
    request_id: str | None


class IdRegistry:
    def __init__(self) -> None:
        self._records: dict[str, IdRecord] = {}

    def register_response(self, tool: str, data: Any, request_id: str | None = None) -> None:
        for value in _walk_ids(data):
            kind = id_kind(value)
            if kind is not None and value not in self._records:
                self._records[value] = IdRecord(value, kind, tool, request_id)

    def __contains__(self, value: object) -> bool:
        return isinstance(value, str) and value in self._records

    def get(self, value: str) -> IdRecord | None:
        return self._records.get(value)

    def seen(self, value: str, kind: IdKind | None = None) -> bool:
        rec = self._records.get(value)
        return rec is not None and (kind is None or rec.kind is kind)

    def ids(self, kind: IdKind) -> list[str]:
        return [r.id for r in self._records.values() if r.kind is kind]

    def __len__(self) -> int:
        return len(self._records)

    # ---- 持久化（会话快照，由 `graph/persist.py` 加密后落盘） ----
    def to_payload(self) -> list[list[str | None]]:
        return [[r.id, r.kind.value, r.tool, r.request_id] for r in self._records.values()]

    def load_payload(self, payload: list[list[str | None]]) -> None:
        """就地恢复：BankClient 与会话共用同一个登记表对象。"""
        self._records.clear()
        for rid, kind, tool, request_id in payload:
            if rid is None or kind is None or tool is None:
                continue
            self._records[rid] = IdRecord(rid, IdKind(kind), tool, request_id)


def _walk_ids(data: Any) -> Iterator[str]:
    if isinstance(data, dict):
        for k, v in data.items():
            if isinstance(v, str) and isinstance(k, str) and _is_id_key(k):
                yield v
            elif isinstance(v, dict | list):
                yield from _walk_ids(v)
    elif isinstance(data, list):
        for item in data:
            yield from _walk_ids(item)


@dataclass
class PendingOperation:
    operation_id: str
    tool: str
    op_type: str
    status: OperationStatus
    required_action: RequiredAction
    expires_at: datetime
    created_at: datetime
    idempotency_key: str
    args_hash: str  # 规范化后的业务参数哈希（含 step_up），确认执行器 P7 与审计用
    step_up: str | None = None
    plan_id: str | None = None
    node_id: str | None = None
    request_id: str | None = None
    reason_codes: tuple[str, ...] = field(default=())
    amount: Decimal | None = None  # 请求里的金额（转账、支付等），日累计与 Aurix 可用余额用

    @property
    def is_terminal(self) -> bool:
        return self.status.is_terminal

    def is_expired(self, now: datetime) -> bool:
        """按银行时间判断是否已过有效期（状态以澜台为准，这里只用于提前判断）。"""
        return now >= self.expires_at


class PendingOperations:
    def __init__(self) -> None:
        self._ops: dict[str, PendingOperation] = {}
        # 状态变化的监听器：按用户共享的在途扣款表（`policy/inflight.py`）靠它跨会话汇总
        self._listeners: list[Callable[[PendingOperation], None]] = []

    def subscribe(self, listener: Callable[[PendingOperation], None]) -> None:
        """登记监听器，并把已有的操作补发一遍（会话恢复后先登记、后订阅也不会漏）。"""
        self._listeners.append(listener)
        for op in self._ops.values():
            listener(op)

    def _notify(self, op: PendingOperation) -> None:
        for listener in self._listeners:
            listener(op)

    def record_prepared(
        self,
        tool: str,
        view: OperationView,
        *,
        idempotency_key: str,
        args_hash: str,
        step_up: str | None,
        plan_id: str | None = None,
        node_id: str | None = None,
        request_id: str | None = None,
        amount: Decimal | None = None,
    ) -> PendingOperation:
        """prepare 成功（含 BLOCKED）后登记。幂等重放返回同一操作时覆盖为最新状态。"""
        entry = PendingOperation(
            operation_id=view.operation_id,
            tool=tool,
            op_type=view.type,
            status=view.status,
            required_action=view.risk.required_action,
            expires_at=view.expires_at,
            created_at=view.created_at,
            idempotency_key=idempotency_key,
            args_hash=args_hash,
            step_up=step_up,
            plan_id=plan_id,
            node_id=node_id,
            request_id=request_id,
            reason_codes=tuple(r.code for r in view.risk.reasons),
            amount=amount,
        )
        self._ops[view.operation_id] = entry
        self._notify(entry)
        return entry

    def update(self, view: OperationView) -> PendingOperation | None:
        """用 get_operation / cancel_operation 的结果刷新状态；不是 Aurix 发起的操作不登记。"""
        entry = self._ops.get(view.operation_id)
        if entry is not None:
            entry.status = view.status
            entry.required_action = view.risk.required_action
            entry.expires_at = view.expires_at
            entry.reason_codes = tuple(r.code for r in view.risk.reasons)
            self._notify(entry)
        return entry

    def set_status(self, operation_id: str, status: OperationStatus) -> PendingOperation | None:
        """按确认结果写回状态（确认执行器报来的终态）；未登记的操作忽略。"""
        entry = self._ops.get(operation_id)
        if entry is not None:
            entry.status = status
            self._notify(entry)
        return entry

    def get(self, operation_id: str) -> PendingOperation | None:
        return self._ops.get(operation_id)

    def __contains__(self, operation_id: object) -> bool:
        return isinstance(operation_id, str) and operation_id in self._ops

    def active(self) -> list[PendingOperation]:
        return [op for op in self._ops.values() if not op.is_terminal]

    def all(self) -> list[PendingOperation]:
        return list(self._ops.values())

    # ---- 持久化：确认执行器 P1 只认这里登记过的操作，重启后要能继续确认 ----
    def to_payload(self) -> list[dict[str, Any]]:
        return [
            {
                "operation_id": op.operation_id,
                "tool": op.tool,
                "op_type": op.op_type,
                "status": op.status.value,
                "required_action": op.required_action.value,
                "expires_at": op.expires_at.isoformat(),
                "created_at": op.created_at.isoformat(),
                "idempotency_key": op.idempotency_key,
                "args_hash": op.args_hash,
                "step_up": op.step_up,
                "plan_id": op.plan_id,
                "node_id": op.node_id,
                "request_id": op.request_id,
                "reason_codes": list(op.reason_codes),
                "amount": None if op.amount is None else str(op.amount),
            }
            for op in self._ops.values()
        ]

    def load_payload(self, payload: list[dict[str, Any]]) -> None:
        """就地恢复：BankClient 与会话共用同一个待处理操作表对象。"""
        self._ops.clear()
        for d in payload:
            amount = d.get("amount")
            self._ops[d["operation_id"]] = PendingOperation(
                operation_id=d["operation_id"],
                tool=d["tool"],
                op_type=d["op_type"],
                status=OperationStatus(d["status"]),
                required_action=RequiredAction(d["required_action"]),
                expires_at=datetime.fromisoformat(d["expires_at"]),
                created_at=datetime.fromisoformat(d["created_at"]),
                idempotency_key=d["idempotency_key"],
                args_hash=d["args_hash"],
                step_up=d.get("step_up"),
                plan_id=d.get("plan_id"),
                node_id=d.get("node_id"),
                request_id=d.get("request_id"),
                reason_codes=tuple(d.get("reason_codes") or ()),
                amount=None if amount is None else Decimal(amount),
            )
        for op in self._ops.values():
            self._notify(op)
