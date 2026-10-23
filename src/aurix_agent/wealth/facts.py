"""理财与定期的会话事实（S8）：从澜台只读接口的返回里解析，供推荐、对比、计划校验与 P7 使用。

字段以真实澜台为准（S8 联调核实）：
- 风险测评：`status`（none / valid / expired）、`level`（整数 1–5）、`label`（平衡型）、
  `max_product_risk`（能买的最高风险等级）、`valid_until`；
- 理财产品：`risk_level`（整数）与 `risk_label`（"R3"）、`kind_text`、`nav`、`min_amount`、
  `redeem_days`、`suitability`（match / mismatch / forbidden / unassessed）；
- 定期产品：`annual_rate`、`early_withdraw_rate` 是带百分号的字符串（"1.55%"），`min_amount`、
  `status`（on_sale）；
- 理财持仓：`product`（产品名）、`shares`、`market_value`、`cost`、`pnl`、`pnl_pct`、`status`；
- 定期持有：`product`、`principal`、`maturity_date`、`expected_interest_at_maturity`、
  `early_withdraw_interest_now`、`early_withdraw_loss`、`status`（holding）。

解析从宽：缺字段、写法不同（风险等级写成 "R3"）都尽量读出，读不出的记为 None，由使用方决定怎么办
（校验时读不出就按未知处理，不放宽）。
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

PROFILE_VALID = "valid"
SUITABILITY_LABELS: Mapping[str, str] = {
    "match": "适合",
    "mismatch": "高于风险承受能力一级（需要短信验证并确认不匹配风险）",
    "forbidden": "超出风险承受能力两级及以上（银行不允许购买）",
    "unassessed": "未完成风险测评（需要先测评）",
}
_RISK = re.compile(r"^R?([1-5])$", re.IGNORECASE)


def to_decimal(value: Any) -> Decimal | None:
    """金额、净值、份额、带百分号的利率（"1.55%" → 1.55）。"""
    if isinstance(value, bool) or value is None:
        return None
    text = str(value).strip().rstrip("%").replace(",", "")
    try:
        d = Decimal(text)
    except InvalidOperation:
        return None
    return d if d.is_finite() else None


def risk_level(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value if 1 <= value <= 5 else None
    m = _RISK.match(str(value or "").strip())
    return int(m.group(1)) if m else None


def _str(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _date(value: Any) -> date | None:
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def _items(data: Any) -> list[Mapping[str, Any]]:
    raw = data.get("items") if isinstance(data, Mapping) else data
    return [x for x in raw if isinstance(x, Mapping)] if isinstance(raw, list) else []


@dataclass(frozen=True)
class RiskProfile:
    status: str
    level: int | None = None
    label: str | None = None
    max_product_risk: int | None = None
    valid_until: str | None = None

    @property
    def valid(self) -> bool:
        return self.status == PROFILE_VALID

    @property
    def cap(self) -> int | None:
        """能买的最高风险等级：澜台给了 `max_product_risk` 就用它，否则等于测评等级。"""
        return self.max_product_risk or self.level

    def describe(self) -> str:
        if not self.valid:
            return {"expired": "风险测评已过期", "none": "还没有做风险测评"}.get(
                self.status, "风险测评无效"
            )
        level = f"R{self.level}" if self.level else ""
        return f"{self.label or ''}（{level}）" if self.label else level

    @staticmethod
    def parse(data: Any) -> RiskProfile | None:
        if not isinstance(data, Mapping) or not isinstance(data.get("status"), str):
            return None
        return RiskProfile(
            status=data["status"],
            level=risk_level(data.get("level")),
            label=_str(data.get("label")),
            max_product_risk=risk_level(data.get("max_product_risk")),
            valid_until=_str(data.get("valid_until")),
        )


@dataclass(frozen=True)
class WealthProduct:
    id: str
    name: str
    risk: int | None
    kind: str | None
    nav: Decimal | None
    min_amount: Decimal | None
    redeem_days: int | None
    suitability: str | None
    description: str | None = None

    @property
    def risk_label(self) -> str:
        return f"R{self.risk}" if self.risk else "风险等级未知"

    @staticmethod
    def parse(row: Mapping[str, Any]) -> WealthProduct | None:
        pid = row.get("id")
        if not isinstance(pid, str):
            return None
        days = row.get("redeem_days")
        return WealthProduct(
            id=pid,
            name=_str(row.get("name")) or pid,
            risk=risk_level(row.get("risk_level")) or risk_level(row.get("risk_label")),
            kind=_str(row.get("kind_text")) or _str(row.get("kind")),
            nav=to_decimal(row.get("nav")),
            min_amount=to_decimal(row.get("min_amount")),
            redeem_days=days if isinstance(days, int) and not isinstance(days, bool) else None,
            suitability=_str(row.get("suitability")),
            description=_str(row.get("description")),
        )


@dataclass(frozen=True)
class DepositProduct:
    id: str
    name: str
    term_months: int | None
    annual_rate: Decimal | None  # 百分数，1.55 表示 1.55%
    min_amount: Decimal | None
    max_amount: Decimal | None
    early_withdraw_rate: Decimal | None
    on_sale: bool

    @staticmethod
    def parse(row: Mapping[str, Any]) -> DepositProduct | None:
        pid = row.get("id")
        if not isinstance(pid, str):
            return None
        term = row.get("term_months")
        status = row.get("status")
        return DepositProduct(
            id=pid,
            name=_str(row.get("name")) or pid,
            term_months=term if isinstance(term, int) and not isinstance(term, bool) else None,
            annual_rate=to_decimal(row.get("annual_rate")),
            min_amount=to_decimal(row.get("min_amount")),
            max_amount=to_decimal(row.get("max_amount")),
            early_withdraw_rate=to_decimal(row.get("early_withdraw_rate")),
            on_sale=status is None or status == "on_sale",
        )


@dataclass(frozen=True)
class WealthHolding:
    id: str
    product_id: str | None
    product: str | None  # 产品名，澜台操作摘要里的 product 与它一致
    account_id: str | None
    shares: Decimal | None
    nav: Decimal | None
    market_value: Decimal | None
    cost: Decimal | None
    pnl: Decimal | None
    pnl_pct: str | None
    active: bool

    @staticmethod
    def parse(row: Mapping[str, Any]) -> WealthHolding | None:
        hid = row.get("id")
        if not isinstance(hid, str):
            return None
        status = row.get("status")
        return WealthHolding(
            id=hid,
            product_id=_str(row.get("product_id")),
            product=_str(row.get("product")),
            account_id=_str(row.get("account_id")),
            shares=to_decimal(row.get("shares")),
            nav=to_decimal(row.get("nav")),
            market_value=to_decimal(row.get("market_value")),
            cost=to_decimal(row.get("cost")),
            pnl=to_decimal(row.get("pnl")),
            pnl_pct=_str(row.get("pnl_pct")),
            active=status is None or status == "active",
        )


@dataclass(frozen=True)
class DepositHolding:
    id: str
    product: str | None
    account_id: str | None
    principal: Decimal | None
    start_date: date | None
    maturity_date: date | None
    interest_at_maturity: Decimal | None
    early_interest_now: Decimal | None
    early_withdraw_loss: Decimal | None
    active: bool

    @staticmethod
    def parse(row: Mapping[str, Any]) -> DepositHolding | None:
        hid = row.get("id")
        if not isinstance(hid, str):
            return None
        status = row.get("status")
        return DepositHolding(
            id=hid,
            product=_str(row.get("product")),
            account_id=_str(row.get("account_id")),
            principal=to_decimal(row.get("principal")),
            start_date=_date(row.get("start_date")),
            maturity_date=_date(row.get("maturity_date")),
            interest_at_maturity=to_decimal(row.get("expected_interest_at_maturity")),
            early_interest_now=to_decimal(row.get("early_withdraw_interest_now")),
            early_withdraw_loss=to_decimal(row.get("early_withdraw_loss")),
            active=status is None or status == "holding",
        )


@dataclass
class WealthFacts:
    """本会话最近一次看到的测评、产品、持仓。计划校验前会重新查询，这里只是最新快照。"""

    profile: RiskProfile | None = None
    products: dict[str, WealthProduct] = field(default_factory=dict)
    deposit_products: dict[str, DepositProduct] = field(default_factory=dict)
    holdings: dict[str, WealthHolding] = field(default_factory=dict)
    deposit_holdings: dict[str, DepositHolding] = field(default_factory=dict)
    # 产品 / 持仓 ID → 产品名（P7 比对用，随会话快照落盘；不含金额）
    names: dict[str, str] = field(default_factory=dict)
    # 本会话最近一次查到测评的银行时间：之后又发出"测评已更新"提醒，说明之前的结论过时了
    profile_seen_at: datetime | None = None

    def observe(self, tool: str, data: Any) -> None:
        if tool == "get_risk_profile":
            self.profile = RiskProfile.parse(data)
        elif tool == "list_wealth_products":
            self.products = {p.id: p for r in _items(data) if (p := WealthProduct.parse(r))}
            self.names.update({p.id: p.name for p in self.products.values()})
        elif tool == "list_deposit_products":
            self.deposit_products = {
                d.id: d for r in _items(data) if (d := DepositProduct.parse(r))
            }
            self.names.update({d.id: d.name for d in self.deposit_products.values()})
        elif tool == "list_wealth_holdings":
            self.holdings = {h.id: h for r in _items(data) if (h := WealthHolding.parse(r))}
            self.names.update({h.id: h.product for h in self.holdings.values() if h.product})
        elif tool == "list_deposit_holdings":
            self.deposit_holdings = {
                dh.id: dh for r in _items(data) if (dh := DepositHolding.parse(r))
            }
            self.names.update(
                {dh.id: dh.product for dh in self.deposit_holdings.values() if dh.product}
            )
