"""对话历史的回看接口（`GET /sessions`、`GET /sessions/{id}/history`）：

- 记下来的是用户当时看到的文字：号码渲染成尾号，不含引用编号、令牌与参数原文；
- 只有当前授权用户自己的记录：没授权就没有，换了用户旧历史清掉；
- 只读回看：没有任何可以从历史里发起确认或重放操作的入口；
- `can_continue` 反映状态快照还在不在（历史 3 天、快照 24 小时）。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
from cryptography.fernet import Fernet
from fastapi import FastAPI
from pydantic import SecretStr

from aurix_agent.llm.fake import FakeLLM
from aurix_agent.runtime.app import create_app
from aurix_agent.runtime.credentials import AgentIdentity
from aurix_common.config import RuntimeSettings
from executor_harness import Harness, harness
from fake_lantai import AGENT_TOKEN, GRANT_ID, USER_ID
from fake_lantai_v1 import FakeLantaiV1

ACCT = "6217000040003456"  # 张三的账号：用户直接说出号码时，历史里只应出现尾号
BALANCE_TEXT = "活期账户可用余额 50800.00 元。"
# 固定的加密密钥（测试用）：不配的话每次新建运行时都会换一把临时密钥，
# 重启后旧历史就解不开——那正好是被测行为，不能混在别的用例里
VAULT_KEY = SecretStr(Fernet.generate_key().decode())


@asynccontextmanager
async def runtime_for(
    h: Harness, tmp_path: Path, llm: FakeLLM
) -> AsyncIterator[tuple[FastAPI, httpx.AsyncClient]]:
    """把运行时接到假澜台与假执行器上（与 `test_runtime_chat.py` 同一套装配）。"""
    assert h.exec_transport is not None
    app = create_app(
        RuntimeSettings(  # type: ignore[call-arg]
            _env_file=None,
            bank_base_url="http://bank",
            executor_url="http://executor",
            runtime_allowed_hosts=["runtime"],
            ref_vault_key=VAULT_KEY,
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
        yield app, rt
    finally:
        await rt.aclose()
        if app.state.runtime is not None:
            await app.state.runtime.aclose()


async def authorize(app: FastAPI, h: Harness, user_id: str = USER_ID) -> None:
    """模拟执行器转交的 Agent 令牌（`user_id` 可换，用来验证历史按用户隔离）。"""
    cred = h.credentials.current()
    assert cred is not None

    async def ok(_: SecretStr) -> AgentIdentity:
        return AgentIdentity(
            user_id,
            ("read", "prepare", "protect"),
            cred.expires_at,
            GRANT_ID,
            cred.issued_at,
        )

    await app.state.credentials.accept(
        AGENT_TOKEN, GRANT_ID, cred.executor_key.get_secret_value(), ok
    )


def balance_script(turns: int = 1) -> FakeLLM:
    """若干轮「查余额并回答」。"""
    one: list[Any] = [
        FakeLLM.call("get_balance", account_id="acc_001"),
        FakeLLM.call("reply", text=BALANCE_TEXT),
    ]
    return FakeLLM(one * turns)


def plan_script() -> FakeLLM:
    """查一次余额，然后提交一笔需要确认的转账。"""
    return FakeLLM(
        [
            FakeLLM.call("get_balance", account_id="acc_001"),
            FakeLLM.call("reply", text=BALANCE_TEXT),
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
        ]
    )


async def transfer(h: Harness, rt: httpx.AsyncClient, session: str = "s1") -> dict[str, Any]:
    """走一轮需要确认的转账（测试脚本扮演用户在确认框里点确认），返回 `/chat` 的响应。"""
    task = asyncio.create_task(
        rt.post("/chat", json={"session_id": session, "text": "给李四转200"})
    )
    d = await h.dialog()
    assert (await h.act(d, "confirm")).status_code == 200
    body: dict[str, Any] = (await task).json()
    return body


# ---------------- 回看 ----------------


async def test_history_and_audit_readable_right_after_restart(tmp_path: Path) -> None:
    """重启运行时后（授权了但还没聊过天）：历史与审计照样读得到。

    运行时是"首次对话才创建"的；如果回看接口直接读那个还空着的变量，就会把已有历史
    报成空的——界面上看起来像是历史丢了。
    """
    async with harness(bank_factory=FakeLantaiV1) as h:
        async with runtime_for(h, tmp_path, balance_script()) as (app, rt):
            await authorize(app, h)
            first = (
                await rt.post("/chat", json={"session_id": "s1", "text": f"账户 {ACCT} 还有多少钱"})
            ).json()
        # 重启：同一个数据目录，新的进程
        async with runtime_for(h, tmp_path, balance_script()) as (app, rt):
            assert app.state.runtime is None  # 还没聊过天
            await authorize(app, h)
            convs = (await rt.get("/sessions")).json()
            assert convs["authorized"] is True
            assert [c["session_id"] for c in convs["conversations"]] == ["s1"]
            body = (await rt.get("/sessions/s1/history")).json()
            assert len(body["turns"]) == 1 and "50800.00" in body["turns"][0]["assistant"]
            anchor = (await rt.get("/audit/anchor")).json()
            assert anchor["runtime_size"] > 0 and anchor["runtime_head"]  # 审计链在磁盘上
            trace = (await rt.get(f"/audit/trace/{first['trace_id']}")).json()
            assert trace["records"]


async def test_fallback_mark_reaches_the_page_and_history(tmp_path: Path) -> None:
    """兜底标记随 `/chat` 返回；历史里只留提示框用的标记，没有「重试」（回看没有重放入口）。"""
    script = FakeLLM(
        [
            FakeLLM.call("reply", text="  "),
            FakeLLM.call("get_balance", account_id="acc_001"),
            FakeLLM.call("reply", text=BALANCE_TEXT),
        ]
    )
    async with harness(bank_factory=FakeLantaiV1) as h:
        async with runtime_for(h, tmp_path, script) as (app, rt):
            await authorize(app, h)
            msg = {"session_id": "s1", "text": "我还有多少钱"}
            bad, ok = [(await rt.post("/chat", json=msg)).json() for _ in range(2)]
            assert bad["fallback"] is True and bad["retryable"] is True
            assert ok["fallback"] is False and ok["retryable"] is False
            turns = (await rt.get("/sessions/s1/history")).json()["turns"]
            assert [t["fallback"] for t in turns] == [True, False]
            assert all("retryable" not in t for t in turns)


async def test_history_lists_conversations_and_turns(tmp_path: Path) -> None:
    async with harness(bank_factory=FakeLantaiV1) as h:
        async with runtime_for(h, tmp_path, plan_script()) as (app, rt):
            await authorize(app, h)
            first = (
                await rt.post("/chat", json={"session_id": "s1", "text": f"账户 {ACCT} 还有多少钱"})
            ).json()
            assert "50800.00" in first["reply"]
            reply = await transfer(h, rt)
            assert reply["kind"] == "plan" and "已执行" in reply["reply"]

            convs = (await rt.get("/sessions")).json()
            assert convs["authorized"] is True
            assert [c["session_id"] for c in convs["conversations"]] == ["s1"]
            one = convs["conversations"][0]
            assert one["turns"] == 2
            assert one["summary"].startswith("账户 尾号3456")
            assert one["can_continue"] is True
            assert one["created_at"].endswith("+01:00")  # 银行时区，不是浏览器时区

            body = (await rt.get("/sessions/s1/history")).json()
            assert body["session_id"] == "s1" and body["can_continue"] is True
            turns = body["turns"]
            assert len(turns) == 2
            # 用户原话也渲染成尾号：号码原文与引用编号都不留
            assert "尾号3456" in turns[0]["user"] and ACCT not in turns[0]["user"]
            assert "sec_acct" not in turns[0]["user"]
            assert "50800.00" in turns[0]["assistant"]
            assert turns[0]["trace_id"] == first["trace_id"]
            assert turns[0]["kind"] == "reply"
            # 计划轮：状态与最高分级写进摘要，但没有任何节点参数
            assert turns[1]["kind"] == "plan"
            brief = turns[1]["plan"]
            assert brief["plan_id"].startswith("pln_")
            assert brief["status"] == "SUCCEEDED" and brief["max_tier"] == "yellow"
            assert turns[1]["trace_id"] == reply["trace_id"]
            assert "已执行" in turns[1]["assistant"]
            # 回看要有完整计划预览（脱敏），刷新后才能画计划卡与 DAG
            view = turns[1]["plan_view"]
            assert view is not None and view["plan_id"] == brief["plan_id"]
            assert isinstance(view.get("nodes"), list) and view["nodes"]
            # 记的是用户看到的文字，不是写进上下文的工具调用记录
            assert "submit_plan" not in str(turns[1]) and "call_" not in str(turns[1])
            for secret in (AGENT_TOKEN, "lt_a_", "rk_", "pye_001", "acc_001", ACCT):
                assert secret not in str(body), secret


async def test_several_conversations_newest_first(tmp_path: Path) -> None:
    async with harness(bank_factory=FakeLantaiV1) as h:
        async with runtime_for(h, tmp_path, balance_script(turns=2)) as (app, rt):
            await authorize(app, h)
            await rt.post("/chat", json={"session_id": "web_a", "text": "我还有多少钱"})
            h.clock.advance(timedelta(minutes=30))
            await rt.post("/chat", json={"session_id": "web_b", "text": "我还有多少钱"})
            convs = (await rt.get("/sessions")).json()["conversations"]
            assert [c["session_id"] for c in convs] == ["web_b", "web_a"]
            # 一段对话只回自己的消息
            turns = (await rt.get("/sessions/web_a/history")).json()["turns"]
            assert len(turns) == 1 and turns[0]["user"] == "我还有多少钱"


async def test_history_limit_is_clamped(tmp_path: Path) -> None:
    async with harness(bank_factory=FakeLantaiV1) as h:
        async with runtime_for(h, tmp_path, balance_script()) as (app, rt):
            await authorize(app, h)
            await rt.post("/chat", json={"session_id": "web_a", "text": "我还有多少钱"})
            for query in ("?limit=abc", "?limit=0", "?limit=9999", "?limit=-3"):
                r = await rt.get("/sessions" + query)
                assert r.status_code == 200 and len(r.json()["conversations"]) == 1, query
            r = await rt.get("/sessions/web_a/history?limit=abc")
            assert r.status_code == 200 and len(r.json()["turns"]) == 1


# ---------------- 越权与入口 ----------------


async def test_history_needs_authorization(tmp_path: Path) -> None:
    async with harness(bank_factory=FakeLantaiV1) as h:
        async with runtime_for(h, tmp_path, balance_script()) as (_app, rt):
            # 还没授权：不知道是谁的历史，就不给
            assert (await rt.get("/sessions")).json() == {
                "authorized": False,
                "conversations": [],
            }
            # 没授权就没有会话历史：两种情况都返回空，而不是报错
            # （回看是只读页面，弹一个错误提示反而像"历史坏了"）
            r = await rt.get("/sessions/s1/history")
            assert r.status_code == 200 and r.json()["turns"] == []

            r = await rt.post("/chat", json={"session_id": "s1", "text": "嗨"})
            assert r.status_code == 409 and r.json()["code"] == "NOT_AUTHORIZED"
            r = await rt.get("/sessions/s1/history")
            assert r.status_code == 200 and r.json()["turns"] == []


async def test_history_only_for_local_clients(tmp_path: Path) -> None:
    async with harness(bank_factory=FakeLantaiV1) as h:
        async with runtime_for(h, tmp_path, balance_script()) as (app, rt):
            await authorize(app, h)
            await rt.post("/chat", json={"session_id": "s1", "text": "我还有多少钱"})
            remote = httpx.AsyncClient(
                base_url="http://runtime",
                transport=httpx.ASGITransport(app=app, client=("10.1.2.3", 50005)),
            )
            try:
                for path in ("/sessions", "/sessions/s1/history"):
                    r = await remote.get(path)
                    assert r.status_code == 403 and r.json()["code"] == "FORBIDDEN", path
            finally:
                await remote.aclose()


async def test_other_user_cannot_see_history(tmp_path: Path) -> None:
    """换一个用户重新授权：旧用户的历史清掉，列表里不能再出现。"""
    async with harness(bank_factory=FakeLantaiV1) as h:
        async with runtime_for(h, tmp_path, balance_script()) as (app, rt):
            await authorize(app, h)
            await rt.post("/chat", json={"session_id": "s1", "text": "我还有多少钱"})
            assert len((await rt.get("/sessions")).json()["conversations"]) == 1

            await authorize(app, h, user_id="usr_other")
            assert (await rt.get("/sessions")).json()["conversations"] == []
            body = (await rt.get("/sessions/s1/history")).json()
            assert body["turns"] == [] and body["can_continue"] is False


async def test_unknown_session_has_no_history(tmp_path: Path) -> None:
    async with harness(bank_factory=FakeLantaiV1) as h:
        async with runtime_for(h, tmp_path, balance_script()) as (app, rt):
            await authorize(app, h)
            await rt.post("/chat", json={"session_id": "s1", "text": "我还有多少钱"})
            body = (await rt.get("/sessions/never-used/history")).json()
            assert body == {"session_id": "never-used", "turns": [], "can_continue": False}
            r = await rt.get("/sessions/bad%20id/history")
            assert r.status_code == 422 and r.json()["code"] == "REQUEST_INVALID"
