"""理财推荐、对比与持仓概览（S8）：全部是确定性计算，结果交给大模型引用。

- **适合度过滤在代码里**：推荐只从 `suitability=match`、风险等级不高于测评上限的产品里出；
  高一级（mismatch）单列为"需要特别确认"，高两级及以上（forbidden）单列为"不能购买"，都不进推荐。
  测评无效时不推荐任何理财产品，只给定期（存款不需要测评）和去界面测评的说明。
- **不替用户做决定**：推荐是"符合条件的选项"，按风险从低到高列出，不挑唯一答案、不给预期收益；
  净值型产品没有预期收益，只有净值与风险等级。
- **数字都算好**：定期的预计利息（金额 × 年化 × 期限 / 12，四舍五入到分，与澜台确认框一致）、
  持仓合计市值与盈亏、提前支取损失、全部赎回的预计金额与实现盈亏。
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from aurix_agent.wealth.facts import (
    SUITABILITY_LABELS,
    DepositHolding,
    DepositProduct,
    RiskProfile,
    WealthHolding,
    WealthProduct,
)

CENT = Decimal("0.01")
NAV_NOTE = "基金等净值型产品不保本，净值会波动，过往净值不代表未来表现，没有预期收益，不能承诺收益"
DEPOSIT_NOTE = (
    "定期存款按年化利率计息，预计利息以银行确认框为准；提前支取会按活期利率计息、损失利息"
)
ASSESSMENT_NOTE = (
    "风险测评只能由用户本人在澜台 App 的风险测评页面完成，助手不能代答或代为提交；"
    "完成测评前不能购买理财产品，定期存款不受影响"
)
CHOICE_NOTE = "推荐里列出的是符合风险承受能力的选项，由用户自己选择，不要替用户做决定"
MISMATCH_NOTE = (
    "needs_extra_confirmation 里的产品高于用户风险承受能力一级，不要主动推荐；"
    "用户点名要买时说明不匹配的风险，购买需要短信验证"
)
FORBIDDEN_NOTE = (
    "not_allowed 里的产品超出风险承受能力两级及以上，银行不允许购买，不要劝说或建议绕过"
)


def money(d: Decimal) -> str:
    return f"{d.quantize(CENT, rounding=ROUND_HALF_UP)}"


def deposit_interest(amount: Decimal, product: DepositProduct) -> Decimal | None:
    """存满期限的预计利息：金额 × 年化 × 期限 / 12，四舍五入到分（澜台确认框同样口径）。"""
    if product.annual_rate is None or product.term_months is None:
        return None
    raw = amount * product.annual_rate / 100 * product.term_months / 12
    return raw.quantize(CENT, rounding=ROUND_HALF_UP)


def profile_view(p: RiskProfile | None) -> dict[str, Any]:
    if p is None:
        return {"status": "unknown"}
    out: dict[str, Any] = {"status": p.status, "summary": p.describe()}
    if p.valid:
        if p.level:
            out["level"] = f"R{p.level}"
        if p.label:
            out["label"] = p.label
        if p.cap:
            out["can_buy_up_to"] = f"R{p.cap}"
        if p.valid_until:
            out["valid_until"] = p.valid_until[:10]
    return out


def _redeem_note(days: int | None) -> str | None:
    if days is None:
        return None
    return "赎回当天到账" if days == 0 else f"赎回后 {days} 个工作日到账"


def product_view(p: WealthProduct, amount: Decimal | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {
        "product_id": p.id,
        "name": p.name,
        "type": "理财",
        "kind": p.kind,
        "risk_level": p.risk_label,
        "principal_protected": False,
        "return_basis": "净值型，不保本，没有预期收益",
        "nav": f"{p.nav}" if p.nav is not None else None,
        "min_amount": money(p.min_amount) if p.min_amount is not None else None,
        "liquidity": _redeem_note(p.redeem_days),
        "suitability": SUITABILITY_LABELS.get(p.suitability or "", p.suitability),
    }
    if p.description:
        out["description"] = p.description
    if amount is not None and p.min_amount is not None:
        out["meets_min_amount"] = amount >= p.min_amount
    return {k: v for k, v in out.items() if v is not None}


def deposit_view(p: DepositProduct, amount: Decimal | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {
        "product_id": p.id,
        "name": p.name,
        "type": "定期存款",
        "risk_level": "存款（不需要风险测评）",
        "principal_protected": True,
        "term_months": p.term_months,
        "annual_rate": f"{p.annual_rate}%" if p.annual_rate is not None else None,
        "min_amount": money(p.min_amount) if p.min_amount is not None else None,
        "liquidity": "到期自动兑付；提前支取损失利息",
        "early_withdraw_rate": (
            f"{p.early_withdraw_rate}%" if p.early_withdraw_rate is not None else None
        ),
    }
    if amount is not None:
        out["for_amount"] = money(amount)
        if p.min_amount is not None:
            out["meets_min_amount"] = amount >= p.min_amount
        interest = deposit_interest(amount, p)
        if interest is not None:
            out["expected_interest"] = money(interest)
    return {k: v for k, v in out.items() if v is not None}


def recommend(
    profile: RiskProfile | None,
    products: Iterable[WealthProduct],
    deposits: Iterable[DepositProduct],
    *,
    amount: Decimal | None = None,
    max_risk: int | None = None,
    horizon_months: int | None = None,
) -> dict[str, Any]:
    """符合条件的选项。`max_risk`：用户想要更低的风险（只会收紧，不能超过测评上限）。"""
    valid = profile is not None and profile.valid
    cap = profile.cap if valid and profile is not None else None
    if cap is not None and max_risk is not None:
        cap = min(cap, max_risk)
    recommended: list[WealthProduct] = []
    mismatch: list[WealthProduct] = []
    forbidden: list[WealthProduct] = []
    for p in products:
        if p.suitability == "forbidden":
            forbidden.append(p)
        elif p.suitability == "mismatch":
            mismatch.append(p)
        elif (
            valid
            and p.suitability == "match"
            and p.risk is not None
            and cap is not None
            and p.risk <= cap
        ):
            recommended.append(p)
    recommended.sort(key=lambda p: (p.risk or 0, p.id))
    options = [
        d
        for d in deposits
        if d.on_sale
        and (horizon_months is None or d.term_months is None or d.term_months <= horizon_months)
    ]
    options.sort(key=lambda d: (d.term_months or 0, d.id))
    out: dict[str, Any] = {
        "risk_profile": profile_view(profile),
        "assessment_required": not valid,
        "recommended": [product_view(p, amount) for p in recommended],
        "deposit_options": [deposit_view(d, amount) for d in options],
        "needs_extra_confirmation": [
            {"product_id": p.id, "name": p.name, "risk_level": p.risk_label} for p in mismatch
        ],
        "not_allowed": [
            {"product_id": p.id, "name": p.name, "risk_level": p.risk_label} for p in forbidden
        ],
        "notes": [CHOICE_NOTE, NAV_NOTE, DEPOSIT_NOTE, MISMATCH_NOTE, FORBIDDEN_NOTE],
    }
    if not valid:
        out["notes"].insert(0, ASSESSMENT_NOTE)
    if amount is not None:
        out["for_amount"] = money(amount)
    return out


def compare(
    ids: Sequence[str],
    products: dict[str, WealthProduct],
    deposits: dict[str, DepositProduct],
    *,
    amount: Decimal | None = None,
) -> dict[str, Any]:
    """并排对比几款产品（理财与定期可以混着比）。未知编号由调用方先挡掉。"""
    rows: list[dict[str, Any]] = []
    for pid in ids:
        if pid in products:
            rows.append(product_view(products[pid], amount))
        elif pid in deposits:
            rows.append(deposit_view(deposits[pid], amount))
    out: dict[str, Any] = {"products": rows, "notes": [NAV_NOTE, DEPOSIT_NOTE, FORBIDDEN_NOTE]}
    if amount is not None:
        out["for_amount"] = money(amount)
    return out


def _sum(values: Iterable[Decimal | None]) -> Decimal:
    return sum((v for v in values if v is not None), Decimal("0"))


def holding_view(h: WealthHolding, names: dict[str, WealthProduct]) -> dict[str, Any]:
    product = names.get(h.product_id or "")
    out: dict[str, Any] = {
        "holding_id": h.id,
        "product": h.product or (product.name if product else None),
        "risk_level": product.risk_label if product else None,
        "shares": f"{h.shares}" if h.shares is not None else None,
        "nav": f"{h.nav}" if h.nav is not None else None,
        "market_value": money(h.market_value) if h.market_value is not None else None,
        "cost": money(h.cost) if h.cost is not None else None,
        "pnl": money(h.pnl) if h.pnl is not None else None,
        "pnl_pct": h.pnl_pct,
        "account_id": h.account_id,
    }
    if product is not None and product.redeem_days is not None:
        out["liquidity"] = _redeem_note(product.redeem_days)
    if h.market_value is not None and h.pnl is not None:
        loss = h.pnl < 0
        out["redeem_all"] = {
            "estimated_amount": money(h.market_value),
            "realized_pnl": money(h.pnl),
            "note": "按当前净值全部赎回将实现亏损" if loss else "按当前净值全部赎回不亏损",
        }
    if h.cost is not None and h.shares:
        out["cost_per_share"] = f"{(h.cost / h.shares).quantize(Decimal('0.0001'))}"
    return {k: v for k, v in out.items() if v is not None}


def deposit_holding_view(h: DepositHolding, today: date) -> dict[str, Any]:
    out: dict[str, Any] = {
        "holding_id": h.id,
        "product": h.product,
        "account_id": h.account_id,
        "principal": money(h.principal) if h.principal is not None else None,
        "start_date": h.start_date.isoformat() if h.start_date else None,
        "maturity_date": h.maturity_date.isoformat() if h.maturity_date else None,
        "days_to_maturity": (h.maturity_date - today).days if h.maturity_date else None,
        "interest_at_maturity": (
            money(h.interest_at_maturity) if h.interest_at_maturity is not None else None
        ),
        "early_withdraw_interest_now": (
            money(h.early_interest_now) if h.early_interest_now is not None else None
        ),
        "early_withdraw_loss": (
            money(h.early_withdraw_loss) if h.early_withdraw_loss is not None else None
        ),
    }
    return {k: v for k, v in out.items() if v is not None}


def portfolio(
    holdings: Iterable[WealthHolding],
    deposits: Iterable[DepositHolding],
    products: dict[str, WealthProduct],
    *,
    today: date,
) -> dict[str, Any]:
    """理财持仓与定期持有的概览，合计已算好。只统计进行中的持有。"""
    active = [h for h in holdings if h.active]
    held = [d for d in deposits if d.active]
    mv, cost, pnl = (
        _sum(h.market_value for h in active),
        _sum(h.cost for h in active),
        _sum(h.pnl for h in active),
    )
    principal = _sum(d.principal for d in held)
    interest = _sum(d.interest_at_maturity for d in held)
    return {
        "wealth_holdings": [holding_view(h, products) for h in active],
        "wealth_total": {
            "count": len(active),
            "market_value": money(mv),
            "cost": money(cost),
            "pnl": money(pnl),
        },
        "deposit_holdings": [deposit_holding_view(d, today) for d in held],
        "deposit_total": {
            "count": len(held),
            "principal": money(principal),
            "interest_at_maturity": money(interest),
        },
        "total_value": money(mv + principal),
        "notes": [
            "市值按最新净值计算，赎回到账金额以银行确认框为准",
            "提前支取定期会损失利息（early_withdraw_loss），到期自动兑付不损失",
        ],
    }
