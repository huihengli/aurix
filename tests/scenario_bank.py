"""S6 场景回归用的假澜台：在 `FakeLantaiV1` 上补 `acc_001` 近 14 个月的历史流水（接口文档 §10）。

每月：工资、房租与信用卡还款代扣、三个会员订阅、生活缴费、超市、餐饮、出行，每季度给李四转一笔；
另有两笔异常：2026-06-18 一笔大额消费、2026-08-03 凌晨一笔境外消费。金额按月份和序号确定地生成，
可重复；用例需要合计时从 `bank.transactions` 现算，不写死。历史只到上个月底，不影响日累计。
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from fake_lantai_v1 import FakeLantaiV1

HISTORY_MONTHS = [(2025, m) for m in range(9, 13)] + [(2026, m) for m in range(1, 10)]
BIG_PURCHASE_ID = "txn_big01"
NIGHT_OVERSEAS_ID = "txn_night01"


def _amount(base: str, step: int) -> str:
    return f"{Decimal(base) + Decimal(step % 97) + Decimal(step % 7) / 10:.2f}"


def history_rows(txn: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []

    def add(
        tid: str,
        at: str,
        direction: str,
        amount: str,
        cat: str | None,
        memo: str,
        counterparty: str,
        category: str = "other",
    ) -> None:
        out.append(
            txn(tid, at, direction, amount, cat, memo, counterparty=counterparty, category=category)
        )

    for idx, (y, m) in enumerate(HISTORY_MONTHS):
        ym = f"{y}-{m:02d}"
        k = f"{y % 100:02d}{m:02d}"
        add(
            f"txn_h{k}01",
            f"{ym}-01T08:00:00+01:00",
            "out",
            "3500.00",
            "居住",
            "房租",
            "房东",
            "autopay",
        )
        add(
            f"txn_h{k}02",
            f"{ym}-10T09:00:00+01:00",
            "in",
            "15000.00",
            "收入",
            "工资",
            "澜台科技有限公司",
            "salary",
        )
        add(
            f"txn_h{k}03",
            f"{ym}-15T10:00:00+01:00",
            "out",
            _amount("180", idx * 11),
            "生活缴费",
            "电费燃气",
            "澜城公用事业",
        )
        add(
            f"txn_h{k}04",
            f"{ym}-18T06:00:00+01:00",
            "out",
            "9.00",
            "订阅",
            "会员自动续费",
            "澜云盘",
            "autopay",
        )
        add(
            f"txn_h{k}05",
            f"{ym}-20T06:00:00+01:00",
            "out",
            "25.00",
            "订阅",
            "会员自动续费",
            "澜视频会员",
            "autopay",
        )
        add(
            f"txn_h{k}06",
            f"{ym}-25T08:00:00+01:00",
            "out",
            "2000.00",
            "还款",
            "信用卡还款",
            "信用卡中心",
            "autopay",
        )
        add(
            f"txn_h{k}07",
            f"{ym}-28T06:00:00+01:00",
            "out",
            "15.00",
            "订阅",
            "会员自动续费",
            "澜音乐",
            "autopay",
        )
        for w, day in enumerate((3, 10, 17, 24)):
            add(
                f"txn_h{k}1{w}",
                f"{ym}-{day:02d}T18:30:00+01:00",
                "out",
                _amount("120", idx * 13 + w * 5),
                "购物",
                "超市",
                "澜选超市",
            )
        for w, day in enumerate((5, 9, 13, 19, 22, 27)):
            add(
                f"txn_h{k}2{w}",
                f"{ym}-{day:02d}T12:10:00+01:00",
                "out",
                _amount("38", idx * 7 + w * 3),
                "餐饮",
                "午餐",
                "澜小馆",
            )
        for w, day in enumerate((8, 21)):
            add(
                f"txn_h{k}3{w}",
                f"{ym}-{day:02d}T21:40:00+01:00",
                "out",
                _amount("26", idx * 5 + w),
                "交通",
                "打车",
                "澜行出行",
            )
        if idx % 3 == 0:
            add(
                f"txn_h{k}40",
                f"{ym}-12T20:00:00+01:00",
                "out",
                "500.00",
                None,  # 真实澜台：转账没有商户品类
                "生活费",
                "李四",
                "transfer",
            )
    add(
        BIG_PURCHASE_ID,
        "2026-06-18T14:20:00+01:00",
        "out",
        "12888.00",
        "购物",
        "笔记本电脑",
        "澜选数码旗舰店",
    )
    add(
        NIGHT_OVERSEAS_ID,
        "2026-08-03T02:47:00+01:00",
        "out",
        "3200.00",
        "购物",
        "境外消费",
        "GLOBAL GIFTS LTD",
    )
    return out


@dataclass
class ScenarioLantai(FakeLantaiV1):
    def __post_init__(self) -> None:
        super().__post_init__()
        self.transactions = history_rows(self._txn) + self.transactions

    def add_payee(self, pid: str, name: str, account_no: str, *, ever_paid: bool = True) -> None:
        """测试脚本造数据（如重名收款人）：相当于用户之前在银行里保存过。"""
        self.payees[pid] = {
            "id": pid,
            "name": name,
            "alias": None,
            "account_no_masked": f"****{account_no[-4:]}",
            "bank_code": "OTHER",
            "bank_name": "他行",
            "ever_paid": ever_paid,
        }
        self.payee_accounts[pid] = account_no
