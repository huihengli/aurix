"""计划条件表达式的小解释器（`when`）。不用 `eval`，也不经过 Python 的 `ast`。

语法（递归下降）：
    expr    := or
    or      := and ("or" and)*
    and     := not ("and" not)*
    not     := "not" not | cmp
    cmp     := sum (("=="|"!="|"<"|"<="|">"|">=") sum)?
    sum     := term (("+"|"-") term)*
    term    := unary (("*"|"/") unary)*
    unary   := "-" unary | atom
    atom    := 数字 | '字符串' | "字符串" | true | false | null | $引用 | "(" expr ")"

只认这些记号：其它任何标识符（函数名、属性访问、下划线开头的名字）、`.`、`[`、`**`、`,` 都直接拒绝。
数值一律 Decimal；数字字符串（澜台金额如 "2000.00"）与数字比较时按 Decimal 比较。
长度 ≤ 200、记号 ≤ 80、嵌套 ≤ 20。
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal, DivisionByZero, InvalidOperation
from typing import Any

from aurix_agent.plan.dsl import REF_PATTERN, RefError, RefPath, parse_ref

MAX_LEN = 200
MAX_TOKENS = 80
MAX_DEPTH = 20
MAX_ABS = Decimal("1e15")

_TOKEN = re.compile(
    r"\s*(?:"
    r"(?P<num>\d{1,15}(?:\.\d{1,6})?)"
    r"|(?P<str>'[^'\\]{0,50}'|\"[^\"\\]{0,50}\")"
    rf"|(?P<ref>{REF_PATTERN})(?![\w.\[(])"
    r"|(?P<op>==|!=|<=|>=|<|>|\+|-|\*|/|\(|\))"
    r"|(?P<word>[A-Za-z_][A-Za-z0-9_]*)"
    r")"
)
_KEYWORDS = {"and", "or", "not", "true", "false", "null"}


class ExprError(Exception):
    code = "EXPR_INVALID"


@dataclass(frozen=True)
class _Tok:
    kind: str  # num / str / ref / op / kw
    value: str


def _tokenize(text: str) -> list[_Tok]:
    if len(text) > MAX_LEN:
        raise ExprError(f"表达式超过 {MAX_LEN} 字符")
    out: list[_Tok] = []
    pos = 0
    stripped = text.rstrip()
    while pos < len(stripped):
        m = _TOKEN.match(stripped, pos)
        if m is None or m.end() == pos:
            raise ExprError(f"表达式含不支持的写法：{stripped[pos : pos + 10]!r}")
        kind = m.lastgroup or ""
        value = m.group(kind)
        if kind == "word":
            if value not in _KEYWORDS:
                raise ExprError(f"不支持的标识符 {value!r}：表达式里不能调用函数或访问变量")
            kind = "kw"
        out.append(_Tok(kind, value))
        pos = m.end()
        if len(out) > MAX_TOKENS:
            raise ExprError("表达式过长")
    if not out:
        raise ExprError("表达式为空")
    return out


# AST：用元组表示，求值时只认这几种节点
Node = tuple[Any, ...]


class _Parser:
    def __init__(self, tokens: list[_Tok]) -> None:
        self.toks = tokens
        self.i = 0
        self.refs: list[RefPath] = []

    def peek(self) -> _Tok | None:
        return self.toks[self.i] if self.i < len(self.toks) else None

    def accept(self, kind: str, *values: str) -> _Tok | None:
        t = self.peek()
        if t is not None and t.kind == kind and (not values or t.value in values):
            self.i += 1
            return t
        return None

    def parse(self) -> Node:
        node = self.or_(0)
        if self.peek() is not None:
            raise ExprError("表达式有多余内容")
        return node

    def _depth(self, d: int) -> int:
        if d > MAX_DEPTH:
            raise ExprError("表达式嵌套过深")
        return d + 1

    def or_(self, d: int) -> Node:
        d = self._depth(d)
        node = self.and_(d)
        while self.accept("kw", "or"):
            node = ("or", node, self.and_(d))
        return node

    def and_(self, d: int) -> Node:
        node = self.not_(d)
        while self.accept("kw", "and"):
            node = ("and", node, self.not_(d))
        return node

    def not_(self, d: int) -> Node:
        if self.accept("kw", "not"):
            return ("not", self.not_(self._depth(d)))
        return self.cmp(d)

    def cmp(self, d: int) -> Node:
        node = self.sum(d)
        t = self.accept("op", "==", "!=", "<", "<=", ">", ">=")
        if t is not None:
            node = ("cmp", t.value, node, self.sum(d))
            if self.accept("op", "==", "!=", "<", "<=", ">", ">="):
                raise ExprError("比较不能连写，请用 and 连接")
        return node

    def sum(self, d: int) -> Node:
        node = self.term(d)
        while True:
            t = self.accept("op", "+", "-")
            if t is None:
                return node
            node = ("arith", t.value, node, self.term(d))

    def term(self, d: int) -> Node:
        node = self.unary(d)
        while True:
            t = self.accept("op", "*", "/")
            if t is None:
                return node
            node = ("arith", t.value, node, self.unary(d))

    def unary(self, d: int) -> Node:
        if self.accept("op", "-"):
            return ("neg", self.unary(self._depth(d)))
        return self.atom(d)

    def atom(self, d: int) -> Node:
        t = self.peek()
        if t is None:
            raise ExprError("表达式不完整")
        self.i += 1
        if t.kind == "num":
            return ("lit", Decimal(t.value))
        if t.kind == "str":
            return ("lit", t.value[1:-1])
        if t.kind == "kw" and t.value in ("true", "false", "null"):
            return ("lit", {"true": True, "false": False, "null": None}[t.value])
        if t.kind == "ref":
            try:
                ref = parse_ref(t.value)
            except RefError as e:
                raise ExprError(str(e)) from e
            if ref is None:  # 记号已按引用格式匹配，不会发生
                raise ExprError("引用不合法")
            self.refs.append(ref)
            return ("ref", ref)
        if t.kind == "op" and t.value == "(":
            node = self.or_(self._depth(d))
            if not self.accept("op", ")"):
                raise ExprError("括号不匹配")
            return node
        raise ExprError(f"此处不应出现 {t.value!r}")


def _num(v: Any) -> Decimal | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, Decimal):
        return v
    if isinstance(v, int):
        return Decimal(v)
    if isinstance(v, str):
        try:
            d = Decimal(v)
        except InvalidOperation:
            return None
        return d if d.is_finite() else None
    return None


def _bound(v: Decimal) -> Decimal:
    if abs(v) > MAX_ABS:
        raise ExprError("数值超出范围")
    return v


@dataclass(frozen=True)
class Expr:
    text: str
    tree: Node = field(repr=False)
    refs: tuple[RefPath, ...]

    def evaluate(self, lookup: Callable[[RefPath], Any]) -> bool:
        result = _eval(self.tree, lookup)
        if not isinstance(result, bool):
            raise ExprError("条件表达式的结果必须是 true / false")
        return result


def _eval(node: Node, lookup: Callable[[RefPath], Any]) -> Any:
    op = node[0]
    if op == "lit":
        return node[1]
    if op == "ref":
        v = lookup(node[1])
        if isinstance(v, float):  # 只会是外部数据误用了浮点，按字符串转换避免精度问题
            return Decimal(str(v))
        if v is not None and not isinstance(v, str | int | bool | Decimal):
            raise ExprError("引用的值不是标量")
        return v
    if op == "not":
        return not _truth(_eval(node[1], lookup))
    if op == "and":
        return _truth(_eval(node[1], lookup)) and _truth(_eval(node[2], lookup))
    if op == "or":
        return _truth(_eval(node[1], lookup)) or _truth(_eval(node[2], lookup))
    if op == "neg":
        n = _num(_eval(node[1], lookup))
        if n is None:
            raise ExprError("负号只能用于数字")
        return -n
    if op == "arith":
        a, b = _num(_eval(node[2], lookup)), _num(_eval(node[3], lookup))
        if a is None or b is None:
            raise ExprError("四则运算只能用于数字")
        try:
            r = {"+": a + b, "-": a - b, "*": a * b}.get(node[1]) if node[1] != "/" else a / b
        except (DivisionByZero, InvalidOperation) as e:
            raise ExprError("除数不能为 0") from e
        if r is None:
            raise ExprError("未知运算")
        return _bound(r)
    if op == "cmp":
        return _compare(node[1], _eval(node[2], lookup), _eval(node[3], lookup))
    raise ExprError("未知表达式节点")


def _truth(v: Any) -> bool:
    if not isinstance(v, bool):
        raise ExprError("and / or / not 只能用于 true / false")
    return v


def _compare(op: str, a: Any, b: Any) -> bool:
    na, nb = _num(a), _num(b)
    if na is not None and nb is not None and not (isinstance(a, str) and isinstance(b, str)):
        x: Any = na
        y: Any = nb
    elif op in ("==", "!="):
        x, y = a, b
    else:
        raise ExprError("大小比较只能用于数字")
    if op == "==":
        return bool(x == y)
    if op == "!=":
        return bool(x != y)
    if op == "<":
        return bool(x < y)
    if op == "<=":
        return bool(x <= y)
    if op == ">":
        return bool(x > y)
    return bool(x >= y)


def compile_expr(text: str) -> Expr:
    if not isinstance(text, str):
        raise ExprError("表达式必须是字符串")
    parser = _Parser(_tokenize(text))
    tree = parser.parse()
    return Expr(text, tree, tuple(parser.refs))
