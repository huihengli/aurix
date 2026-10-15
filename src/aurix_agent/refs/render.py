"""输出渲染（`docs/Agent详细设计.md` §1.7）：回复给用户前把引用编号还原成尾号形式。

- `sec_acct_02` → "尾号3457的账号"（`style="masked"` 时为 `6217 **** **** 3457`），
  从不回显完整号码；
- 引用后面照抄的"（尾号3457）"一并吃掉，避免重复；
- 回复里出现 Vault 里没有的号码、未知引用或验证码样式数字 → 打码，并记一条异常（审计用）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Literal

from aurix_agent.ingress.extract import NumberKind, find_numbers, find_otps
from aurix_agent.ingress.normalize import normalize_text
from aurix_agent.refs.vault import KIND_LABEL, Ref, RefVault

Style = Literal["tail", "masked"]

_REF_WITH_DECO = re.compile(
    r"\b(?:sec|ext)_(?:acct|phone|id)_\d{2,4}\b(?:\s*[（(]\s*尾号\s*\w{4}\s*[)）])?"
)
_REF_CORE = re.compile(r"(?:sec|ext)_(?:acct|phone|id)_\d{2,4}")


class RenderAnomaly(StrEnum):
    UNKNOWN_REF = "unknown_ref"  # 回复里的引用编号不在 Vault 里
    UNKNOWN_NUMBER = "unknown_number"  # 回复里出现了没登记过的号码
    RAW_NUMBER = "raw_number"  # 回复里直接写出了已登记号码的原文
    OTP_LIKE = "otp_like"


@dataclass
class RenderResult:
    text: str
    anomalies: list[RenderAnomaly] = field(default_factory=list)


def mask_value(kind: NumberKind, value: str) -> str:
    if kind is NumberKind.PHONE:
        return f"{value[:3]}****{value[-4:]}"
    if kind is NumberKind.ACCOUNT:
        return f"{value[:4]} **** **** {value[-4:]}"
    return f"**************{value[-4:]}"


def render_ref(ref: Ref, style: Style = "tail") -> str:
    if style == "masked":
        return mask_value(ref.kind, ref.secret())
    return f"尾号{ref.tail4}的{KIND_LABEL[ref.kind]}"


def render_text(text: str, vault: RefVault, *, style: Style = "tail") -> RenderResult:
    result = RenderResult(text="")

    def sub_ref(m: re.Match[str]) -> str:
        core = _REF_CORE.match(m.group(0))
        ref = vault.get(core.group(0)) if core else None
        if ref is None:
            result.anomalies.append(RenderAnomaly.UNKNOWN_REF)
            return "〔无效引用〕"
        return render_ref(ref, style)

    text = _REF_WITH_DECO.sub(sub_ref, normalize_text(text))

    for span in reversed(find_numbers(text)):
        known = vault.find_value(span.kind, span.value)
        result.anomalies.append(RenderAnomaly.RAW_NUMBER if known else RenderAnomaly.UNKNOWN_NUMBER)
        text = text[: span.start] + mask_value(span.kind, span.value) + text[span.end :]
    for otp in reversed(find_otps(text)):
        result.anomalies.append(RenderAnomaly.OTP_LIKE)
        text = text[: otp.start] + "******" + text[otp.end :]
    result.text = text
    return result
