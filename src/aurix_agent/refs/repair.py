"""有限修复（`docs/Agent详细设计.md` §1.5 第二层）：模型不支持严格 schema 时的兜底。

只做两种确定无歧义的映射，其余一律拒绝：
- 占位符里能取出尾号（≥4 位），且**恰好一个**可用的用户引用与之吻合（含可见的开头数字）；
- 完整号码与某个可用的用户引用完全相等。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from aurix_agent.ingress.extract import NumberKind, classify
from aurix_agent.ingress.normalize import normalize_text
from aurix_agent.refs.vault import Ref, RefVault

# 大模型"脱敏习惯"写出的占位符
PLACEHOLDER = re.compile(
    r"\*{2,}|[xX]{3,}|•{2,}|…|\.{3,}|[\[【<{〔（(].*?[\]】>}〕）)]|某|账号|号码|卡号|手机|尾号|收款"
)
_HEAD = re.compile(r"^\+?(?:86)?[ -]?(\d+)")
_DIGIT_GROUP = re.compile(r"\d+(?:[Xx](?![A-Za-z]))?")
_FULL = re.compile(r"\+?\d[\d -]*[Xx]?")
_MIN_TAIL = 4


def looks_like_placeholder(text: str) -> bool:
    return PLACEHOLDER.search(text) is not None


@dataclass(frozen=True)
class TailMatch:
    candidates: list[Ref]
    tail: str


def match_placeholder(text: str, kind: NumberKind, vault: RefVault) -> TailMatch | None:
    """从占位符取出可见的开头与结尾数字，找吻合的可用用户引用；尾号不足 4 位返回 None。"""
    s = normalize_text(text).strip()
    groups = list(_DIGIT_GROUP.finditer(s))
    if not groups:
        return None
    tail_m = groups[-1]  # 最后一段可见数字当尾号（"[尾号3456的账号]" 也能取到）
    tail = tail_m.group(0).upper()
    if len(tail) < _MIN_TAIL:
        return None
    head_m = _HEAD.match(s)
    head = head_m.group(1) if head_m and head_m.end() < tail_m.start() else ""
    cands = [
        r for r in vault.usable(kind) if r.secret().endswith(tail) and r.secret().startswith(head)
    ]
    return TailMatch(cands, tail)


def as_full_number(text: str, kind: NumberKind) -> str | None:
    """文本整体是一个该类型的完整号码时返回规范值。"""
    s = normalize_text(text).strip()
    if _FULL.fullmatch(s) is None:
        return None
    got = classify(s)
    if got is None or got[0] is not kind:
        return None
    return got[1]
