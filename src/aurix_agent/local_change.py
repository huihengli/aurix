"""Aurix 本地数据的变更凭证（长期记忆、定时提醒、AA 跟踪）。

与预留账本的 `LedgerApproval` 同一个思路：本地存储的写入口只接受计划执行器在用户确认、
执行器核销放行凭证之后构造的 `LocalApproval`，且 `payload_hash` 必须与本次变更逐字段一致。
存储本身不认任何"跳过确认"的调用方式；大模型没有直接写这些存储的工具。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any


class LocalChangeError(Exception):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


def change_hash(kind: str, payload: dict[str, Any]) -> str:
    """本地变更的规范化哈希：与确认框里绑定的内容是同一份数据。"""
    text = json.dumps({"kind": kind, **payload}, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(text.encode()).hexdigest()


def confirm_payload(kind: str, payload: dict[str, Any]) -> dict[str, Any]:
    """请求确认与核销凭证时绑定的内容（与 `change_hash` 同一份数据）。"""
    return {"kind": kind, **payload}


@dataclass(frozen=True)
class LocalApproval:
    kind: str  # 工具名：remember_relation / schedule_create / ...
    plan_id: str
    node_id: str
    payload_hash: str

    def check(self, kind: str, payload: dict[str, Any]) -> None:
        if not isinstance(self, LocalApproval) or self.kind != kind:
            raise LocalChangeError("APPROVAL_REQUIRED", "本地数据变更必须经过用户在确认框中的同意")
        if self.payload_hash != change_hash(kind, payload):
            raise LocalChangeError("APPROVAL_MISMATCH", "确认内容与本次变更不一致")
