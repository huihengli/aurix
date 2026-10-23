"""S7 对本地澜台的联调（只读，不改数据）：提醒引擎依赖的几处接口格式。

接口文档没有写死的两处在这里核实：
- 代扣协议"下次扣款日"的字段名（已核实为 `next_debit_date`；旧演示数据的 `next_charge_date` 仍兼容，
  `analysis.subscriptions.mandate_date` 两种都认）；
- 事件流首次接入时的起点（返回里有没有 `latest_id`，没有就翻到最后一页取 `next_after_id`）。
另外用真实数据跑一遍订阅识别与提醒引擎的首轮：引擎只发 GET。加 `-rP` 可以看到打印内容：
    LANTAI_IT=1 .venv/Scripts/python -m pytest tests/integration/test_s7_live.py -rP
"""

from __future__ import annotations

from datetime import datetime, timedelta

import httpx
from test_lantai_v1_live import call

from aurix_agent.analysis.cache import TxnCache
from aurix_agent.analysis.subscriptions import mandate_date
from aurix_agent.analysis.tools import BillAnalyst
from aurix_agent.audit import AuditLog
from aurix_agent.bank import BankClient
from aurix_agent.memory import MemoryStore
from aurix_agent.reserve import ReservationLedger
from aurix_agent.triggers import TriggerStore
from aurix_agent.triggers.engine import TriggerEngine
from aurix_common.clock import FixedClock
from aurix_common.config import RuntimeSettings


async def test_mandates_have_a_next_debit_date(bank: BankClient) -> None:
    mandates = await call(bank, "list_mandates", {"status": "active"})
    print("代扣协议字段：", sorted(mandates[0]) if mandates else [])
    assert mandates, "种子数据应有代扣协议"
    assert all(mandate_date(m) is not None for m in mandates), mandates


async def test_subscriptions_on_real_data(bank: BankClient) -> None:
    now = datetime.fromisoformat((await call(bank, "get_bank_time"))["now"])

    async def fetch(args: dict[str, object]) -> object:
        return await call(bank, "list_transactions", args)

    async def mandates() -> object:
        return await call(bank, "list_mandates", {"status": "active"})

    run = await BillAnalyst(TxnCache()).run(
        "bill_subscriptions",
        {"account_id": "acc_001"},
        today=now.date(),
        fetch=fetch,
        mandates=mandates,
    )
    for item in run.data["items"]:
        print(item["name"], item["amount"], item["source"], item["next_date"], item["essential"])
    assert run.data["count"] >= 3
    assert any(i["essential"] for i in run.data["items"])  # 房租 / 信用卡还款


async def test_engine_first_tick_is_read_only() -> None:
    """引擎首轮：记下事件游标、跑一遍调度（续费等），只调用只读接口。"""
    settings = RuntimeSettings()
    token = settings.lantai_agent_token
    assert token is not None
    methods: list[str] = []

    async def record(request: httpx.Request) -> None:
        methods.append(request.method)

    async with BankClient(settings.bank_base_url, token) as bank:
        bank._http.event_hooks["request"].append(record)
        now = datetime.fromisoformat((await call(bank, "get_bank_time"))["now"])
        clock = FixedClock(now)
        triggers = TriggerStore(clock)
        engine = TriggerEngine(
            "live",
            bank=bank,
            clock=clock,
            memory=MemoryStore(clock),
            triggers=triggers,
            ledger=ReservationLedger(clock),
            audit=AuditLog(clock),
        )
        first = await engine.tick()
        cursor = triggers.get_state("live", "event_cursor")
        print("事件游标起点：", cursor, "首轮提醒：", [n.text for n in first])
        assert cursor is not None and int(cursor) >= 0
        clock.set(now + timedelta(minutes=1))
        await engine.tick()
    assert methods and set(methods) == {"GET"}, methods


async def test_txn_event_shape_matches_the_engine(bank: BankClient) -> None:
    """真实事件的时间在 `ts`、流水编号在顶层 `ref_id`：引擎据此还原一笔流水（实时异常提醒）。"""
    from aurix_agent.triggers.engine import _event_txn, event_time

    data = await call(bank, "get_events", {"after_id": 0, "limit": 200, "types": "txn_out"})
    items = data["items"]
    if not items:
        return  # 新数据还没有扣款事件
    ev = items[-1]
    print("txn_out 事件：", ev)
    assert event_time(ev)
    t = _event_txn(ev, ev["data"]["account_id"])
    assert t is not None and t.id == ev.get("ref_id")
