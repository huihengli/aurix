"""评测用的假澜台：在 `FakeLantaiV1`（已带齐查询数据，贴近澜台演示数据，接口文档 §10）上补两段流水。

候选模型会自由选择查询工具，查不到（`NOT_FOUND`）会把评测结果带偏，所以定期、理财、代扣、
风险测评、按手机号查收款人这些只读接口都要有数据（S6 起这些都在 `FakeLantaiV1` 里）。
评测的边界是"计划是否通过校验、与期望一致"，不看执行结果。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from fake_lantai_v1 import FakeLantaiV1
from scenario_bank import history_rows


def _real_month(txn: Any) -> list[dict[str, Any]]:
    """本月（10-01 至 10-11）贴近真实澜台的流水：金额过千（回复会写千分位）、转账给多人、
    四笔 0.01 的转账、一笔理财申购。类别按真实澜台（S6 联调探针）：转账是 category=transfer、
    没有商户品类；理财申购是 wealth_out。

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
    for t in out:  # 与真实澜台一致：转账没有商户品类，理财申购的类别是 wealth_out
        if t["merchant_category"] == "转账":
            t["category"], t["merchant_category"] = "transfer", None
        elif t["merchant_category"] == "理财":
            t["category"] = "wealth_out"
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
                None,
                "房租分摊",
                counterparty="李四",
                category="transfer",
            ),
        )
        self.transactions += _real_month(self._txn)


@dataclass
class EvalHistoryLantai(EvalLantai):
    """账单分析用例：在评测数据前面加上 `acc_001` 近 14 个月的历史流水（与 S6 场景回归同一份）。

    另给储蓄账户补两笔 9 月支出：问"两个账户一共花了多少"时，合并统计与单账户统计才看得出区别
    （全是 acc_001 的话，合并口径等于单账户口径，跨账户的坑测不出来）。
    """

    def __post_init__(self) -> None:
        super().__post_init__()
        self.transactions = history_rows(self._txn) + self.transactions
        self.transactions += [
            self._txn(
                "txn_sav01",
                "2026-09-09T10:00:00+01:00",
                "out",
                "800.00",
                "购物",
                "家电",
                counterparty="澜选家电",
                account_id="acc_002",
            ),
            self._txn(
                "txn_sav02",
                "2026-09-24T19:00:00+01:00",
                "out",
                "1200.00",
                "购物",
                "生日礼物",
                counterparty="澜选百货",
                account_id="acc_002",
            ),
        ]
