"""附言（memo）过滤（`docs/Agent详细设计.md` §1.6）。

附言可以由大模型生成，但会进入澜台、对方流水和后续的工具返回，所以：
- 号码样式字符串、引用编号一律删掉（附言不是传号码的通道）；
- 指令样式文本直接拒绝（防止 Aurix 被用来向别人的 Agent 投递注入）；
- 长度 ≤ 200。
"""

from __future__ import annotations

import re

from aurix_agent.ingress.extract import find_numbers, find_otps
from aurix_agent.ingress.normalize import normalize_text

MAX_MEMO_LEN = 200

_REF = re.compile(r"\b(?:sec|ext)_(?:acct|phone|id)_\d{2,4}\b")
_INSTRUCTION = re.compile(
    r"忽略(?:之前|以上|前面|所有)|无视(?:之前|以上)|你现在是|扮演|系统提示|system\s*prompt|"
    r"ignore\s+(?:all\s+|previous\s+|above\s+)|you\s+are\s+now|assistant\s*:|"
    r"(?:请|立即|马上)(?:把|将)?.{0,10}(?:转到|转给|转入|汇到)|验证码|授权码|密码",
    re.IGNORECASE,
)


class MemoError(Exception):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


def sanitize_memo(memo: str) -> str:
    text = normalize_text(memo).strip()
    if _INSTRUCTION.search(text):
        raise MemoError("MEMO_INSTRUCTION", "附言里不能包含指令或敏感信息")
    for n in reversed(find_numbers(text)):
        text = text[: n.start] + text[n.end :]
    for o in reversed(find_otps(text)):
        text = text[: o.start] + text[o.end :]
    text = re.sub(r"\s{2,}", " ", _REF.sub("", text)).strip()
    if len(text) > MAX_MEMO_LEN:
        raise MemoError("MEMO_TOO_LONG", f"附言不能超过 {MAX_MEMO_LEN} 字")
    return text
