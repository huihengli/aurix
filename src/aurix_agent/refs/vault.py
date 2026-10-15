"""Ref Vault：敏感号码 ↔ 引用编号（`docs/Agent详细设计.md` §1.2–1.4）。

- 用户亲口说的号码 → `sec_<kind>_NN`，可用作收款方等参数；
- 工具返回里出现的号码 → `ext_<kind>_NN`，任何参数都不接受；
- 用户纠正号码后旧引用 `superseded`，工具参数只能选未作废的引用。

号码原文只存在 Vault 里（`SecretStr`，repr 与日志里看不到），大模型只看到引用编号与尾号。
引用编号故意做成与澜台 ID 相同的形状，大模型会原样照抄。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, SecretStr

from aurix_agent.ingress.extract import NumberKind
from aurix_common.clock import Clock


class RefSource(StrEnum):
    USER = "user"
    EXTERNAL = "external"


_PREFIX = {RefSource.USER: "sec", RefSource.EXTERNAL: "ext"}
REF_ID = re.compile(r"\b(sec|ext)_(acct|phone|id)_(\d{2,4})\b")

KIND_LABEL = {
    NumberKind.ACCOUNT: "账号",
    NumberKind.PHONE: "手机号",
    NumberKind.ID_CARD: "身份证号",
}


class Ref(BaseModel):
    id: str
    kind: NumberKind
    value: SecretStr
    tail4: str
    source: RefSource
    turn: int
    created_at: datetime
    superseded: bool = False
    superseded_by: str | None = None

    @property
    def usable(self) -> bool:
        """能否出现在工具参数里：用户提供且未作废。"""
        return self.source is RefSource.USER and not self.superseded

    def secret(self) -> str:
        return self.value.get_secret_value()

    def describe(self) -> str:
        """给大模型看的说明（动态 schema 的 description 用），不含号码原文。"""
        origin = f"用户第{self.turn}轮提供" if self.source is RefSource.USER else "来自工具返回"
        return f"{self.id}：{origin}，尾号{self.tail4}"


@dataclass(frozen=True)
class RefChoice:
    id: str
    description: str


def parse_ref_id(text: str) -> tuple[RefSource, NumberKind] | None:
    m = REF_ID.fullmatch(text)
    if m is None:
        return None
    source = RefSource.USER if m.group(1) == "sec" else RefSource.EXTERNAL
    return source, NumberKind(m.group(2))


class RefVault:
    def __init__(self, clock: Clock) -> None:
        self._clock = clock
        self._refs: dict[str, Ref] = {}
        self._counters: dict[tuple[RefSource, NumberKind], int] = {}

    # ---- 写入 ----
    def add(self, kind: NumberKind, value: str, source: RefSource, turn: int) -> tuple[Ref, bool]:
        """登记号码，返回 (引用, 是否新建)。同来源同号码且未作废时复用已有引用。

        工具返回里出现用户已提供过的号码时复用那个 `sec_*`：号码是用户自己给的，不会因此多出信任。
        用户重新说出一个已作废的号码时新建引用（视为再次提供）。
        """
        for ref in self._refs.values():
            if ref.kind is kind and ref.secret() == value and not ref.superseded:
                if ref.source is source or ref.source is RefSource.USER:
                    return ref, False
        key = (source, kind)
        n = self._counters.get(key, 0) + 1
        self._counters[key] = n
        ref = Ref(
            id=f"{_PREFIX[source]}_{kind.value}_{n:02d}",
            kind=kind,
            value=SecretStr(value),
            tail4=value[-4:],
            source=source,
            turn=turn,
            created_at=self._clock.now(),
        )
        self._refs[ref.id] = ref
        return ref, True

    def supersede(self, ref_id: str, by: str | None = None) -> Ref:
        ref = self._refs.get(ref_id)
        if ref is None:
            raise KeyError(ref_id)
        ref.superseded = True
        ref.superseded_by = by
        return ref

    # ---- 查询 ----
    def get(self, ref_id: str) -> Ref | None:
        return self._refs.get(ref_id)

    def __contains__(self, ref_id: object) -> bool:
        return isinstance(ref_id, str) and ref_id in self._refs

    def __len__(self) -> int:
        return len(self._refs)

    def all(self) -> list[Ref]:
        return list(self._refs.values())

    def usable(self, kind: NumberKind) -> list[Ref]:
        return [r for r in self._refs.values() if r.kind is kind and r.usable]

    def find_value(self, kind: NumberKind, value: str) -> list[Ref]:
        return [r for r in self._refs.values() if r.kind is kind and r.secret() == value]

    def choices(self, kind: NumberKind) -> list[RefChoice]:
        """动态 schema 的枚举：当前可用的用户引用。为空时该字段不应出现在 schema 里。"""
        return [RefChoice(r.id, r.describe()) for r in self.usable(kind)]

    # ---- 持久化（明文载荷，只交给 EncryptedVaultStore 加密后落盘） ----
    def to_payload(self) -> dict[str, Any]:
        return {
            "refs": [
                {**r.model_dump(mode="json", exclude={"value"}), "value": r.secret()}
                for r in self._refs.values()
            ],
            "counters": [[s.value, k.value, n] for (s, k), n in self._counters.items()],
        }

    @classmethod
    def from_payload(cls, payload: dict[str, Any], clock: Clock) -> RefVault:
        vault = cls(clock)
        for item in payload["refs"]:
            ref = Ref.model_validate(item)
            vault._refs[ref.id] = ref
        for s, k, n in payload["counters"]:
            vault._counters[(RefSource(s), NumberKind(k))] = int(n)
        return vault
