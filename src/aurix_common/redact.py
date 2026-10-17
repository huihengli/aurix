"""敏感信息脱敏：用于日志及一切落盘文本。

规则按顺序执行，先处理带上下文的验证码，再处理令牌和各类号码。
"""

from __future__ import annotations

import re
from collections.abc import Callable

_D = r"[0-9０-９]"  # 兼容全角数字

# 验证码：关键词后 4–6 位数字；以及 JSON 里的 "code"/"otp" 字段
_OTP_KEYWORD = re.compile(
    rf"(验证码|校验码|动态码|短信码|otp|OTP)([\s:：是为]{{0,4}})({_D}{{4,6}})(?!{_D})"
)
_OTP_JSON = re.compile(rf"""(["'](?:code|otp)["']\s*:\s*["']?)({_D}{{4,6}})(["']?)""")

# 令牌：澜台令牌前缀 lt_x_ / lt_a_ 等；以及 Bearer 头
_LT_TOKEN = re.compile(r"\blt_[a-z]_[\w-]+")
_BEARER = re.compile(r"(Bearer\s+)[\w.~+/=-]+", re.IGNORECASE)
# 大模型服务商 API 密钥（sk-...）
_SK_KEY = re.compile(r"\bsk-[\w-]{8,}")

# 身份证号（18 位，末位可为 X）
_ID_CARD = re.compile(rf"(?<!{_D}){_D}{{17}}[{_D[1:-1]}Xx](?!{_D})")
# 银行账号 / 卡号：16–19 位，允许空格或横线分组
_ACCOUNT = re.compile(rf"(?<!{_D})(?:{_D}[ -]?){{15,18}}{_D}(?!{_D})")
# 手机号：可带 +86，允许 3-4-4 分组
_PHONE = re.compile(rf"(?<!{_D})(?:\+?86[ -]?)?1[3-9]{_D}(?:[ -]?{_D}{{4}}){{2}}(?!{_D})")


def _digits(s: str) -> str:
    return "".join(c for c in s if c.isdigit())


def _mask_account(m: re.Match[str]) -> str:
    return "****" + _digits(m.group(0))[-4:]


def _mask_phone(m: re.Match[str]) -> str:
    d = _digits(m.group(0))[-11:]
    return f"{d[:3]}****{d[-4:]}"


_RULES: list[tuple[re.Pattern[str], str | Callable[[re.Match[str]], str]]] = [
    (_OTP_KEYWORD, r"\1\2******"),
    (_OTP_JSON, r"\1******\3"),
    (_LT_TOKEN, "lt_***"),
    (_BEARER, r"\1***"),
    (_SK_KEY, "sk-***"),
    (_ID_CARD, lambda m: "******" + m.group(0)[-4:]),
    (_ACCOUNT, _mask_account),
    (_PHONE, _mask_phone),
]


def redact(text: str) -> str:
    for pattern, repl in _RULES:
        text = pattern.sub(repl, text)
    return text


# 审计里的摘要类字段（哈希、签名、公钥）：十六进制 / base64 串里常会碰巧出现 11 位或 16–19 位
# 连续数字，被当成手机号、账号打码后，记录就再也校验不了。只有键名表明是摘要、且值的形状
# 确实像摘要（≥32 位十六进制或 base64、不是纯数字）时才原样保留；纯数字串照样打码，
# 所以不能借这些键名夹带号码。
_DIGEST_KEY = re.compile(r"(^|_)(hash|head|sig|signature|public_key|key_id|fingerprint)$")
_DIGEST_VALUE = re.compile(r"^(?:[0-9a-fA-F]{32,128}|[A-Za-z0-9_\-+/]{32,128}={0,2})$")


def is_digest(key: str, value: str) -> bool:
    return bool(_DIGEST_KEY.search(key) and _DIGEST_VALUE.match(value) and not value.isdigit())


def redact_field(key: str, value: str) -> str:
    """按字段脱敏：摘要类字段原样保留，其余同 redact()。"""
    return value if is_digest(key, value) else redact(value)
