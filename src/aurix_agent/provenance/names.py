"""户名来源校验（`docs/Agent详细设计.md` §1.6）。

澜台对行内户名严格核验，"张三"写成"张山"会被拒。户名必须**逐字**出现在：
- 用户本会话的消息里（已替换引用后的文本）；
- 长期记忆的显示名里；
- `list_payees` 返回的 `name` 字段里。

`resolve_payee_by_phone` 返回的是脱敏户名（"张*"），不能作为来源；工具返回的备注、对方名称也不能。
不猜、不纠正、不补全：校验不过就让大模型去问用户完整户名。
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from aurix_agent.ingress.normalize import to_halfwidth

MAX_NAME_LEN = 64
# 脱敏符号、数字、引用编号、括号占位符都不可能出现在真实户名里
_BAD_CHARS = re.compile(r"\*|\d|sec_|ext_|[\[\]【】<>{}〔〕]")


class NameOrigin(StrEnum):
    USER = "user"
    MEMORY = "memory"
    PAYEE_LIST = "payee_list"


class NameErrorCode(StrEnum):
    NAME_EMPTY = "NAME_EMPTY"
    NAME_MALFORMED = "NAME_MALFORMED"  # 含脱敏符号、数字、引用编号
    NAME_UNSOURCED = "NAME_UNSOURCED"


class NameProvenanceError(Exception):
    def __init__(self, code: NameErrorCode, message: str) -> None:
        self.code = code
        super().__init__(message)


@dataclass
class NameSources:
    _user_texts: list[str] = field(default_factory=list)
    _trusted: dict[str, NameOrigin] = field(default_factory=dict)

    def add_user_text(self, text: str) -> None:
        self._user_texts.append(to_halfwidth(text))

    def add_memory_name(self, name: str) -> None:
        self._trusted.setdefault(name.strip(), NameOrigin.MEMORY)

    def add_payee_list(self, data: Any) -> None:
        """登记 `list_payees` 返回里的户名（只取 `name` 字段，不取备注名 alias）。"""
        for name in _walk_names(data):
            self._trusted.setdefault(name, NameOrigin.PAYEE_LIST)

    def user_texts(self) -> tuple[str, ...]:
        """用户本会话说过的话（已替换引用、半角化）：生日、日子这类只能来自用户原话的值要用。"""
        return tuple(self._user_texts)

    def quoted_by_user(self, text: str) -> bool:
        """text 是否逐字出现在用户本会话的某条消息里（预留用途等只能来自用户原话的文本）。"""
        t = to_halfwidth(text).strip()
        return bool(t) and any(t in u for u in self._user_texts)

    # ---- 持久化 ----
    def to_payload(self) -> dict[str, Any]:
        return {
            "user_texts": list(self._user_texts),
            "trusted": {k: v.value for k, v in self._trusted.items()},
        }

    def load_payload(self, payload: dict[str, Any]) -> None:
        self._user_texts = list(payload.get("user_texts") or [])
        self._trusted = {k: NameOrigin(v) for k, v in (payload.get("trusted") or {}).items()}

    def check(self, name: object) -> NameOrigin:
        if not isinstance(name, str) or not name.strip():
            raise NameProvenanceError(NameErrorCode.NAME_EMPTY, "户名不能为空")
        n = to_halfwidth(name).strip()
        if len(n) > MAX_NAME_LEN or len(n) < 2 or _BAD_CHARS.search(n):
            raise NameProvenanceError(
                NameErrorCode.NAME_MALFORMED, "户名格式不对，请向用户确认收款人完整户名"
            )
        origin = self._trusted.get(n)
        if origin is not None:
            return origin
        if any(n in t for t in self._user_texts):
            return NameOrigin.USER
        raise NameProvenanceError(
            NameErrorCode.NAME_UNSOURCED,
            "户名必须逐字来自用户原话、记忆或收款人列表，不要自行补全或纠正；请向用户确认完整户名",
        )


def _walk_names(data: Any) -> Iterable[str]:
    if isinstance(data, Mapping):
        for k, v in data.items():
            if k == "name" and isinstance(v, str) and v.strip() and "*" not in v:
                yield v.strip()
            elif isinstance(v, Mapping | list):
                yield from _walk_names(v)
    elif isinstance(data, list):
        for item in data:
            yield from _walk_names(item)
