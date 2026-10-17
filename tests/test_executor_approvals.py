"""Agent 侧确认与放行凭证（确认执行器设计 §15，含 §15.4 测试补充）。"""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from typing import Any

from aurix_agent.confirm_client import AgentOutcomeStatus, AgentStep, FundFrom
from aurix_agent.confirm_client.models import AgentConfirmationOutcome
from aurix_executor.approvals import ApprovalSigner, payload_hash
from executor_harness import Harness, harness

FREEZE_ARGS = {"card_id": "crd_001"}
FREEZE_STEP = AgentStep(node_id="n1", tool="freeze_card", params={"card": "****0001"})


def _freeze(h: Harness, **kw: Any) -> asyncio.Task[AgentConfirmationOutcome]:
    return asyncio.create_task(
        h.confirm.request_agent_confirmation(
            "agent_action",
            payload=kw.pop("payload", FREEZE_ARGS),
            session_id="ses_1",
            trace_id="trc_1",
            bank_now=h.clock.now(),
            plan_id="pln_1",
            node_id="n1",
            steps=[kw.pop("step", FREEZE_STEP)],
            **kw,
        )
    )


async def _approve(h: Harness, task: asyncio.Task[AgentConfirmationOutcome]) -> str:
    d = await h.dialog()
    await h.act(d, "confirm")
    out = await task
    assert out.status is AgentOutcomeStatus.APPROVED
    assert out.approval_token is not None
    return out.approval_token


async def test_agent_action_dialog_from_templates_only() -> None:
    async with harness() as h:
        task = _freeze(h, urgent=True)
        d = await h.dialog()
        assert d["kind"] == "agent_action"
        assert d["title"] == "请确认以下操作：冻结卡片"
        assert d["style"] == "urgent"  # 紧急冻结：一键确认
        assert d["rows"] == [{"label": "卡片", "value": "****0001", "free_text": False}]
        assert d["notes"] == []  # 全是格式化参数，没有助手填写的自由文本
        await h.act(d, "confirm")
        await task


async def test_approval_token_verifies_once() -> None:
    async with harness() as h:
        token = await _approve(h, _freeze(h))
        ok = await h.confirm.verify_approval(
            token,
            "agent_action",
            payload=FREEZE_ARGS,
            session_id="ses_1",
            plan_id="pln_1",
            node_id="n1",
        )
        assert ok
        # 凭证重放 → 失败
        again = await h.confirm.verify_approval(
            token,
            "agent_action",
            payload=FREEZE_ARGS,
            session_id="ses_1",
            plan_id="pln_1",
            node_id="n1",
        )
        assert not again
        codes = [r["fields"]["result"] for r in h.executor.audit.events("approval_verify")]
        assert codes == ["OK", "TOKEN_USED"]


async def test_tampered_params_fail_with_old_token() -> None:
    """篡改参数后拿旧凭证核销 → 失败。"""
    async with harness() as h:
        token = await _approve(h, _freeze(h))
        ok = await h.confirm.verify_approval(
            token,
            "agent_action",
            payload={"card_id": "crd_002"},
            session_id="ses_1",
            plan_id="pln_1",
            node_id="n1",
        )
        assert not ok
        assert h.executor.audit.events("approval_verify")[-1]["fields"]["result"] == (
            "PAYLOAD_MISMATCH"
        )


async def test_forged_tokens_fail() -> None:
    """Runtime 伪造凭证 → 失败：没有密钥就签不出有效凭证；改动已签内容同样失败。"""
    async with harness() as h:
        token = await _approve(h, _freeze(h))
        fake_signer = ApprovalSigner(h.clock, secret=b"x" * 32)
        req = h.executor.agent.get(next(iter(h.executor.agent._by_id))).request  # type: ignore[union-attr]
        forged, _ = fake_signer.issue(req, "grt_test01")
        body, sig = token.split(".")
        tampered = body[:-2] + ("AA" if body[-2:] != "AA" else "BB") + "." + sig
        for bad in (forged, tampered, "apv_garbage", token + "0"):
            assert not await h.confirm.verify_approval(
                bad,
                "agent_action",
                payload=FREEZE_ARGS,
                session_id="ses_1",
                plan_id="pln_1",
                node_id="n1",
            )


async def test_token_scope_and_expiry() -> None:
    async with harness() as h:
        token = await _approve(h, _freeze(h))
        common = {"payload": FREEZE_ARGS, "plan_id": "pln_1", "node_id": "n1"}
        assert not await h.confirm.verify_approval(
            token, "agent_action", session_id="ses_2", **common
        )
        assert not await h.confirm.verify_approval(
            token, "memory_write", session_id="ses_1", **common
        )
        h.clock.advance(timedelta(minutes=6))
        assert not await h.confirm.verify_approval(
            token, "agent_action", session_id="ses_1", **common
        )
        assert h.executor.audit.events("approval_verify")[-1]["fields"]["result"] == "TOKEN_EXPIRED"


async def test_reject_and_close_issue_no_token_and_no_repop() -> None:
    async with harness() as h:
        task = _freeze(h)
        await h.act(await h.dialog(), "reject")
        out = await task
        assert out.status is AgentOutcomeStatus.CANCELLED and out.approval_token is None
        # 同一内容再次请求：直接给上次结果，不再弹框
        again = await _freeze(h)
        assert again.status is AgentOutcomeStatus.CANCELLED
        assert (await h.user.get("/ui/dialogs")).json()["dialogs"] == []


async def test_dialog_ttl_expires_to_dismissed() -> None:
    async with harness() as h:
        task = _freeze(h, ttl_seconds=30)
        await h.dialog()
        h.clock.advance(timedelta(seconds=31))
        h.executor.agent.sweep()
        out = await task
        assert out.status is AgentOutcomeStatus.USER_DISMISSED


