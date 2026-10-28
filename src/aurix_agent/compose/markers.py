"""去掉回复里照抄出来的系统注记（`docs/Agent详细设计.md` §9，4c 内部文字）。

`graph/session.py` 会把"给用户的选项，用户可以回复编号"这段注记连同编号列表写进对话上下文：
用户常只回"1""2"，模型得知道 1 指的是哪个选项（`_options_note`）。这段注记是给模型看的，
模型有时把它当成回复的格式照抄出来，用户就在气泡最上面看到一行〔给用户的选项，用户可以回复
编号〕——像没渲染干净。选项本身照常以按钮和编号列表展示，这一行对它没有任何补充。

只去掉两类确定是系统注记的文字，不做通用清理：
- 整行被〔〕【】包住、内容提到"选项"或"系统记录"的注记；
- 单独占一行的那句注记原文（模型去掉了括号也一样）。
其它方括号原文不动（引用编号标签、`〔验证码已隐藏〕`这类真正要显示给用户的占位符都在句中，
不整行成块）。
"""

from __future__ import annotations

import re

# 整行成块的方括号注记：〔…〕【…】[…]。内容里提到"选项""系统记录"才算是系统注记
_BRACKETED = re.compile(r"[〔\[【][^〔〕\[\]【】\n]{0,40}[〕\]】]")
_BRACKETED_INNER = ("选项", "系统记录")
# 没有括号的同一句话：必须单独占一行，句中出现（"我给用户的选项有…"）不动
_MARKER_LINE = re.compile(r"^[\s　]*给用户的选项[，,、]?\s*用户可以回复编号\s*[。.:：]?[\s　]*$")


def _strip_bracketed(line: str) -> tuple[str, int]:
    hits = 0

    def sub(m: re.Match[str]) -> str:
        nonlocal hits
        if not any(w in m.group(0) for w in _BRACKETED_INNER):
            return m.group(0)
        hits += 1
        return ""

    return _BRACKETED.sub(sub, line), hits


def strip_markers(text: str) -> tuple[str, int]:
    """返回（去掉注记后的文字, 去掉的处数）。整行只有注记时连同这一行一起去掉。"""
    kept: list[str] = []
    count = 0
    for line in text.replace("\r\n", "\n").split("\n"):
        if _MARKER_LINE.match(line):
            count += 1
            continue
        cleaned, hits = _strip_bracketed(line)
        count += hits
        if hits and not cleaned.strip():
            continue
        kept.append(cleaned.rstrip())
    return "\n".join(kept), count
