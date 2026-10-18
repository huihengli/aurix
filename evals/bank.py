"""评测用的假澜台：在 S5 的 `FakeLantaiV1` 上补齐查询数据，贴近澜台演示数据（接口文档 §10）。

候选模型会自由选择查询工具，查不到（`NOT_FOUND`）会把评测结果带偏，所以定期、理财、代扣、
风险测评、按手机号查收款人这些只读接口都要有数据。写操作仍只有转账、商户支付、冻结卡片
真正落地；其它 prepare 返回 `NOT_FOUND`——评测的边界是"计划是否通过校验"，不看执行结果。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import httpx

from fake_lantai import FakeOp, _ok
from fake_lantai_v1 import NEW_PAYEE_ACCOUNT, FakeLantaiV1

# 澜台行内手机号收款人（resolve 只返回脱敏户名，转账仍要用户说完整户名）
PHONE_PAYEES = {"13600000003": "*三", "13700000004": "*四"}
# 按手机号转账：13600000003 就是新收款人演示账号的户主张三
PHONE_ACCOUNTS = {"13600000003": NEW_PAYEE_ACCOUNT}


def _merchants() -> dict[str, dict[str, Any]]:
    rows = [
        ("mch_flower", "澜花坊", "礼品"),
        ("mch_cake", "甜时光蛋糕", "餐饮"),
        ("mch_video", "澜视频会员", "会员"),
        ("mch_mart", "澜选超市", "超市"),
        ("mch_global", "境外礼品商城", "境外"),
    ]
    return {m: {"id": m, "name": n, "category": c} for m, n, c in rows}


def _mandates() -> list[dict[str, Any]]:
    rows = [
        ("apy_001", "房东", "房租", "3500.00", "2026-11-01"),
        ("apy_002", "信用卡中心", "信用卡还款", "2000.00", "2026-10-25"),
        ("apy_003", "澜视频会员", "会员", "25.00", "2026-10-20"),
        ("apy_004", "澜云盘", "会员", "9.00", "2026-10-18"),
        ("apy_005", "澜音乐", "会员", "15.00", "2026-10-28"),
    ]
    return [
        {
            "id": i,
            "merchant": m,
            "category": c,
            "amount": a,
            "cycle": "monthly",
            "next_charge_date": d,
            "account_id": "acc_001",
            "status": "active",
        }
        for i, m, c, a, d in rows
    ]


def _deposit_products() -> list[dict[str, Any]]:
    rows = [("prd_3m", 3, "1.25"), ("prd_6m", 6, "1.45"), ("prd_12m", 12, "1.65")]
    rows.append(("prd_36m", 36, "2.15"))
    return [
        {
            "id": i,
            "name": f"{m}个月定期",
            "term_months": m,
            "annual_rate": r,
            "min_amount": "50.00",
            "early_withdraw_rate": "0.20",
        }
        for i, m, r in rows
    ]


def _wealth_products() -> list[dict[str, Any]]:
    rows = [
        ("wp_money", "澜台天天宝", "R1", "match"),
        ("wp_bond", "稳健债券精选", "R2", "match"),
        ("wp_mix", "平衡混合一号", "R3", "match"),
        ("wp_growth", "成长优选", "R4", "mismatch"),
        ("wp_tech", "科技先锋", "R5", "forbidden"),
    ]
    return [
        {
            "id": i,
            "name": n,
            "risk_level": r,
            "nav": "1.0000",
            "min_amount": "1000.00",
            "suitability": s,
        }
        for i, n, r, s in rows
    ]


def _real_month(txn: Any) -> list[dict[str, Any]]:
    """本月（10-01 至 10-11）贴近真实澜台的流水：金额过千（回复会写千分位）、转账给多人、
    四笔 0.01 的转账没有类别（真实数据里就是这样）、一笔理财申购。

    S5a 原来的流水金额都不过千、对象少，真实端到端里才暴露的数字溯源误判（千分位逗号被当成分句、
    跨对象的类别小计、分两步算的合计）在评测里一直测不到。都不放在今天（10-12），不影响日累计。
    """
    rows: list[tuple[str, str, str, str, str, str]] = [
        ("txn_m01", "10-01T20:10", "207.18", "娱乐", "电影票", "电影院"),
        ("txn_m02", "10-02T23:40", "3200.00", "购物", "境外消费", "GLOBAL GIFTS LTD"),
        ("txn_m03", "10-03T19:30", "294.18", "娱乐", "电影票", "电影院"),
        ("txn_m04", "10-06T09:00", "15.00", "订阅", "会员自动续费", "澜音乐"),
        ("txn_m05", "10-08T14:00", "1000.00", "转账", "还款", "张山"),
        ("txn_m06", "10-09T10:00", "1500.00", "转账", "生活费", "李四"),
        ("txn_m07", "10-09T10:05", "200.00", "转账", "", "李四"),
        ("txn_m08", "10-11T09:30", "10000.00", "理财", "理财申购", "均衡混合基金B"),
    ]
    out = [
        txn(i, f"2026-{at}:00+01:00", "out", amount, cat, memo, counterparty=cp)
        for i, at, amount, cat, memo, cp in rows
    ]
    for n in range(4):
        tiny = txn(
            f"txn_m1{n}", "2026-10-10T08:00:00+01:00", "out", "0.01", "", "", counterparty="李四"
        )
        tiny["merchant_category"] = None
        tiny["category"] = "transfer"
        out.append(tiny)
    return out


@dataclass
class EvalLantai(FakeLantaiV1):
    merchants: dict[str, dict[str, Any]] = field(default_factory=_merchants)
    mandates: list[dict[str, Any]] = field(default_factory=_mandates)

    def __post_init__(self) -> None:
        super().__post_init__()
        # 上个月给李四的一笔转账（"把上个月那笔再转一次"）
        self.transactions.insert(
            0,
            self._txn(
                "txn_s0",
                "2026-09-15T19:30:00+01:00",
                "out",
                "666.00",
                "转账",
                "房租分摊",
                counterparty="李四",
                category="transfer",
            ),
        )
        self.transactions += _real_month(self._txn)

    def _prepare_transfer(self, body: dict[str, Any]) -> tuple[httpx.Response, FakeOp | None]:
        phone = body.get("payee_phone")
        if phone and not body.get("payee_account_no"):
            body = {**body, "payee_account_no": PHONE_ACCOUNTS.get(phone, "")}
        return super()._prepare_transfer(body)

    def _route(
        self, method: str, sub: str, q: dict[str, str], body: dict[str, Any], headers: Any
    ) -> httpx.Response:
        if method == "GET":
            data = self._extra(sub, q)
            if data is not None:
                return _ok(data)
        return super()._route(method, sub, q, body, headers)

    def _extra(self, sub: str, q: dict[str, str]) -> Any:
        if sub == "/payees/resolve":
            masked = PHONE_PAYEES.get(q.get("phone", ""))
            return {"found": masked is not None, "name_masked": masked, "bank_name": "澜台"}
        if sub == "/mandates":
            status = q.get("status")
            return [m for m in self.mandates if status is None or m["status"] == status]
        if sub == "/deposit/products":
            return _deposit_products()
        if sub == "/deposit/holdings":
            return [
                {
                    "id": "hld_001",
                    "product_id": "prd_12m",
                    "account_id": "acc_002",
                    "principal": "20000.00",
                    "start_date": "2026-08-20",
                    "maturity_date": "2027-08-20",
                    "interest_at_maturity": "330.00",
                    "early_withdraw_interest": "6.00",
                }
            ]
        if sub == "/risk-profile":
            return {"level": "R3", "status": "valid", "expires_at": "2027-06-30"}
        if sub == "/risk-profile/questionnaire":
            return {"questions": [{"id": "q1", "text": "您的投资经验有多少年？"}]}
        if sub == "/wealth/products":
            return _wealth_products()
        if sub == "/wealth/holdings":
            return [
                {
                    "id": "wh_001",
                    "product_id": "wp_bond",
                    "account_id": "acc_001",
                    "shares": "5000.00",
                    "nav": "1.0230",
                    "market_value": "5115.00",
                    "cost": "5000.00",
                    "profit": "115.00",
                }
            ]
        return None