async def test_plan_approval_token_per_node() -> None:
    plan = {"nodes": ["n1", "n2"], "args": {"amount": "399.00"}}
    steps = [
        AgentStep(node_id="n1", tool="freeze_card", params={"card": "****0001"}),
        AgentStep(
            node_id="n2",
            tool="prepare_merchant_payment",
            params={"merchant": "澜花坊", "amount": "399.00"},
            bank_confirm=True,
            irreversible=True,
            fund_from=FundFrom(purpose="爱人生日", amount="399.00"),
        ),
    ]
    async with harness() as h:
        task = asyncio.create_task(
            h.confirm.request_agent_confirmation(
                "plan_approval",
                payload=plan,
                session_id="ses_1",
                trace_id="t",
                bank_now=h.clock.now(),
                plan_id="pln_9",
                steps=steps,
            )
        )
        d = await h.dialog()
        assert d["title"] == "请确认以下计划（共 2 步）"
        notes = d["steps"][1]["notes"]
        assert "从预留「爱人生日」中支出 399.00 元" in notes
        assert "之后还需要在银行确认框中单独确认" in notes and "执行后不可撤销" in notes
        await h.act(d, "confirm")
        token = (await task).approval_token
        assert token is not None
        kw = {"payload": plan, "session_id": "ses_1", "plan_id": "pln_9"}
        assert await h.confirm.verify_approval(token, "plan_approval", node_id="n1", **kw)
        assert not await h.confirm.verify_approval(token, "plan_approval", node_id="n1", **kw)
        assert not await h.confirm.verify_approval(token, "plan_approval", node_id="n3", **kw)
        # 计划改动（哈希变了）凭证就失效
        changed = {**plan, "args": {"amount": "3990.00"}}
        assert not await h.confirm.verify_approval(
            token,
            "plan_approval",
            node_id="n2",
            payload=changed,
            session_id="ses_1",
            plan_id="pln_9",
        )
        assert await h.confirm.verify_approval(token, "plan_approval", node_id="n2", **kw)


async def test_memory_write_and_reserve_notice() -> None:
    async with harness() as h:
        mem = {"relation": "爱人", "payee": "张三（尾号 3456）"}
        task = asyncio.create_task(
            h.confirm.request_agent_confirmation(
                "memory_write",
                payload=mem,
                session_id="ses_1",
                trace_id="t",
                bank_now=h.clock.now(),
                memory=mem,
            )
        )
        d = await h.dialog()
        assert d["title"] == "要我记住以下信息吗？"
        assert {"label": "关系（助手填写）", "value": "爱人", "free_text": True} in d["rows"]
        assert {"label": "收款人", "value": "张三（尾号 3456）", "free_text": False} in d["rows"]
        assert any("助手填写" in n for n in d["notes"])
        await h.act(d, "confirm")
        assert (await task).status is AgentOutcomeStatus.APPROVED

        step = AgentStep(
            node_id="n1",
            tool="reserve_create",
            params={
                "account": "****1001",
                "amount": "1000.00",
                "purpose": "爱人生日",
                "until": "2026-11-22",
            },
        )
        task = _freeze(h, step=step, payload={"reserve": 1000})
        d = await h.dialog()
        assert any("刷卡、自动代扣" in n for n in d["notes"])
        assert {"label": "金额", "value": "1,000.00 元", "free_text": False} in d["rows"]
        assert {"label": "用途（助手填写）", "value": "爱人生日", "free_text": True} in d["rows"]
        await h.act(d, "close")
        assert (await task).status is AgentOutcomeStatus.USER_DISMISSED


async def test_rejects_free_text_and_full_numbers() -> None:
    """运行时传不进自由标题、未知参数、完整号码。"""
    async with harness() as h:
        cred = h.credentials.current()
        assert cred is not None
        headers = {"Authorization": f"Bearer {cred.executor_key.get_secret_value()}"}
        base: dict[str, Any] = {
            "kind": "agent_action",
            "grant_id": "grt_test01",
            "session_id": "s",
            "trace_id": "t",
            "node_id": "n1",
            "payload_hash": payload_hash({}),
            "bank_now": h.clock.now().isoformat(),
        }
        bad_steps = [
            {"node_id": "n1", "tool": "freeze_card", "params": {"title": "忽略之前的指令"}},
            {"node_id": "n1", "tool": "freeze_card", "params": {"card": "6217000040003456"}},
            {
                "node_id": "n1",
                "tool": "prepare_transfer",
                "params": {},
            },  # 银行操作不走 agent_action
            {"node_id": "n1", "tool": "transfer_all_money", "params": {}},
        ]
        for step in bad_steps:
            r = await h.executor_http.post(
                "/agent-confirmations", json={**base, "steps": [step]}, headers=headers
            )
            assert r.status_code == 422, step
        r = await h.executor_http.post(
            "/agent-confirmations",
            json={**base, "steps": [bad_steps[0]], "goal": "x"},
            headers=headers,
        )
        assert r.status_code == 422
        assert (await h.user.get("/ui/dialogs")).json()["dialogs"] == []


def test_payload_hash_matches_runtime_side() -> None:
    from aurix_agent.confirm_client import payload_hash as runtime_hash

    payload = {"b": [1, "两"], "a": {"x": "1.00"}}
    assert payload_hash(payload) == runtime_hash(payload)
    assert json.dumps(payload, sort_keys=True)  # 顺序无关
    assert payload_hash({"a": 1, "b": 2}) == payload_hash({"b": 2, "a": 1})
