"""`calc` 工具：大模型需要的一切金额计算都走这里，不心算（`docs/Agent详细设计.md` §1.6、§7）。

- `evaluate`：四则运算 + 括号 + 百分号，`Decimal` 计算，自写的递归下降解析器，不用 `eval`；
- `split_even`：AA 均摊到"分"，余数由发起人（第 0 份）承担；
- `split_by_ratio`：按比例分摊，余数同样归发起人。

结果交给 `AmountSources.add_calc` 登记，计划里的金额才能引用它。
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal, DivisionByZero, InvalidOperation
from typing import Any

from aurix_agent.llm.client import ToolSpec

MAX_EXPR_LEN = 200
MAX_DEPTH = 20
MAX_ABS = Decimal("1e12")
MAX_PARTS = 100
CENT = Decimal("0.01")

_TOKEN = re.compile(r"\s*(?:(\d+(?:\.\d+)?)|([-+*/()%×÷]))")


class CalcError(Exception):
    code = "CALC_INVALID"


@dataclass(frozen=True)
class CalcResult:
    expression: str
    value: Decimal  # 精确值
    rounded: Decimal  # 四舍五入到分，用作金额

    def as_dict(self) -> dict[str, str]:
        return {
            "expression": self.expression,
            "value": str(self.value),
            "rounded": f"{self.rounded}",
        }


class _Parser:
    def __init__(self, text: str) -> None:
        self.tokens: list[str] = []
        pos = 0
        text = text.rstrip()
        while pos < len(text):
            m = _TOKEN.match(text, pos)
            if m is None or m.end() == pos:
                raise CalcError("表达式只能包含数字、+ - * / ( ) %")
            self.tokens.append(m.group(1) or m.group(2))
            pos = m.end()
        self.i = 0

    def peek(self) -> str | None:
        return self.tokens[self.i] if self.i < len(self.tokens) else None

    def take(self) -> str:
        tok = self.peek()
        if tok is None:
            raise CalcError("表达式不完整")
        self.i += 1
        return tok

    def expr(self, depth: int) -> Decimal:
        if depth > MAX_DEPTH:
            raise CalcError("表达式嵌套过深")
        value = self.term(depth)
        while self.peek() in ("+", "-"):
            op = self.take()
            rhs = self.term(depth)
            value = value + rhs if op == "+" else value - rhs
            _bound(value)
        return value

    def term(self, depth: int) -> Decimal:
        value = self.factor(depth)
        while self.peek() in ("*", "/", "×", "÷"):
            op = self.take()
            rhs = self.factor(depth)
            if op in ("*", "×"):
                value = value * rhs
            else:
                if rhs == 0:
                    raise CalcError("除数为 0")
                value = value / rhs
            _bound(value)
        return value

    def factor(self, depth: int) -> Decimal:
        tok = self.take()
        if tok in ("+", "-"):
            inner = self.factor(depth + 1)
            return inner if tok == "+" else -inner
        if tok == "(":
            value = self.expr(depth + 1)
            if self.take() != ")":
                raise CalcError("括号不匹配")
        elif tok[0].isdigit():
            value = Decimal(tok)
        else:
            raise CalcError("表达式格式不对")
        if self.peek() == "%":
            self.take()
            value = value / 100
        return _bound(value)


def _bound(value: Decimal) -> Decimal:
    if abs(value) > MAX_ABS:
        raise CalcError("数值过大")
    return value


def evaluate(expression: str) -> CalcResult:
    if not isinstance(expression, str) or not expression.strip():
        raise CalcError("表达式为空")
    if len(expression) > MAX_EXPR_LEN:
        raise CalcError("表达式过长")
    parser = _Parser(expression.replace(",", ""))
    try:
        value = parser.expr(0)
    except (InvalidOperation, DivisionByZero) as e:
        raise CalcError("无法计算") from e
    if parser.peek() is not None:
        raise CalcError("表达式格式不对")
    return CalcResult(expression.strip(), value, value.quantize(CENT, rounding=ROUND_HALF_UP))


@dataclass(frozen=True)
class SplitResult:
    total: Decimal
    shares: tuple[Decimal, ...]  # shares[0] 是发起人那份（承担余数）

    @property
    def others(self) -> Decimal:
        """非发起人每人应付（均摊时都相同）。"""
        return self.shares[1] if len(self.shares) > 1 else self.shares[0]

    def as_dict(self) -> dict[str, Any]:
        return {"total": f"{self.total}", "shares": [f"{s}" for s in self.shares]}


def _money(total: Decimal | str) -> Decimal:
    try:
        value = Decimal(str(total))
    except InvalidOperation as e:
        raise CalcError("金额格式不对") from e
    if not value.is_finite() or value <= 0 or value != value.quantize(CENT) or value > MAX_ABS:
        raise CalcError("金额必须为正数且最多两位小数")
    return value.quantize(CENT)


def split_even(total: Decimal | str, n: int) -> SplitResult:
    amount = _money(total)
    if not isinstance(n, int) or isinstance(n, bool) or not 1 <= n <= MAX_PARTS:
        raise CalcError(f"人数必须是 1–{MAX_PARTS} 的整数")
    each = (amount / n).quantize(CENT, rounding=ROUND_DOWN)
    if each <= 0:
        raise CalcError("金额太小，无法分摊")
    first = amount - each * (n - 1)
    return SplitResult(amount, (first, *([each] * (n - 1))))


def split_by_ratio(total: Decimal | str, weights: Sequence[Decimal | int | str]) -> SplitResult:
    amount = _money(total)
    if not 1 <= len(weights) <= MAX_PARTS:
        raise CalcError(f"份数必须是 1–{MAX_PARTS}")
    try:
        ws = [Decimal(str(w)) for w in weights]
    except InvalidOperation as e:
        raise CalcError("比例格式不对") from e
    if any(not w.is_finite() or w <= 0 for w in ws):
        raise CalcError("比例必须为正数")
    s = sum(ws)
    parts = [(amount * w / s).quantize(CENT, rounding=ROUND_DOWN) for w in ws]
    if any(p <= 0 for p in parts):
        raise CalcError("金额太小，无法分摊")
    parts[0] += amount - sum(parts)
    return SplitResult(amount, tuple(parts))


def run_calc(args: Mapping[str, Any]) -> dict[str, Any]:
    """`calc` 工具入口：按 `op` 分派。返回值进入大模型上下文并登记为金额来源。"""
    op = args.get("op", "eval")
    if op == "eval":
        return evaluate(str(args.get("expression", ""))).as_dict()
    if op == "split":
        n = args.get("n")
        if not isinstance(n, int):
            raise CalcError("n 必须是整数")
        return split_even(str(args.get("total", "")), n).as_dict()
    if op == "split_ratio":
        weights = args.get("weights")
        if not isinstance(weights, list):
            raise CalcError("weights 必须是数组")
        return split_by_ratio(str(args.get("total", "")), weights).as_dict()
    raise CalcError("op 只能是 eval / split / split_ratio")


CALC_TOOL = ToolSpec(
    name="calc",
    description=(
        "金额计算。所有需要计算的金额（AA 分摊、按比例、合计、差额）必须用这个工具，不要心算。"
        "op=eval：四则运算表达式；op=split：把 total 均摊给 n 人（含发起人，余数由发起人承担）；"
        "op=split_ratio：按 weights 比例分摊 total。"
    ),
    input_schema={
        "type": "object",
        "properties": {
            "op": {"type": "string", "enum": ["eval", "split", "split_ratio"]},
            "expression": {"type": ["string", "null"], "description": "op=eval 时的表达式"},
            "total": {"type": ["string", "null"], "description": "分摊总额，最多两位小数"},
            "n": {"type": ["integer", "null"], "description": "op=split 时的人数"},
            "weights": {
                "type": ["array", "null"],
                "items": {"type": "string"},
                "description": "op=split_ratio 时的比例",
            },
        },
        "required": ["op", "expression", "total", "n", "weights"],
        "additionalProperties": False,
    },
)
