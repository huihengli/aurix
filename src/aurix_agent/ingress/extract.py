"""敏感号码与验证码的抽取（输入应先经 `normalize_text`）。

| 类型 | 规则 |
|---|---|
| 身份证号 | 18 位（末位可为 X）且校验位正确 |
| 手机号 | `1[3-9]\\d{9}`，可带 `+86`/`86` 前缀，允许 3-4-4 分组 |
| 账号/卡号 | 16–19 位数字，允许空格、横线分组 |
| 验证码 | "验证码/校验码/动态码…"附近的 4–6 位数字 |

分组之间只允许单个空格或横线。一串用分隔符连起来的数字如果整体不像号码，会按分组切开再识别，
避免"转 2000 13800000001"这类写法让手机号漏网。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum


class NumberKind(StrEnum):
    ACCOUNT = "acct"
    PHONE = "phone"
    ID_CARD = "id"


@dataclass(frozen=True)
class NumberSpan:
    kind: NumberKind
    start: int
    end: int
    value: str  # 规范化后的值：纯数字（身份证末位大写 X）

    @property
    def tail4(self) -> str:
        return self.value[-4:]


@dataclass(frozen=True)
class OtpSpan:
    start: int
    end: int  # 只覆盖验证码数字本身


_OTP_WORDS = r"(?:验证码|校验码|动态码|短信码|确认码|otp|OTP)"
# 关键词与数字之间只允许少量虚词，避免把"验证码发你了，转2000"里的金额当成验证码
_OTP_FILLER = r"[\s:：,，是为了我的收到发给你就]{0,6}"
_OTP_AFTER = re.compile(rf"{_OTP_WORDS}{_OTP_FILLER}(?<!\d)(\d{{4,6}})(?!\d)")
# "123456 是验证码"：必须有"是/为"连接，避免把号码最后一组当成验证码
_OTP_BEFORE = re.compile(
    rf"(?<![\d.-])(\d{{4,6}})(?!\d)\s*(?:是|为|就是)(?:我的|你的)?(?:短信)?{_OTP_WORDS}"
)

# 一串数字分组：前后不能紧挨字母、数字、下划线（排除 sec_acct_01、acc_001 之类的 ID）
_GROUPED = re.compile(r"(?<![\w.])\+?\d+(?:[ -]\d+)*(?:[Xx])?(?![\w])", re.ASCII)
_GROUP = re.compile(r"\d+(?:[Xx](?!\w))?", re.ASCII)
_PHONE = re.compile(r"1[3-9]\d{9}")

_ID_WEIGHTS = (7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2)
_ID_CHECK = "10X98765432"


def id_checksum_ok(value: str) -> bool:
    if len(value) != 18 or not value[:17].isdigit():
        return False
    total = sum(int(c) * w for c, w in zip(value[:17], _ID_WEIGHTS, strict=True))
    return _ID_CHECK[total % 11] == value[17].upper()


def classify(raw: str) -> tuple[NumberKind, str] | None:
    """把一段（可能带分隔符、+86 前缀的）数字串归类，返回 (类型, 规范值)。"""
    plus = raw.startswith("+")
    body = "".join(c for c in raw if c.isdigit() or c in "Xx").upper()
    if body.endswith("X"):
        if "X" in body[:-1]:
            return None
        # 末位 X 只可能是身份证；校验位不对也按身份证处理（宁可多打码）
        return (NumberKind.ID_CARD, body) if len(body) == 18 else None
    if "X" in body:
        return None
    if plus or (len(body) == 13 and body.startswith("86")):
        if body.startswith("86") and _PHONE.fullmatch(body[2:]):
            return NumberKind.PHONE, body[2:]
        return None
    if len(body) == 18 and id_checksum_ok(body):
        return NumberKind.ID_CARD, body
    if len(body) == 11 and _PHONE.fullmatch(body):
        return NumberKind.PHONE, body
    if 16 <= len(body) <= 19:
        return NumberKind.ACCOUNT, body
    return None


def find_otps(text: str) -> list[OtpSpan]:
    spans = {(m.start(1), m.end(1)) for p in (_OTP_AFTER, _OTP_BEFORE) for m in p.finditer(text)}
    return [OtpSpan(s, e) for s, e in sorted(spans)]


def find_numbers(text: str) -> list[NumberSpan]:
    found: list[NumberSpan] = []
    for m in _GROUPED.finditer(text):
        whole = classify(m.group(0))
        if whole is not None:
            found.append(NumberSpan(whole[0], m.start(), m.end(), whole[1]))
            continue
        found.extend(_split_groups(m.group(0), m.start()))
    return found


def _split_groups(run: str, offset: int) -> list[NumberSpan]:
    """整体不像号码时按分组切开，从左到右贪心取最长的能归类的连续分组。"""
    groups = [(g.start(), g.end()) for g in _GROUP.finditer(run)]
    out: list[NumberSpan] = []
    i = 0
    while i < len(groups):
        for j in range(len(groups), i, -1):
            start = groups[i][0]
            # +86 前缀紧挨第一组时一并计入
            if i == 0 and run.startswith("+"):
                start = 0
            got = classify(run[start : groups[j - 1][1]])
            if got is not None:
                out.append(NumberSpan(got[0], offset + start, offset + groups[j - 1][1], got[1]))
                i = j
                break
        else:
            i += 1
    return out
