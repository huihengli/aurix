"""文本规范化：全角转半角、语音转写的中文数字号码转阿拉伯数字。

只做"识别号码所必需"的最小改动，不碰中文标点和其它文字：
- 全角数字、字母、`+ - . *` 与全角空格转为半角；
- 连续 ≥11 位、不带数位单位的中文数字（"幺三八零零…"）转为阿拉伯数字，用于识别手机号、账号；
- 验证码关键词后 4–6 位中文数字同样转换，随后由抽取器打码。

"两千五"这类带数位单位的金额表达不在这里转换，交给金额解析器（`provenance.amounts`）。
"""

from __future__ import annotations

import re

# 语音转写里出现的数字读法：幺=1、洞=0、两=2
CN_DIGITS: dict[str, str] = {
    "零": "0",
    "〇": "0",
    "洞": "0",
    "一": "1",
    "幺": "1",
    "二": "2",
    "两": "2",
    "三": "3",
    "四": "4",
    "五": "5",
    "六": "6",
    "七": "7",
    "八": "8",
    "九": "9",
}
_CN_D = "".join(CN_DIGITS)
_DASHES = "‐‑‒–—―－"

_FULLWIDTH = {
    **{chr(0xFF10 + i): str(i) for i in range(10)},
    **{chr(0xFF21 + i): chr(0x41 + i) for i in range(26)},
    **{chr(0xFF41 + i): chr(0x61 + i) for i in range(26)},
    "　": " ",
    " ": " ",
    "＋": "+",
    "．": ".",
    "＊": "*",
    **dict.fromkeys(_DASHES, "-"),
}
_FULLWIDTH_TABLE = str.maketrans(_FULLWIDTH)

# 数字串（中文/阿拉伯混写），允许单个空格或横线分组
_SPOKEN_RUN = re.compile(rf"[{_CN_D}0-9](?:[ -]?[{_CN_D}0-9])+")
_SPOKEN_OTP = re.compile(
    rf"(验证码|校验码|动态码|短信码|确认码)([^{_CN_D}0-9]{{0,6}}?)([{_CN_D}]{{4,6}})"
)
_MIN_SPOKEN_DIGITS = 11


def to_halfwidth(text: str) -> str:
    return text.translate(_FULLWIDTH_TABLE)


def _cn_to_digits(s: str) -> str:
    return "".join(CN_DIGITS.get(c, c) for c in s)


def _convert_spoken_run(m: re.Match[str]) -> str:
    run = m.group(0)
    digits = sum(1 for c in run if c.isdigit() or c in CN_DIGITS)
    if digits >= _MIN_SPOKEN_DIGITS and any(c in CN_DIGITS for c in run):
        return _cn_to_digits(run)
    return run


def normalize_text(text: str) -> str:
    text = to_halfwidth(text)
    text = _SPOKEN_OTP.sub(lambda m: m.group(1) + m.group(2) + _cn_to_digits(m.group(3)), text)
    return _SPOKEN_RUN.sub(_convert_spoken_run, text)
