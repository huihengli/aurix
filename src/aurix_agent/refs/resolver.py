"""引用解析：工具参数里的引用编号 → 澜台接口需要的号码原文（`docs/Agent详细设计.md` §1.5）。

| 大模型写了什么 | 处理 |
|---|---|
| 可用的 `sec_*` 引用（类型相符） | 通过 |
| `sec_*` 后面跟着照抄的"（尾号3456）" | 去掉装饰后按引用处理，记 `ref_repaired` |
| 占位符且能取出尾号，恰好一个同尾号的用户引用 | 映射，记 `ref_repaired`；否则拒绝 |
| 完整号码，与某个可用的用户引用完全相等 | 映射，记 `ref_repaired`；否则拒绝 |
| `ext_*`、已作废、类型不符、未知引用、其它 | 拒绝 |

拒绝时给大模型的错误信息只含参数名和可选的引用编号，不含任何号码。
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from aurix_agent.ingress.extract import NumberKind
from aurix_agent.refs.repair import as_full_number, looks_like_placeholder, match_placeholder
from aurix_agent.refs.vault import REF_ID, Ref, RefSource, RefVault, parse_ref_id


class RefErrorCode(StrEnum):
    REF_UNKNOWN = "REF_UNKNOWN"  # 形如引用但 Vault 里没有
    REF_EXTERNAL = "REF_EXTERNAL"  # ext_*：工具返回里的号码，不能用作参数
    REF_SUPERSEDED = "REF_SUPERSEDED"  # 用户已纠正，旧引用作废
    REF_KIND_MISMATCH = "REF_KIND_MISMATCH"  # 手机号引用填进了账号字段等
    REF_AMBIGUOUS = "REF_AMBIGUOUS"  # 占位符的尾号对应多个引用
    REF_PLACEHOLDER = "REF_PLACEHOLDER"  # 占位符，取不出尾号或没有吻合的引用
    REF_FABRICATED = "REF_FABRICATED"  # 完整号码，但不是用户提供的
    REF_INVALID = "REF_INVALID"  # 其它
    REF_CONFLICT = "REF_CONFLICT"  # 同一号码字段同时给了引用字段和原始字段


class RepairKind(StrEnum):
    DECORATED = "decorated_ref"
    PLACEHOLDER_TAIL = "placeholder_tail"
    FULL_NUMBER = "full_number"


@dataclass(frozen=True)
class RefRepair:
    """审计事件 `ref_repaired` 的内容。不含号码原文。"""

    field: str
    ref_id: str
    kind: RepairKind


@dataclass(frozen=True)
class RefIssue:
    field: str
    code: RefErrorCode
    message: str


class RefResolutionError(Exception):
    def __init__(self, issues: list[RefIssue]) -> None:
        self.issues = issues
        super().__init__("; ".join(f"{i.field}: {i.code}" for i in issues))


@dataclass(frozen=True)
class RefField:
    """计划/工具参数里的引用字段 → 澜台请求字段。"""

    ref_field: str
    bank_field: str
    kind: NumberKind


# 澜台接口里需要号码原文的字段。大模型只能填左边的 *_ref 字段；
# 也容忍它直接写右边的原始字段名，但值同样要过解析（只能是引用或可修复的写法）
REF_FIELDS: Mapping[str, tuple[RefField, ...]] = {
    "prepare_transfer": (
        RefField("payee_account_ref", "payee_account_no", NumberKind.ACCOUNT),
        RefField("payee_phone_ref", "payee_phone", NumberKind.PHONE),
    ),
    "precheck_transfer_risk": (
        RefField("payee_account_ref", "payee_account_no", NumberKind.ACCOUNT),
        RefField("payee_phone_ref", "payee_phone", NumberKind.PHONE),
    ),
    "add_payee": (RefField("account_no_ref", "account_no", NumberKind.ACCOUNT),),
    "resolve_payee_by_phone": (RefField("phone_ref", "phone", NumberKind.PHONE),),
}

_DECORATED = re.compile(
    r"^((?:sec|ext)_(?:acct|phone|id)_\d{2,4})\s*[（(]\s*尾号\s*(\w{4})\s*[)）]$"
)


@dataclass(frozen=True)
class Resolved:
    ref: Ref
    repair: RepairKind | None = None


def _hint(vault: RefVault, kind: NumberKind) -> str:
    ids = [r.id for r in vault.usable(kind)]
    return f"可选引用：{', '.join(ids)}" if ids else "当前没有可用的引用，请向用户询问"


def resolve_ref(
    raw: object, kind: NumberKind, vault: RefVault, *, field: str = "value"
) -> Resolved:
    def fail(code: RefErrorCode, msg: str) -> RefResolutionError:
        return RefResolutionError([RefIssue(field, code, f"{msg}；{_hint(vault, kind)}")])

    if not isinstance(raw, str) or not raw.strip():
        raise fail(RefErrorCode.REF_INVALID, "号码参数必须是引用编号")
    text = raw.strip()

    repair: RepairKind | None = None
    deco = _DECORATED.match(text)
    if deco:
        text, repair = deco.group(1), RepairKind.DECORATED

    parsed = parse_ref_id(text)
    if parsed is not None:
        source, ref_kind = parsed
        ref = vault.get(text)
        if ref is None:
            raise fail(RefErrorCode.REF_UNKNOWN, "引用编号不存在")
        if deco and deco.group(2).upper() != ref.tail4.upper():
            raise fail(RefErrorCode.REF_INVALID, "引用编号与尾号不一致")
        if source is RefSource.EXTERNAL:
            raise fail(RefErrorCode.REF_EXTERNAL, "工具返回里的号码不能用作参数，请让用户亲自提供")
        if ref_kind is not kind:
            raise fail(RefErrorCode.REF_KIND_MISMATCH, "引用类型与参数不符")
        if ref.superseded:
            raise fail(RefErrorCode.REF_SUPERSEDED, "该号码已被用户更正，不能再用")
        return Resolved(ref, repair)
    if REF_ID.search(text):
        raise fail(RefErrorCode.REF_INVALID, "参数只能是单个引用编号")

    full = as_full_number(text, kind)
    if full is not None:
        matches = vault.find_value(kind, full)
        usable = [r for r in matches if r.usable]
        if usable:
            return Resolved(usable[0], RepairKind.FULL_NUMBER)
        if any(r.source is RefSource.USER for r in matches):
            raise fail(RefErrorCode.REF_SUPERSEDED, "该号码已被用户更正，不能再用")
        if matches:
            raise fail(RefErrorCode.REF_EXTERNAL, "工具返回里的号码不能用作参数，请让用户亲自提供")
        raise fail(RefErrorCode.REF_FABRICATED, "这个号码不是用户提供的")

    if looks_like_placeholder(text):
        tail = match_placeholder(text, kind, vault)
        if tail is not None and len(tail.candidates) == 1:
            return Resolved(tail.candidates[0], RepairKind.PLACEHOLDER_TAIL)
        if tail is not None and len(tail.candidates) > 1:
            raise fail(RefErrorCode.REF_AMBIGUOUS, "尾号对应多个号码，请向用户确认")
        raise fail(RefErrorCode.REF_PLACEHOLDER, "不要写占位符，号码参数只能选引用编号")
    if any(c.isdigit() for c in text):
        # 不完整的数字串（如只写了尾号）不做修复：没有占位符标记时无法判断它的含义
        raise fail(RefErrorCode.REF_FABRICATED, "号码不完整或不是用户提供的")
    raise fail(RefErrorCode.REF_INVALID, "号码参数必须是引用编号")


@dataclass
class ResolvedArgs:
    args: dict[str, Any]  # 可直接发给澜台：*_ref 已换成原始字段与号码原文
    refs: dict[str, Ref] = field(default_factory=dict)  # 澜台字段 → 使用的引用（P7 尾号比对用）
    repairs: list[RefRepair] = field(default_factory=list)


def resolve_tool_args(tool: str, args: Mapping[str, Any], vault: RefVault) -> ResolvedArgs:
    """解析一个工具调用的全部号码字段；任一字段不合法则整体拒绝（不调用银行接口）。"""
    out = dict(args)
    resolved = ResolvedArgs(args=out)
    issues: list[RefIssue] = []
    for spec in REF_FIELDS.get(tool, ()):
        has_ref = spec.ref_field in out
        has_raw = spec.bank_field in out
        if has_ref and has_raw:
            issues.append(
                RefIssue(spec.ref_field, RefErrorCode.REF_CONFLICT, "只填引用字段，不要同时填号码")
            )
            continue
        if not (has_ref or has_raw):
            continue
        name = spec.ref_field if has_ref else spec.bank_field
        raw = out.pop(name)
        if raw is None:
            continue
        try:
            r = resolve_ref(raw, spec.kind, vault, field=name)
        except RefResolutionError as e:
            issues.extend(e.issues)
            continue
        out[spec.bank_field] = r.ref.secret()
        resolved.refs[spec.bank_field] = r.ref
        if r.repair is not None:
            resolved.repairs.append(RefRepair(name, r.ref.id, r.repair))
    if issues:
        raise RefResolutionError(issues)
    return resolved
