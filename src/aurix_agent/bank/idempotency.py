"""幂等键与参数哈希。

澜台对同一幂等键要求请求内容一致（不含 `idempotency_key`、`agent_context`），
`step_up` 属于请求内容。
计划节点的键由 (plan_id, node_id, 工具, 规范化参数) 决定：同一节点的网络重试、进程重启后的重放
都得到同一个键；参数一变（包括加严 step_up）键就变，不会撞上 IDEMPOTENCY_CONFLICT。
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Mapping
from typing import Any

KEY_PREFIX = "aurix-"
_MAX_LEN = 100  # 澜台上限


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def args_hash(tool: str, content: Mapping[str, Any]) -> str:
    """业务参数哈希：content 为发给澜台的路径参数 + 请求体（不含幂等键与 agent_context）。"""
    return hashlib.sha256(canonical_json({"tool": tool, "content": content}).encode()).hexdigest()


def make_idempotency_key(
    tool: str,
    content: Mapping[str, Any],
    *,
    plan_id: str | None = None,
    node_id: str | None = None,
) -> str:
    """有计划上下文时生成稳定键；没有时生成一次性键（只保证本次调用内的重试安全）。"""
    if plan_id and node_id:
        digest = args_hash(tool, content)
        material = canonical_json({"plan": plan_id, "node": node_id, "args": digest})
        key = KEY_PREFIX + hashlib.sha256(material.encode()).hexdigest()[:48]
    else:
        key = KEY_PREFIX + uuid.uuid4().hex
    if len(key) > _MAX_LEN:  # 前缀和长度固定，不会发生
        raise ValueError("幂等键过长")
    return key
