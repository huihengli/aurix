"""回复防幻觉（`docs/Agent详细设计.md` §9）：数字溯源与状态词白名单。

- 数字溯源：回复里的每个金额、日期分量、尾号、百分比、计数，都必须能在本轮证据里找到
  （用户原话、工具返回、执行报告）。比较前规范化为 Decimal，"1,500.00 / 1500 元 / 一千五百元"
  视为同一个数。很小的整数（≤ 12，常用于"第 1 步""3 笔"）放行；列表长度也算证据。
- 状态词白名单："成功 / 已转账 / 已冻结 …"只有本轮报告里有 `EXECUTED` 或 `changed=true`
  的节点时才允许出现。
- 余额只能来自本轮 `get_balance`：证据只收本轮工具返回，没查余额就编不出余额数字。

检查只看大模型写的那一部分；模板句（状态行、固定提醒）不经过大模型，不在检查范围。
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any

from aurix_agent.provenance.amounts import extract_amounts

SMALL_INT_MAX = 12

SUCCESS_WORDS = re.compile(
    r"转账成功|支付成功|付款成功|执行成功|办理成功|操作成功|申购成功|赎回成功|挂失成功|冻结成功"
    r"|已转账|已转出|已转给|已付款|已支付|已完成|已执行|已冻结|已挂失|已申购|已赎回|已到账|已办理"
    r"|已为你(?:转|冻结|挂失|申购|赎回|支付|办理|预留)|已经(?:转|冻结|挂失|支付|付)(?:好|了|过去)"
)

_REF = re.compile(r"\b(?:sec|ext)_(?:acct|phone|id)_\d{2,4}\b|\b[a-z]{1,5}_[A-Za-z0-9]{1,40}\b")
_NUM = re.compile(r"(?<![\w.])\d{1,3}(?:,\d{3})+(?:\.\d+)?|(?<![\w.])\d+(?:\.\d+)?")
_DATE_PARTS = re.compile(r"(\d{4})-(\d{2})-(\d{2})")
_UNIT_GAP = re.compile(r"(\d)\s+([万千百亿kKwW])")


def _dec(text: str) -> Decimal | None:
    try:
        d = Decimal(text.replace(",", ""))
    except InvalidOperation:
        return None
    return d.normalize() if d.is_finite() else None


@dataclass
class Evidence:
    """本轮可以引用的数字。"""

    numbers: set[Decimal] = field(default_factory=set)

    def add_text(self, text: str) -> None:
        stripped = _REF.sub(" ", text)
        for m in _DATE_PARTS.finditer(stripped):
            for part in m.groups():
                self.numbers.add(Decimal(int(part)))
        for m in _NUM.finditer(stripped):
            d = _dec(m.group(0))
            if d is not None:
                self.numbers.add(d)
        for mention in extract_amounts(text):
            self.numbers.add(mention.value.normalize())

    def add_data(self, data: Any) -> None:
        if isinstance(data, str):
            self.add_text(data)
        elif isinstance(data, bool) or data is None:
            return
        elif isinstance(data, int | float | Decimal):
            d = _dec(str(data))
            if d is not None:
                self.numbers.add(d)
        elif isinstance(data, Mapping):
            for v in data.values():
                self.add_data(v)
        elif isinstance(data, list | tuple):
            self.numbers.add(Decimal(len(data)))
            for v in data:
                self.add_data(v)

    def covers(self, value: Decimal) -> bool:
        v = value.normalize()
        if v == v.to_integral_value() and 0 <= v <= SMALL_INT_MAX:
            return True
        return v in self.numbers


def reply_numbers(text: str) -> list[tuple[str, Decimal]]:
    """回复里出现的数字（阿拉伯数字与中文金额），引用编号与 ID 里的数字不算。"""
    stripped = _REF.sub(" ", text)
    out: list[tuple[str, Decimal]] = []
    for m in _NUM.finditer(stripped):
        d = _dec(m.group(0))
        if d is not None:
            out.append((m.group(0), d))
    # 金额写法（"两千五""2万""1.5k"）按金额解析器换算后再核对，"2 万"不能当成 2 放过
    joined = _UNIT_GAP.sub(r"\1\2", stripped)
    out.extend((m.text, m.value.normalize()) for m in extract_amounts(joined))
    return out


@dataclass(frozen=True)
class GroundingIssue:
    kind: str  # unsourced_number / success_word
    text: str

    def describe(self) -> str:
        if self.kind == "success_word":
            return f"「{self.text}」：本轮没有已执行的操作，不能这样说"
        return f"「{self.text}」：在本轮的工具结果和用户原话里找不到这个数字"


def check_reply(text: str, evidence: Evidence, *, success_allowed: bool) -> list[GroundingIssue]:
    issues: list[GroundingIssue] = []
    if not success_allowed:
        issues.extend(
            GroundingIssue("success_word", m.group(0)) for m in SUCCESS_WORDS.finditer(text)
        )
    seen: set[str] = set()
    for raw, value in reply_numbers(text):
        if raw in seen:
            continue
        seen.add(raw)
        if not evidence.covers(value):
            issues.append(GroundingIssue("unsourced_number", raw))
    return issues


def feedback(issues: Iterable[GroundingIssue]) -> str:
    """给大模型重写时的说明。"""
    lines = "\n".join(f"- {i.describe()}" for i in issues)
    return (
        "你的回复有无法核对来源的内容，请重写：只使用本轮工具结果和用户原话里出现过的数字，"
        "没有已执行的操作时不要说成功或已完成。\n" + lines
    )
