"""确认执行器对本地澜台联调（确认执行器设计 §12 中能在真实数据上重复运行的部分）。

前提（除 conftest 的 LANTAI_IT=1 与 .env 里的 Agent 令牌外）：
- 用户在澜台"助手授权"页签发授权（带执行器令牌），把**同一次签发**的执行器令牌和授权编号放进
  当前 shell 的环境变量 `LANTAI_EXECUTOR_TOKEN`、`LANTAI_GRANT_ID`。执行器令牌不写进任何文件，
  所以这里只读进程环境变量，不读 `.env`；
- 澜台的保底固定验证码由测试脚本扮演用户在确认框里输入，默认 123456，可用 `LANTAI_FIXED_OTP` 覆盖。

为了能在同一批数据上重复运行：转账只转 0.01 元给已转过的李四（pye_001），
拒绝 / 关闭 / 锁定 / 意图不一致的用例不动钱。每次运行留下的改动：acc_001 向李四转出 0.02 元。
运行（PowerShell）：
    $env:LANTAI_EXECUTOR_TOKEN="lt_x_…"; $env:LANTAI_GRANT_ID="grt_…"; $env:LANTAI_IT="1"
    .venv/Scripts/python -m pytest tests/integration/test_executor_live.py -rs
运行（bash）：LANTAI_EXECUTOR_TOKEN=lt_x_… LANTAI_GRANT_ID=grt_… LANTAI_IT=1 pytest …
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest

from aurix_agent.bank import BankClient, CallContext, OperationStatus, create_bank_client
from aurix_agent.confirm_client import ConfirmationOutcome, Expected, OutcomeStatus, build_expected
from aurix_common.clock import BackendSyncedClock
from aurix_common.config import RuntimeSettings
from executor_live_harness import LiveApps, live_apps

EXECUTOR_TOKEN = os.environ.get("LANTAI_EXECUTOR_TOKEN", "")
GRANT_ID = os.environ.get("LANTAI_GRANT_ID", "")
FIXED_OTP = os.environ.get("LANTAI_FIXED_OTP", "123456")

_MISSING = [
    name
    for name, value in (("LANTAI_EXECUTOR_TOKEN", EXECUTOR_TOKEN), ("LANTAI_GRANT_ID", GRANT_ID))
    if not value
]
pytestmark = pytest.mark.skipif(
    bool(_MISSING),
    reason=f"当前 shell 环境变量缺少 {', '.join(_MISSING)}（不读 .env），跳过执行器联调",
)


@pytest.fixture
async def env() -> AsyncIterator[tuple[BankClient, LiveApps]]:
    settings = RuntimeSettings()
    token = settings.lantai_agent_token
    assert token is not None
    clock = BackendSyncedClock(settings.bank_tz)
    async with create_bank_client(settings) as bank:
        await bank.clock_sync(clock).ensure_fresh()
        async with live_apps(settings.bank_base_url, clock) as apps:
            await apps.authorize(GRANT_ID, token.get_secret_value(), EXECUTOR_TOKEN)
            try:
                yield bank, apps
            finally:
                for op in bank.pending.active():
                    try:
                        await bank.cancel_operation(op.operation_id)
                    except Exception:  # noqa: S110 已被处理或已过期
                        pass


async def _lisi(bank: BankClient) -> dict[str, Any]:
    payees = (await bank.call("list_payees", {"q": "李四"})).data
    p: dict[str, Any] = next(x for x in payees if x["id"] == "pye_001")
    return p


async def _prepare(bank: BankClient, *, step_up: bool = False) -> tuple[str, Expected, str]:
    args = {"from_account_id": "acc_001", "payee_id": "pye_001", "amount": "0.01"}
    ctx = CallContext(plan_id=f"it-{uuid4().hex}", node_id="n1")
    op = (
        await bank.call("prepare_transfer", args, context=ctx, step_up="otp" if step_up else None)
    ).operation
    assert op is not None
    payee = await _lisi(bank)
    exp = build_expected(
        "prepare_transfer",
        args,
        payee_tail=payee["account_no_masked"][-4:],
        payee_name=payee["name"],
    )
    return op.operation_id, exp, ctx.plan_id or ""


def _start(
    bank: BankClient, apps: LiveApps, op_id: str, exp: Expected, plan_id: str, otp: bool = False
) -> asyncio.Task[ConfirmationOutcome]:
    return asyncio.create_task(
        apps.confirm.confirm_operation(
            bank.pending,
            op_id,
            expected=exp,
            agent_tier="red" if otp else "yellow",
            required_min="otp" if otp else "confirm",
            bank_now=apps.executor.clock.now(),
            session_id=f"it-{uuid4().hex[:8]}",
            trace_id="it",
            plan_id=plan_id,
            node_id="n1",
            max_wait_seconds=60,
        )
    )


async def _available(bank: BankClient) -> Decimal:
    return Decimal((await bank.call("get_balance", {"account_id": "acc_001"})).data["available"])


async def test_confirm_only_executes(env: tuple[BankClient, LiveApps]) -> None:
    bank, apps = env
    before = await _available(bank)
    op_id, exp, plan = await _prepare(bank)
    task = _start(bank, apps, op_id, exp, plan)
    d = await apps.dialog()
    assert d["title"] == "【请确认】转账" and not d["requires_otp"]
    assert any(r["label"] == "操作后余额" for r in d["rows"])
    await apps.act(d, "confirm")
    out = await task
    assert out.status is OutcomeStatus.EXECUTED
    assert "balance_after" not in out.model_dump_json()
    assert before - await _available(bank) == Decimal("0.01")
    assert (await bank.get_operation(op_id)).status is OperationStatus.EXECUTED


async def test_step_up_wrong_then_fixed_otp(env: tuple[BankClient, LiveApps]) -> None:
    bank, apps = env
    op_id, exp, plan = await _prepare(bank, step_up=True)
    task = _start(bank, apps, op_id, exp, plan, otp=True)
    d = await apps.dialog()
    assert d["requires_otp"] and any(r["code"] == "AGENT_STEP_UP" for r in d["risks"])
    wrong = "000000" if FIXED_OTP != "000000" else "999999"
    d = await apps.act(d, "confirm", otp=wrong)
    assert d["state"] == "awaiting_user" and d["attempts_left"] == 2
    d = await apps.act(d, "confirm", otp=FIXED_OTP)
    assert d["closed_status"] == "EXECUTED"
    assert (await task).status is OutcomeStatus.EXECUTED


async def test_reject_and_close(env: tuple[BankClient, LiveApps]) -> None:
    bank, apps = env
    for action, status in (
        ("reject", OutcomeStatus.CANCELLED),
        ("close", OutcomeStatus.USER_DISMISSED),
    ):
        op_id, exp, plan = await _prepare(bank)
        task = _start(bank, apps, op_id, exp, plan)
        await apps.act(await apps.dialog(), action)
        assert (await task).status is status
        assert (await bank.get_operation(op_id)).status is OperationStatus.CANCELLED


async def test_three_wrong_otp_locks(env: tuple[BankClient, LiveApps]) -> None:
    bank, apps = env
    op_id, exp, plan = await _prepare(bank, step_up=True)
    task = _start(bank, apps, op_id, exp, plan, otp=True)
    d = await apps.dialog()
    wrong = "000000" if FIXED_OTP != "000000" else "999999"
    for _ in range(3):
        d = await apps.act(d, "confirm", otp=wrong)
    assert d["closed_status"] == "OTP_LOCKED"
    assert (await task).status is OutcomeStatus.OTP_LOCKED


async def test_intent_mismatch_rejected(env: tuple[BankClient, LiveApps]) -> None:
    bank, apps = env
    op_id, exp, plan = await _prepare(bank)
    out = await _start(bank, apps, op_id, exp.model_copy(update={"amount": "0.02"}), plan)
    assert out.status is OutcomeStatus.INTENT_MISMATCH
    assert (await bank.get_operation(op_id)).status is OperationStatus.CANCELLED


async def test_executor_whoami_matches_agent_me(env: tuple[BankClient, LiveApps]) -> None:
    """执行器令牌的身份由澜台直接告诉执行器，与同一次签发的 Agent 令牌一致。"""
    from datetime import datetime

    from pydantic import SecretStr

    from aurix_executor.exec_client import ExecClient
    from aurix_executor.intake import check_exec_identity

    bank, _ = env
    me = (await bank.call("get_me")).data
    client = ExecClient(RuntimeSettings().bank_base_url)
    try:
        ident = check_exec_identity((await client.whoami(SecretStr(EXECUTOR_TOKEN))).data, GRANT_ID)
    finally:
        await client.aclose()
    assert ident.grant_id == me["grant_id"] == GRANT_ID
    assert ident.user_id == me["user_id"]
    assert ident.issued_at == datetime.fromisoformat(me["token_issued_at"])
    assert ident.expires_at == datetime.fromisoformat(me["token_expires_at"])
