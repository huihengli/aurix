"""运行时对话接口（`POST /chat`）与审计回放接口：经 HTTP 走一遍编排。"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import httpx
from pydantic import SecretStr

from aurix_agent.llm.client import LLMRequest, LLMResponse
from aurix_agent.llm.fake import FakeLLM
from aurix_agent.provenance import add_months
from aurix_agent.reserve.ledger import LedgerApproval, change_hash, create_payload
from aurix_agent.runtime.app import create_app
from aurix_agent.runtime.credentials import AgentIdentity
from aurix_common.config import RuntimeSettings
from executor_harness import harness
from fake_lantai import AGENT_TOKEN, GRANT_ID, USER_ID
from fake_lantai_v1 import FakeLantaiV1


class GateLLM:
    """可以挂住一次调用的假模型：用来观察"大模型还没返回"时聊天页拿到的进度。"""

    def __init__(self, inner: FakeLLM) -> None:
        self.inner = inner
        self.gate: asyncio.Event | None = None

    async def complete(self, request: LLMRequest) -> LLMResponse:
        gate, self.gate = self.gate, None  # 只挂住一次，后面的调用照常返回
        if gate is not None:
            await gate.wait()
        return await self.inner.complete(request)


async def test_chat_endpoint_end_to_end(tmp_path: Path) -> None:
    async with harness(bank_factory=FakeLantaiV1) as h:
        assert h.exec_transport is not None
        script = FakeLLM(
            [
                FakeLLM.call("get_balance", account_id="acc_001"),
                FakeLLM.call("reply", text="活期账户可用余额 50800.00 元。"),
                FakeLLM.call(
                    "submit_plan",
                    goal="转账",
                    nodes=[
                        {
                            "id": "n1",
                            "tool": "prepare_transfer",
                            "args": {
                                "from_account_id": "acc_001",
                                "payee_id": "pye_001",
                                "amount": "200.00",
                            },
                        }
                    ],
                ),
                FakeLLM.call("reply", text="好的，我记下了。"),
            ]
        )
        llm = GateLLM(script)
        app = create_app(
            RuntimeSettings(  # type: ignore[call-arg]
                _env_file=None,
                bank_base_url="http://bank",
                executor_url="http://executor",
                runtime_allowed_hosts=["runtime"],
            ),
            clock=h.clock,
            bank_transport=httpx.MockTransport(h.bank),
            llm=llm,
            executor_transport=h.exec_transport,
            data_dir=tmp_path,
            event_poll_seconds=None,
            explain=False,
        )
        rt = httpx.AsyncClient(
            base_url="http://runtime",
            transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 50002)),
            timeout=30,
        )
        try:
            r = await rt.post("/chat", json={"session_id": "s1", "text": "我还有多少钱"})
            assert r.status_code == 409 and r.json()["code"] == "NOT_AUTHORIZED"

            assert (await rt.get("/cash-calendar")).status_code == 401

            # 授权接入：执行器转交的 Agent 令牌与通道密钥（与 harness 中执行器签发的是同一枚）
            cred = h.credentials.current()
            assert cred is not None

            async def ok(_: SecretStr) -> AgentIdentity:
                return AgentIdentity(
                    USER_ID,
                    ("read", "prepare", "protect"),
                    cred.expires_at,
                    GRANT_ID,
                    cred.issued_at,
                )

            await app.state.credentials.accept(
                AGENT_TOKEN, GRANT_ID, cred.executor_key.get_secret_value(), ok
            )

            r = await rt.post("/chat", json={"session_id": "s1", "text": "我还有多少钱"})
            assert r.status_code == 200, r.text
            assert "50800.00" in r.json()["reply"]

            amount = Decimal("200.00")
            due = h.clock.now().date() + timedelta(days=3)  # 到期释放日：当天到期、当天释放
            purpose = "交通备用金"
            payload = create_payload("acc_001", amount, purpose, due)
            reservation = app.state.runtime.ledger.create(
                approval=LedgerApproval(
                    "reserve_create", "pln_test", "n1", change_hash("reserve_create", payload)
                ),
                user_id=USER_ID,
                account_id="acc_001",
                amount=amount,
                purpose=purpose,
                until=due,
                bank_available=Decimal("50800"),
                created_from="test",
            )
            assert isinstance(h.bank, FakeLantaiV1)
            next_monthly = due + timedelta(days=1)
            old_date = add_months(next_monthly, -1)
            h.bank.mandates[0]["next_debit_date"] = old_date.isoformat()
            calendar = await rt.get("/cash-calendar")
            assert calendar.status_code == 200, calendar.text
            assert calendar.headers["cache-control"] == "no-store"
            snapshot = calendar.json()
            assert snapshot["today"] == h.clock.now().date().isoformat()
            assert any(
                a["id"] == "acc_001" and a["available"] == "50800" for a in snapshot["accounts"]
            )
            # 未终态扣款占用可支配：没有正在确认的扣款时是 0，字段本身必须给出（前端据此减可支配）
            assert all(a["pending"] == "0" for a in snapshot["accounts"])
            monthly = next(bill for bill in snapshot["bills"] if bill["id"] == "apy_001")
            assert monthly["date"] == add_months(old_date, 1).isoformat()
            assert monthly["projected"] is True
            assert monthly["reminderSet"] is False
            assert snapshot["reservations"] == [
                {
                    "id": reservation.id,
                    "account": "acc_001",
                    "name": purpose,
                    "amount": "200.00",
                    "until": due.isoformat(),
                }
            ]
            assert AGENT_TOKEN not in calendar.text

            task = asyncio.create_task(
                rt.post("/chat", json={"session_id": "s1", "text": "给李四转200"})
            )
            d = await h.dialog()
            # 确认框打开期间：会话状态只报"有确认在等"与类型，不含任何内容
            st = (await rt.get("/sessions/s1/state")).json()
            assert st["awaiting_confirmation"] is True and st["kind"] == "bank"
            # 这一轮还没回来：页面刷新/切走时靠 turn_in_progress 接着等，办完再读历史补齐
            assert st["turn_in_progress"] is True
            # 细粒度步骤摘要：harness 式步骤条用，只含事件名与脱敏短细节
            assert isinstance(st.get("progress"), list) and st["progress"]
            assert all("event" in p and "detail" in p for p in st["progress"])
            assert "acc_001" not in str(st["progress"]) and "lt_a_" not in str(st["progress"])
            assert (await rt.get("/sessions/other/state")).json()["awaiting_confirmation"] is False
            assert (await h.act(d, "confirm")).status_code == 200
            body = (await task).json()
            st = (await rt.get("/sessions/s1/state")).json()
            assert st["awaiting_confirmation"] is False and st["kind"] is None
            assert st["turn_in_progress"] is False
            assert body["kind"] == "plan" and "已执行" in body["reply"]
            assert body["anchor"]["executor_key_id"] == h.executor.audit.key_id
            # 计划预览（PlanView）：节点、依赖、分级与日累计；不含参数原文与大模型文字
            view = body["plan_view"]
            assert view["order"] == ["n1"] and view["max_tier"] == "yellow"
            node = view["nodes"][0]
            assert node["tool"] == "prepare_transfer" and node["depends_on"] == []
            assert node["tier"] == "yellow" and node["runs"][0]["status"] == "DONE"
            assert view["cumulative"]["plan"] == "200.00" and view["cumulative"]["threshold"]
            assert "args" not in node and "goal" not in view and "acc_001" not in str(view)

            trace = (await rt.get(f"/audit/trace/{body['trace_id']}")).json()["records"]
            assert {x["event"] for x in trace} >= {"user_message", "confirmation", "reply"}
            anchor = (await rt.get("/audit/anchor")).json()
            assert anchor["checkpoint_hash"] and anchor["runtime_size"] >= len(trace)
            assert (await rt.get("/sessions/s1/outbox")).json() == {"messages": []}
            assert (tmp_path / "audit.jsonl").exists()

            # 纯问答轮没有计划：进度必须来自**这一轮**自己的审计，而不是上一轮的"已回复"。
            # 挂住大模型调用，停在"已经写进审计、还没拿到回复"的那一刻取一次状态。
            gate = asyncio.Event()
            llm.gate = gate
            slow = asyncio.create_task(
                rt.post("/chat", json={"session_id": "s2", "text": "今天账户有什么变化"})
            )
            steps: list[dict[str, object]] = []
            for _ in range(100):
                state = (await rt.get("/sessions/s2/state")).json()
                steps = state.get("progress") or []
                if state["turn_in_progress"] and steps:
                    break
                await asyncio.sleep(0.02)
            assert steps, "大模型还没返回时也要有进度"
            events = [s["event"] for s in steps]
            assert events[0] == "user_message" and "ingress" in events
            assert "reply" not in events  # 不是上一轮结尾那条
            # 模型还在思考（审计里还没写下 llm_call）：这时步骤条也得说出"正在理解"
            assert events[-1] == "llm_call"
            assert "正在读懂你的意思" in str(steps[-1]["detail"])
            assert "acc_001" not in str(steps) and "lt_a_" not in str(steps)
            gate.set()
            assert "好的" in (await slow).json()["reply"]

            # 本机入口防护：非 JSON 写请求、错误的会话编号
            r = await rt.post("/chat", content="hi", headers={"content-type": "text/plain"})
            assert r.status_code == 415
            r = await rt.post("/chat", json={"session_id": "../x", "text": "hi"})
            assert r.status_code == 422
        finally:
            await rt.aclose()
            runtime = app.state.runtime
            if runtime is not None:
                await runtime.aclose()


def test_cli_adapter_round_trip() -> None:
    from aurix_agent import cli

    def runtime(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/outbox":  # 用户级主动消息：提醒文字 + 快捷回复
            notice = {"kind": "txn_anomaly", "text": "异常交易提醒", "options": ["冻结卡片"]}
            return httpx.Response(200, json={"messages": [notice]})
        if request.url.path.endswith("/outbox"):
            return httpx.Response(200, json={"messages": ["计划已完成"]})
        return httpx.Response(200, json={"reply": "好的", "options": ["李四", "王五"]})

    inputs = iter(["给他转200", "exit"])
    printed: list[str] = []
    with httpx.Client(base_url="http://runtime", transport=httpx.MockTransport(runtime)) as http:
        assert cli.run(http, "cli", read=lambda _: next(inputs), out=printed.append) == 0
    assert "Aurix：好的" in printed and "  [2] 王五" in printed
    assert "Aurix（提醒）：计划已完成" in printed
    assert "Aurix（提醒）：异常交易提醒" in printed and "  [1] 冻结卡片" in printed
    assert cli.CHAT_TIMEOUT_SECONDS > 300  # 要能等到用户在确认框里操作完


def test_cli_shows_notices_without_waiting_for_input() -> None:
    """用户停在输入提示时，后台线程照样把提醒取回来显示。"""
    import threading

    from aurix_agent import cli

    notices = [{"kind": "schedule_transfer", "text": "定时提醒", "options": ["现在转账"]}]

    def runtime(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/outbox":
            return httpx.Response(200, json={"messages": notices[:1] and [notices.pop()]})
        return httpx.Response(200, json={"messages": []})

    printed: list[str] = []
    got = threading.Event()

    def out(line: str) -> None:
        printed.append(line)
        got.set()

    stop = threading.Event()
    with httpx.Client(base_url="http://runtime", transport=httpx.MockTransport(runtime)) as http:
        t = cli.watch_outbox(http, "cli", out, stop, interval=0.01)
        assert got.wait(5)
        stop.set()
        t.join(5)
    assert printed[:2] == ["Aurix（提醒）：定时提醒", "  [1] 现在转账"]
