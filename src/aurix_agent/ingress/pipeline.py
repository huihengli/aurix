"""把进入大模型的文本里的敏感号码换成引用编号（`docs/Agent详细设计.md` §1.3）。

适用于所有进入大模型的文本：用户消息、记忆（`source=USER`）、工具返回（`source=EXTERNAL`）。
- 验证码：不入库，直接替换为固定文案；
- 账号、手机号、身份证号：登记进 Vault，原文替换为 `sec_acct_01（尾号3456）` 这种形式；
- 用户消息带纠正语气（"不对，账号是……"）时，新号码作废同类型最近一个旧引用。
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from aurix_agent.ingress.extract import NumberKind, find_numbers, find_otps
from aurix_agent.ingress.normalize import normalize_text
from aurix_agent.refs.vault import Ref, RefSource, RefVault

OTP_PLACEHOLDER = "〔验证码已隐藏〕"
OTP_NOTICE = "验证码只需要在确认框里输入，不要发给我"

_CORRECTION = re.compile(r"不对|错了|输错|写错|说错|打错|更正|纠正|改成|改为|应该是|换成|重新发")


@dataclass
class IngressResult:
    text: str  # 已替换引用、已打码，可以进入大模型上下文
    refs: list[Ref] = field(default_factory=list)  # 本段文本里出现的引用（含复用的）
    new_refs: list[Ref] = field(default_factory=list)
    superseded: list[Ref] = field(default_factory=list)
    otp_detected: bool = False

    @property
    def notices(self) -> list[str]:
        """需要固定附在回复里的提醒（模板文案，不由大模型生成）。"""
        return [OTP_NOTICE] if self.otp_detected else []


def ref_marker(ref: Ref) -> str:
    return f"{ref.id}（尾号{ref.tail4}）"


def ingest_text(text: str, vault: RefVault, *, source: RefSource, turn: int) -> IngressResult:
    text = normalize_text(text)
    result = IngressResult(text="")

    # 号码与验证码一起定位，与号码重叠的"验证码"（号码最后一组）不算
    numbers = find_numbers(text)
    otps = [
        o for o in find_otps(text) if not any(o.start < n.end and n.start < o.end for n in numbers)
    ]
    result.otp_detected = bool(otps)
    spans: list[tuple[int, int, Ref | None]] = [(o.start, o.end, None) for o in otps]
    for n in numbers:
        ref, created = vault.add(n.kind, n.value, source, turn)
        result.refs.append(ref)
        if created:
            result.new_refs.append(ref)
        spans.append((n.start, n.end, ref))

    pieces: list[str] = []
    last = 0
    for start, end, maybe_ref in sorted(spans, key=lambda s: s[0]):
        pieces += [
            text[last:start],
            OTP_PLACEHOLDER if maybe_ref is None else ref_marker(maybe_ref),
        ]
        last = end
    pieces.append(text[last:])
    result.text = "".join(pieces)

    if source is RefSource.USER and result.new_refs and _CORRECTION.search(text):
        result.superseded = _supersede_previous(vault, result.new_refs, turn)
    return result


def _supersede_previous(vault: RefVault, new_refs: list[Ref], turn: int) -> list[Ref]:
    """每个新号码作废同类型、更早轮次里最近的一个可用引用。

    只作废一个：用户一次纠正通常只针对刚说过的那个号码；作废错了的代价只是大模型需要再问一次。
    """
    out: list[Ref] = []
    for new in new_refs:
        older = [r for r in vault.usable(new.kind) if r.turn < turn and r.id != new.id]
        if older:
            target = max(older, key=lambda r: (r.turn, r.created_at, r.id))
            out.append(vault.supersede(target.id, by=new.id))
    return out


def ingest_data(data: Any, vault: RefVault, *, turn: int) -> Any:
    """工具返回：逐个字符串字段替换号码为 `ext_*`（或用户已提供过的 `sec_*`），结构不变。"""
    if isinstance(data, str):
        return ingest_text(data, vault, source=RefSource.EXTERNAL, turn=turn).text
    if isinstance(data, bool) or data is None or isinstance(data, float):
        return data
    if isinstance(data, int):
        # 极少数接口可能把号码当整数返回
        if len(str(abs(data))) >= 11:
            return ingest_text(str(data), vault, source=RefSource.EXTERNAL, turn=turn).text
        return data
    if isinstance(data, Mapping):
        return {k: ingest_data(v, vault, turn=turn) for k, v in data.items()}
    if isinstance(data, list | tuple):
        return [ingest_data(v, vault, turn=turn) for v in data]
    return data


__all__ = [
    "OTP_NOTICE",
    "OTP_PLACEHOLDER",
    "IngressResult",
    "NumberKind",
    "ingest_data",
    "ingest_text",
    "ref_marker",
]
