"""金额解析与来源校验（`docs/Agent详细设计.md` §1.6、§7）。

解析器把用户的口语金额换成 `Decimal`：
"两千五" 2500 · "1.5万" 15000 · "2k" 2000 · "￥2,000" 2000 · "两千块" 2000 · "三块五" 3.5 ·
"五毛" 0.5 · "一万二千五" 12500 · "两千零五" 2005 · "一千二百三十四点五六" 1234.56。

规则刻意保守：读不懂就返回 None（交给大模型去问用户），不猜。
- 单位后紧跟的单个数字按下一级单位理解（"两千五"=2500、"一万五"=15000、"三块五"=3.5）；
- 连续数字没有单位（"一二三"）不是金额；
- 小数超过两位的不是合法金额。

来源校验：计划里的金额必须等于用户说过的某个金额、`calc` 的结果，或某次工具返回的金额字段。
扣款金额（转账、商户支付、存定期、理财申购、创建预留）更严：工具返回里只认交易类字段——
流水 `list_transactions` 的 `items[].amount` 与操作摘要（prepare / `get_operation` /
`cancel_operation`）的 `summary.amount`；余额、限额、可用、剩余、手续费等字段不能当扣款金额。
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Any

from aurix_agent.ingress.normalize import to_halfwidth

_CN_NUM: dict[str, int] = {
    "零": 0,
    "〇": 0,
    "一": 1,
    "壹": 1,
    "幺": 1,
    "二": 2,
    "贰": 2,
    "两": 2,
    "俩": 2,
    "三": 3,
    "叁": 3,
    "四": 4,
    "肆": 4,
    "五": 5,
    "伍": 5,
    "六": 6,
    "陆": 6,
    "七": 7,
    "柒": 7,
    "八": 8,
    "捌": 8,
    "九": 9,
    "玖": 9,
}
_SMALL: dict[str, int] = {"十": 10, "拾": 10, "百": 100, "佰": 100, "千": 1000, "仟": 1000}
_BIG: dict[str, int] = {"万": 10_000, "萬": 10_000, "亿": 100_000_000, "億": 100_000_000}
_YUAN = "元块圆"
_JIAO = "角毛"
_FEN = "分"
_LATIN_UNIT = {"k": 1000, "K": 1000, "w": 10_000, "W": 10_000}

_ARABIC = re.compile(r"\d+(?:\.\d+)?")
_PREFIX = re.compile(r"^(?:[￥¥]|人民币|RMB|CNY)\s*", re.IGNORECASE)
_SUFFIX = re.compile(r"(?<=[元块圆])钱$|(?:\s*(?:人民币|RMB|CNY))?\s*整?$", re.IGNORECASE)
_THOUSANDS = re.compile(r"(?<=\d),(?=\d{3}(?!\d))")

TWO_PLACES = Decimal("0.01")


class _Bad(Exception):
    pass


def _tokens(s: str) -> list[tuple[str, Decimal]]:
    """切成 ('n', 数值) / ('s', 小单位) / ('b', 大单位) / ('z', 0) 序列。

    遇到不认识的字符抛 _Bad。
    """
    out: list[tuple[str, Decimal]] = []
    i = 0
    while i < len(s):
        c = s[i]
        m = _ARABIC.match(s, i)
        if m:
            out.append(("n", Decimal(m.group(0))))
            i = m.end()
            continue
        if c in ("零", "〇"):
            out.append(("z", Decimal(0)))
        elif c in _CN_NUM:
            out.append(("n", Decimal(_CN_NUM[c])))
        elif c in _SMALL:
            out.append(("s", Decimal(_SMALL[c])))
        elif c in _BIG:
            out.append(("b", Decimal(_BIG[c])))
        elif c in _LATIN_UNIT and out and out[-1][0] == "n":
            unit = _LATIN_UNIT[c]
            out.append(("b" if unit >= 10_000 else "s", Decimal(unit)))
        elif c.isspace():
            pass
        else:
            raise _Bad(c)
        i += 1
    return out


def _parse_integer(s: str) -> Decimal:
    """整数部分（可带阿拉伯小数，如 "1.5万"），支持"两千五"式省略。"""
    toks = _tokens(s)
    if not toks:
        raise _Bad(s)
    total = Decimal(0)
    section = Decimal(0)
    number: Decimal | None = None
    prev: str | None = None  # 上一个记号类型
    last_small: Decimal | None = None  # 本节最近的小单位
    last_big: Decimal | None = None
    zero_seen = False
    for kind, val in toks:
        if kind == "n":
            if number is not None:
                raise _Bad("连续数字")
            number = val
        elif kind == "z":
            if number is not None:
                raise _Bad("数字后接零")
            zero_seen = True
        elif kind == "s":
            if last_small is not None and val >= last_small:
                raise _Bad("单位顺序")
            if number is None:
                if prev not in (None, "b", "z"):
                    raise _Bad("单位前缺数字")
                number = Decimal(1)  # "十五" = 15
            section += number * val
            number, last_small, zero_seen = None, val, False
        else:  # 大单位
            if last_big is not None and val >= last_big:
                raise _Bad("单位顺序")
            if number is not None:
                section += number
            if section == 0:
                raise _Bad("大单位前缺数字")
            total += section * val
            section, number, last_small, last_big, zero_seen = Decimal(0), None, None, val, False
        prev = kind
    if number is not None:
        # 单位后紧跟一个一位整数：按下一级单位（"两千五"、"一万五"）
        if prev == "n" and not zero_seen and number == number.to_integral() and number < 10:
            unit = last_small if last_small is not None else last_big
            idx = len(toks) - 2
            if unit is not None and idx >= 0 and toks[idx][0] in ("s", "b"):
                number *= unit / 10
        elif last_small is not None and number >= last_small:
            raise _Bad("尾数过大")
        section += number
    return total + section


def _parse_fraction_digits(s: str) -> str:
    digits = []
    for c in s:
        if c.isdigit():
            digits.append(c)
        elif c in _CN_NUM or c in ("零", "〇"):
            digits.append(str(_CN_NUM.get(c, 0)))
        else:
            raise _Bad(c)
    if not digits:
        raise _Bad("点后无数字")
    return "".join(digits)


def _parse_yuan_part(s: str) -> Decimal:
    if "点" in s:
        left, _, right = s.partition("点")
        integer = _parse_integer(left) if left else Decimal(0)
        return integer + Decimal("0." + _parse_fraction_digits(right))
    return _parse_integer(s)


def _single_digit(s: str) -> int:
    s = s.strip()
    if len(s) == 1 and s.isdigit():
        return int(s)
    if len(s) == 1 and s in _CN_NUM:
        return _CN_NUM[s]
    raise _Bad(s)


def _parse_cents(s: str) -> Decimal:
    """元之后的角、分部分："五" "五毛" "五毛五" "五毛五分" "零五分" "零五" "50"。"""
    s = s.strip()
    if not s:
        return Decimal(0)
    if re.fullmatch(r"\d{2}", s):
        return Decimal(s) / 100
    if s[0] in ("零", "〇", "0"):
        return Decimal(_single_digit(s[1:].removesuffix(_FEN))) / 100
    m = re.search(f"[{_JIAO}]", s)
    if m is None:
        # "三块五" 的 "五" 是角；"三块五分" 按分理解
        if s.endswith(_FEN):
            return Decimal(_single_digit(s[:-1])) / 100
        return Decimal(_single_digit(s)) / 10
    value = Decimal(_single_digit(s[: m.start()])) / 10
    after = s[m.end() :].removesuffix(_FEN)
    if after:
        value += Decimal(_single_digit(after)) / 100
    return value


def parse_amount(text: str) -> Decimal | None:
    """把一段金额表达解析为 Decimal；不是合法金额（含超过两位小数、非正数）返回 None。"""
    s = to_halfwidth(text).strip()
    s = _PREFIX.sub("", s)
    s = _SUFFIX.sub("", s)
    s = _THOUSANDS.sub("", s).strip()
    if not s:
        return None
    try:
        m = re.search(f"[{_YUAN}]", s)
        if m:
            yuan = _parse_yuan_part(s[: m.start()])
            value = yuan + _parse_cents(s[m.end() :])
        elif re.search(f"[{_JIAO}]", s):
            value = _parse_cents(s)
        else:
            value = _parse_yuan_part(s)
    except (_Bad, InvalidOperation, ValueError):
        return None
    # 超过两位小数（"1.234"）不是合法金额；"2000.500" 这类末尾补零的可以
    if not value.is_finite() or value <= 0 or value != value.quantize(TWO_PLACES):
        return None
    return value.quantize(TWO_PLACES)


# ---- 从一句话里找出所有金额 ----

_AMOUNT_CHARS = "零〇一壹幺二贰两俩三叁四肆五伍六陆七柒八捌九玖十拾百佰千仟万萬亿億点元块圆角毛分整"
_RUN = re.compile(
    rf"(?:[￥¥]\s*|人民币\s*|RMB\s*)?"
    rf"(?:\d+(?:,\d{{3}})*(?:\.\d+)?|(?<=\d)[kKwW](?![A-Za-z])|[{_AMOUNT_CHARS}])+",
    re.IGNORECASE,
)
# 紧跟这些字说明是日期、时间、数量，不是金额
# "杯首句遍步章篇…"是量词：古诗、文章、次数里的数字（"会须一饮三百杯"）不是金额
_NOT_AMOUNT_AFTER = re.compile(
    r"^\s*(?:个|月|日|号|年|天|周|星期|次|份|人|位|岁|小时|钟|分钟|秒|笔|张|期|名|户|层|楼|辆|台|倍"
    r"|条|项|%|％|折|下|起|些|直|样|共|定|般|边|会|切|旦|点(?![\d零一二三四五六七八九])|[-/:：.]\d"
    r"|杯|首|句|遍|步|章|篇|行|字|声|颗|集|页|段|场|幅|瓶|盒|只|支|回|轮|圈|级|度)"
)
# 冒号只在"10:30"这样的时间里排除后一个数；
# "金额：200 元""（尾号1001）：50,800.00 元"里冒号后面就是金额
_NOT_AMOUNT_BEFORE = re.compile(r"(?:第|周|星期|礼拜|尾号|[A-Za-z_\-/]|(?<!\d)\d{1,2}\s*[:：])\s*$")


_NUMERIC = frozenset("0123456789.,")


def _is_bare_cn_digit(piece: str) -> bool:
    """单个中文数字（"张三""李四"里的"三""四"）不当金额。"""
    return len(piece) == 1 and piece in _CN_NUM


@dataclass(frozen=True)
class AmountMention:
    value: Decimal
    start: int
    end: int
    text: str


def extract_amounts(text: str) -> list[AmountMention]:
    """找出文本里所有可能的金额。宁可多收（只用作来源候选），不认识的写法跳过。"""
    text = to_halfwidth(text)
    found: list[AmountMention] = []
    for m in _RUN.finditer(text):
        start, run = m.start(), m.group(0)
        if not any(c.isdigit() or c in _CN_NUM for c in run):
            continue
        if _NOT_AMOUNT_BEFORE.search(text[:start]):
            continue
        # 从最长一段往短试，取能解析的最长一段，剩下的继续找；不在阿拉伯数字中间切开
        cuts = [
            i
            for i in range(len(run) + 1)
            if i in (0, len(run)) or not (run[i - 1] in _NUMERIC and run[i] in _NUMERIC)
        ]
        ci = 0
        while ci < len(cuts) - 1:
            pos = cuts[ci]
            for cj in range(len(cuts) - 1, ci, -1):
                end = cuts[cj]
                piece = run[pos:end]
                value = parse_amount(piece)
                if value is None or _is_bare_cn_digit(piece):
                    continue
                if _NOT_AMOUNT_AFTER.match(run[end:] + text[start + len(run) :]):
                    continue
                found.append(AmountMention(value, start + pos, start + end, piece))
                ci = cj
                break
            else:
                ci += 1
    return found


# ---- 来源校验 ----


class AmountOrigin(StrEnum):
    USER = "user"
    CALC = "calc"
    TOOL = "tool"
    # 用户说过、并在确认框里确认过、存进 Aurix 本地的金额（定时转账提醒）：跨会话仍可作扣款金额
    CONFIRMED = "confirmed"


@dataclass(frozen=True)
class AmountSource:
    origin: AmountOrigin
    detail: str  # 哪一轮 / 哪个算式 / 哪个工具的哪个字段
    debit_ok: bool = True  # 能否作为扣款金额的来源：用户原话、calc 总是可以；工具返回只限交易类字段


class AmountProvenanceError(Exception):
    code = "AMOUNT_UNSOURCED"


# 扣款金额的工具来源：先查数据、再写明金额的两段式里，大模型只能从这些"交易金额"取值。
# 不能把余额、限额、可用额度、剩余额度误当成要转出去的钱（防幻觉）
DEBIT_AMOUNT_TOOLS = frozenset(
    {
        "prepare_transfer",
        "precheck_transfer_risk",
        "prepare_merchant_payment",
        "prepare_deposit",
        "prepare_wealth_subscribe",
        "reserve_create",
        "schedule_create",  # 定时转账提醒的金额，到点后会成为转账金额
    }
)
_OPERATION_VIEW_TOOLS = frozenset({"get_operation", "cancel_operation"})
_TXN_AMOUNT_PATH = ("items", "amount")
_SUMMARY_AMOUNT_PATH = ("summary", "amount")


def is_transaction_amount(tool: str, path: tuple[str, ...]) -> bool:
    """工具返回里这个位置的金额是否是交易金额（可作扣款金额来源）。"""
    if tool == "list_transactions":
        return path == _TXN_AMOUNT_PATH
    if tool in _OPERATION_VIEW_TOOLS or tool.startswith("prepare_"):
        return path == _SUMMARY_AMOUNT_PATH
    return False


# 工具返回里可作为金额来源的字段名
_MONEY_KEY = re.compile(
    r"(amount|balance|available|limit|remaining|price|fee|total|transferred_out|principal|value|cost)",
    re.IGNORECASE,
)


@dataclass
class AmountSources:
    _values: dict[Decimal, list[AmountSource]] = field(default_factory=dict)

    def _add(self, value: Decimal, src: AmountSource) -> None:
        self._values.setdefault(value.quantize(TWO_PLACES), []).append(src)

    def add_user_text(self, text: str, turn: int) -> list[AmountMention]:
        mentions = extract_amounts(text)
        for m in mentions:
            self._add(m.value, AmountSource(AmountOrigin.USER, f"turn={turn}:{m.text}"))
        return mentions

    def add_calc(self, values: Iterable[Decimal], expression: str) -> None:
        for v in values:
            self._add(v, AmountSource(AmountOrigin.CALC, expression))

    def add_confirmed(self, value: Decimal, detail: str) -> None:
        """每轮都会登记一次进行中的定时提醒金额：同一来源只记一条，快照不会越存越大。"""
        src = AmountSource(AmountOrigin.CONFIRMED, detail)
        if src not in self.sources(value):
            self._add(value, src)

    def add_tool_data(self, tool: str, data: Any) -> None:
        for path, value in _walk_money(data):
            src = AmountSource(
                AmountOrigin.TOOL, f"{tool}.{'.'.join(path)}", is_transaction_amount(tool, path)
            )
            self._add(value, src)

    # ---- 持久化 ----
    def to_payload(self) -> list[list[Any]]:
        """只存用户原话、calc 与交易金额类来源；余额、限额等工具字段不落盘，恢复后按需重查。"""
        out: list[list[Any]] = []
        for value, sources in self._values.items():
            for s in sources:
                if s.origin is AmountOrigin.TOOL and not s.debit_ok:
                    continue
                out.append([str(value), s.origin.value, s.detail, s.debit_ok])
        return out

    def load_payload(self, payload: list[list[Any]]) -> None:
        self._values = {}
        for value, origin, detail, debit_ok in payload:
            self._add(Decimal(value), AmountSource(AmountOrigin(origin), detail, bool(debit_ok)))

    def sources(self, amount: Decimal | str) -> list[AmountSource]:
        try:
            value = Decimal(str(amount)).quantize(TWO_PLACES)
        except InvalidOperation:
            return []
        return list(self._values.get(value, []))

    def check(self, amount: Decimal | str, *, debit: bool = False) -> list[AmountSource]:
        """debit=True：扣款金额，工具来源只认交易类字段（流水金额、操作摘要金额）。"""
        found = self.sources(amount)
        if debit:
            found = [s for s in found if s.debit_ok]
            if not found:
                raise AmountProvenanceError(
                    "扣款金额必须来自用户原话、calc 计算结果，或流水/操作摘要里的交易金额；"
                    "余额、限额、可用额度不能当作转出金额，请向用户确认"
                )
            return found
        if not found:
            raise AmountProvenanceError(
                "金额必须来自用户原话、calc 计算结果或工具返回；请用 calc 计算或向用户确认"
            )
        return found


def _walk_money(data: Any, path: tuple[str, ...] = ()) -> Iterable[tuple[tuple[str, ...], Decimal]]:
    """遍历工具返回里的金额字段；路径只记字典键（列表下标不计），如 ("items", "amount")。"""
    if isinstance(data, Mapping):
        for k, v in data.items():
            yield from _walk_money(v, (*path, str(k)))
    elif isinstance(data, list):
        for v in data:
            yield from _walk_money(v, path)
    elif path and _MONEY_KEY.search(path[-1]) and not isinstance(data, bool):
        if isinstance(data, int | str):
            try:
                value = Decimal(str(data))
            except InvalidOperation:
                return
            if value.is_finite() and value > 0:
                yield path, value


# ---- 份额来源（S8：理财赎回的 shares） ----

# 用户原话里的份额必须带"份"字："赎回 1000 份"。"赎回 5000 元"说的是金额，不能当份额
_SHARES_IN_TEXT = re.compile(r"(?<![\d.])(\d{1,12}(?:\.\d{1,2})?)\s*份")


class ShareProvenanceError(Exception):
    code = "SHARES_UNSOURCED"


@dataclass
class ShareSources:
    """份额的来源：用户原话里带"份"的数、工具返回里的 `shares` 字段（持仓、操作摘要）。
    calc 的结果另由 `AmountSources` 记录（"赎回一半"先 calc），校验时一并认。"""

    _values: dict[Decimal, list[str]] = field(default_factory=dict)

    def _add(self, value: Decimal, detail: str) -> None:
        self._values.setdefault(value.quantize(TWO_PLACES), []).append(detail)

    def add_user_text(self, text: str, turn: int) -> None:
        for m in _SHARES_IN_TEXT.finditer(text):
            self._add(Decimal(m.group(1)), f"turn={turn}")

    def add_tool_data(self, tool: str, data: Any) -> None:
        for value in _walk_shares(data):
            self._add(value, tool)

    def check(self, shares: Decimal | str, amounts: AmountSources) -> None:
        try:
            value = Decimal(str(shares)).quantize(TWO_PLACES)
        except InvalidOperation:
            raise ShareProvenanceError("份额格式不正确") from None
        if value in self._values:
            return
        if any(s.origin is AmountOrigin.CALC for s in amounts.sources(value)):
            return
        raise ShareProvenanceError(
            "赎回份额必须来自用户原话（如「赎回 1000 份」）、持仓里的份额或 calc 结果；"
            "用户说的是金额时先问清楚，或按净值用 calc 换算；全部赎回不填 shares"
        )


def _walk_shares(data: Any) -> Iterable[Decimal]:
    if isinstance(data, Mapping):
        for k, v in data.items():
            if k == "shares" and isinstance(v, str | int) and not isinstance(v, bool):
                m = re.match(r"^\s*(\d{1,12}(?:\.\d+)?)", str(v))
                if m:
                    yield Decimal(m.group(1))
            else:
                yield from _walk_shares(v)
    elif isinstance(data, list):
        for v in data:
            yield from _walk_shares(v)
