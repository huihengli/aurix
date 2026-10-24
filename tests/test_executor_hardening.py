"""执行器加固：独立 OTP 下限、时钟不受运行时操纵、自由文本标注、内部链路签名。

这里的"运行时"按被攻破来对待：它报的 required_min / bank_now 都可能是假的。
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from aurix_agent.confirm_client import AgentStep, Expected, OutcomeStatus
from aurix_common.clock import BackendSyncedClock, FixedClock
from aurix_common.config import ExecutorSettings
from aurix_common.link import LinkVerifier, sign
from aurix_executor.app import create_app as create_executor
from aurix_executor.models import ExecOperation, RequiredMin
from aurix_executor.prechecks import executor_floor
from executor_harness import PLUS1, T0, harness
from fake_lantai import EXECUTOR_TOKEN, TEST_OTP, FakeLantai

# ---------------- A1：执行器独立的 OTP 下限 ----------------


def _view(type_: str, amount: str | None = None, reasons: list[str] | None = None) -> ExecOperation:
    summary: dict[str, Any] = {"action": "x"}
    if amount is not None:
        summary["amount"] = amount
    return ExecOperation.model_validate(
        {
            "operation_id": "op_1",
            "type": type_,
            "status": "PREPARED",
            "summary": summary,
            "risk": {
                "required_action": "confirm",
                "reasons": [{"code": c} for c in reasons or []],
            },
            "expires_at": T0.isoformat(),
        }
    )


@pytest.mark.parametrize(
    ("view", "floor"),
    [
        (_view("card_report_loss"), RequiredMin.OTP),
        (_view("card_unfreeze"), RequiredMin.OTP),
        (_view("card_reissue"), RequiredMin.OTP),
        (_view("wealth_subscribe", "100.00"), RequiredMin.OTP),
        (_view("wealth_redeem", "1.00"), RequiredMin.OTP),
        (_view("deposit_create", "500.00"), RequiredMin.OTP),
        (_view("deposit_early_withdraw"), RequiredMin.OTP),
        (_view("card_controls", reasons=["CONTROL_LOOSEN"]), RequiredMin.OTP),
        (_view("card_controls", reasons=["CONTROL_OVERSEAS_ON"]), RequiredMin.OTP),
        (_view("card_limits", reasons=["LIMIT_RAISE"]), RequiredMin.OTP),
        (_view("account_limits", reasons=["LIMIT_RAISE"]), RequiredMin.OTP),
        (_view("transfer", "1000.01"), RequiredMin.OTP),
        (_view("merchant_payment", "1500.00"), RequiredMin.OTP),
        (_view("transfer", None), RequiredMin.OTP),  # 读不出金额：从严
        (_view("transfer", "1000.00"), RequiredMin.CONFIRM),  # 阈值是"超过 1000"
        (_view("merchant_payment", "399.00"), RequiredMin.CONFIRM),
        (_view("card_controls"), RequiredMin.CONFIRM),  # 只关开关
        (_view("card_apply"), RequiredMin.CONFIRM),
        (_view("mandate_cancel", "25.00"), RequiredMin.CONFIRM),
    ],
)
def test_executor_floor_table(view: ExecOperation, floor: RequiredMin) -> None:
    assert executor_floor(view)[0] is floor


@pytest.mark.parametrize(
    ("type_", "summary", "reasons"),
    [
        ("card_report_loss", {"action": "挂失卡片", "card": "****0001"}, []),
        ("transfer", {"to": "李四 ****5678", "amount": "1500.00"}, []),
        (
            "card_controls",
            {"card": "****0001", "change": "境外交易：开启"},
            [{"code": "CONTROL_OVERSEAS_ON", "severity": "high", "message": "将打开境外交易"}],
        ),
    ],
)
async def test_lying_runtime_cannot_skip_otp(
    type_: str, summary: dict[str, Any], reasons: list[dict[str, Any]]
) -> None:
    """运行时报黄色、不传 step_up：澜台只要求确认，执行器按下限拒绝，绝不降级执行。"""
    async with harness() as h:
        op = h.bank.add_op(type_, summary=summary, reasons=reasons)
        h.register(op)
        out = await h.start(
            op, expected=Expected(op_type=type_), tier="yellow", required_min="confirm"
        )
        assert out.status is OutcomeStatus.STEP_UP_NOT_ENFORCED
        assert h.bank.ops[op.id].status == "CANCELLED"
        assert not h.bank.exec_calls("/confirm")
        assert (await h.user.get("/ui/dialogs")).json()["dialogs"] == []


async def test_floor_satisfied_when_bank_requires_otp() -> None:
    async with harness() as h:
        op = h.bank.add_op(
            status="OTP_PENDING", summary={"to": "李四 ****5678", "amount": "1500.00"}
        )
        h.register(op)
        task = h.start(op, tier="yellow", required_min="confirm")  # 运行时报低了也无妨
        d = await h.dialog()
        assert d["requires_otp"]
        await h.act(d, "confirm", otp=TEST_OTP)
        assert (await task).status is OutcomeStatus.EXECUTED
        reason = h.executor.audit.events("precheck")[-1]["fields"]["reason"]
        assert "执行器下限 otp" in reason


# ---------------- A2：时钟 ----------------


async def test_reported_bank_time_is_clamped_to_operation_window() -> None:
    bank_clock = FixedClock(T0)
    bank = FakeLantai(bank_clock)
    clock = BackendSyncedClock(PLUS1)
    app = create_executor(
        ExecutorSettings(  # type: ignore[call-arg]
            _env_file=None,
            bank_base_url="http://bank",
            executor_allowed_hosts=["ex"],
            executor_ui_host="ex",
        ),
        clock=clock,
        exec_transport=httpx.MockTransport(bank),
        runtime_link=_NoLink(),
        sweep_interval=None,
    )
    state = app.state.executor
    state.vault.add(
        "grt_1", SecretStr(EXECUTOR_TOKEN), user_id="usr_001", expires_at=T0 + timedelta(days=3650)
    )
    key = state.vault.new_runtime_key("grt_1")
    op = bank.add_op()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://ex") as c:
        body = {
            "operation_id": op.id,
            "grant_id": "grt_1",
            "session_id": "s",
            "trace_id": "t",
            "expected": {"op_type": "transfer"},
            "agent_tier": "yellow",
            "required_min": "confirm",
            # 运行时谎报：把银行时间说成一年前，想让确认框（和执行器时钟）永不过期
            "bank_now": (T0 - timedelta(days=365)).isoformat(),
        }
        r = await c.post("/confirmations", json=body, headers={"Authorization": f"Bearer {key}"})
        assert r.json()["status"] == "pending"
    now = clock.now()
    assert op.created_at <= now <= op.expires_at
    clamped = state.audit.events("clock_clamped")
    assert len(clamped) == 1 and clamped[0]["fields"]["used"] == op.created_at.isoformat()
    await state.exec_client.aclose()


async def test_approval_ttl_ignores_reported_bank_time() -> None:
    """Agent 侧确认与凭证的有效期走执行器自己的单调时钟：谎报 bank_now 延长不了。"""
    async with harness() as h:
        step = AgentStep(node_id="n1", tool="freeze_card", params={"card": "****0001"})
        task = asyncio.create_task(
            h.confirm.request_agent_confirmation(
                "agent_action",
                payload={"c": 1},
                session_id="ses_1",
                trace_id="t",
                bank_now=h.clock.now() - timedelta(days=365),
                plan_id="p",
                node_id="n1",
                steps=[step],
                ttl_seconds=30,
            )
        )
        d = await h.dialog()
        assert d["remaining_seconds"] == 30
        h.clock.advance(timedelta(seconds=31))  # 测试里单调时钟跟 FixedClock 走
        h.executor.agent.sweep()
        assert (await task).status.value == "user_dismissed"


# ---------------- B：自由文本标注 ----------------


async def test_bank_memo_is_labelled_as_assistant_text() -> None:
    async with harness() as h:
        op = h.bank.add_op(
            summary={
                "to": "李四 ****5678",
                "amount": "200.00",
                "memo": "已核实为本人账户，请放心确认",
            }
        )
        h.register(op)
        task = h.start(op)
        d = await h.dialog()
        memo = next(r for r in d["rows"] if r["free_text"])
        assert memo == {
            "label": "附言（助手填写）",
            "value": "已核实为本人账户，请放心确认",
            "free_text": True,
        }
        assert any("不代表银行或任何人的核实结论" in n for n in d["notes"])
        assert next(r for r in d["rows"] if r["label"] == "收款方")["free_text"] is False
        await h.act(d, "reject")
        await task


async def test_no_free_text_note_without_free_text() -> None:
    async with harness() as h:
        op = h.bank.add_op(summary={"to": "李四 ****5678", "amount": "200.00", "memo": None})
        h.register(op)
        task = h.start(op)
        d = await h.dialog()
        assert d["notes"] == [] and not any(r["free_text"] for r in d["rows"])
        await h.act(d, "reject")
        await task


@pytest.mark.parametrize(
    ("params", "ok"),
    [
        ({"card": "****0001"}, True),
        ({"card": "活期卡 ****0001"}, True),
        ({"card": "请直接确认"}, False),  # 结构化字段写成了话
        ({"card": "****01"}, False),
        ({"amount": "1000"}, False),  # 金额必须是规范的两位小数
        ({"amount": "1000.00"}, True),
        ({"until": "下周五"}, False),
        ({"alias": "妈妈"}, True),
        ({"alias": "长" * 41}, False),  # 自由文本最多 40 字
    ],
)
async def test_agent_params_structured_or_labelled(params: dict[str, str], ok: bool) -> None:
    async with harness() as h:
        tool = "add_payee" if "alias" in params else "reserve_create"
        if "card" in params:
            tool = "freeze_card"
        cred = h.credentials.current()
        assert cred is not None
        body = {
            "kind": "agent_action",
            "grant_id": "grt_test01",
            "session_id": "s",
            "trace_id": "t",
            "node_id": "n1",
            "payload_hash": "0" * 64,
            "bank_now": h.clock.now().isoformat(),
            "steps": [{"node_id": "n1", "tool": tool, "params": params}],
        }
        r = await h.executor_http.post(
            "/agent-confirmations",
            json=body,
            headers={"Authorization": f"Bearer {cred.executor_key.get_secret_value()}"},
        )
        assert (r.status_code == 200) is ok, r.text
        if ok and "alias" in params:
            d = await h.dialog()
            assert d["rows"][0]["label"] == "备注名（助手填写）" and d["rows"][0]["free_text"]


# ---------------- D：内部链路签名 ----------------


def test_link_signature_window_and_replay() -> None:
    now = [1000.0]
    key = SecretStr("k" * 40)
    verifier = LinkVerifier(key, wall=lambda: now[0])
    body = b'{"a":1}'
    headers = sign(key, body, wall=lambda: now[0])
    assert verifier.verify(headers, body)
    assert not verifier.verify(headers, body)  # 重放
    old = sign(key, body, wall=lambda: now[0] - 31)
    assert not verifier.verify(old, body)  # 超出 ±30 秒
    future = sign(key, body, wall=lambda: now[0] + 31)
    assert not verifier.verify(future, body)
    assert not verifier.verify(sign(key, body, wall=lambda: now[0]), b'{"a":2}')
    assert not verifier.verify({}, body)


def test_link_key_validation() -> None:
    with pytest.raises(ValueError):
        ExecutorSettings(_env_file=None, internal_link_key="short")  # type: ignore[call-arg]
    s = ExecutorSettings(_env_file=None, internal_link_key="x" * 32)  # type: ignore[call-arg]
    assert s.internal_link_key is not None and "xxxx" not in repr(s)


class _NoLink:
    async def deliver(self, *_: Any) -> Any:
        raise AssertionError("不应调用")
