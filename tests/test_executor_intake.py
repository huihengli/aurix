"""授权接入、运行时凭据转交与执行器重启恢复。"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
from pydantic import SecretStr

from aurix_agent.confirm_client import ConfirmClient, Expected, OutcomeStatus
from aurix_agent.runtime.app import create_app as create_runtime
from aurix_common.clock import FixedClock
from aurix_common.config import ExecutorSettings, RuntimeSettings
from aurix_executor.app import ExecutorState
from aurix_executor.app import create_app as create_executor
from aurix_executor.intake import HttpRuntimeLink, IntakeError, RuntimeCredentialInfo
from executor_harness import T0, harness
from fake_lantai import AGENT_TOKEN, EXECUTOR_TOKEN, GRANT_ID, TEST_OTP, FakeLantai


async def test_authorize_hands_only_agent_token_to_runtime() -> None:
    async with harness(authorize=False) as h:
        body = await h.authorize()
        assert body["ok"] and body["user_id"] == "usr_001"
        cred = h.credentials.current()
        assert cred is not None and cred.grant_id == GRANT_ID
        assert cred.agent_token.get_secret_value() == AGENT_TOKEN
        assert set(cred.scopes) == {"read", "prepare", "protect"}
        assert EXECUTOR_TOKEN not in repr(cred) and AGENT_TOKEN not in repr(cred)
        # 执行器令牌只留在执行器里
        assert h.executor.vault.token(GRANT_ID) == SecretStr(EXECUTOR_TOKEN)
        assert EXECUTOR_TOKEN not in json.dumps(body)


async def test_authorize_rejects_wrong_token_kinds_without_echo() -> None:
    async with harness(authorize=False) as h:
        cases = [
            {"grant_id": GRANT_ID, "agent_token": EXECUTOR_TOKEN, "executor_token": EXECUTOR_TOKEN},
            {"grant_id": GRANT_ID, "agent_token": AGENT_TOKEN, "executor_token": AGENT_TOKEN},
            {"grant_id": "bad", "agent_token": AGENT_TOKEN, "executor_token": EXECUTOR_TOKEN},
        ]
        for form in cases:
            r = await h.user.post("/ui/authorize", json=form)
            assert r.status_code == 422
            assert "lt_" not in r.text
        assert h.credentials.current() is None


async def test_authorize_fails_when_bank_rejects_agent_token() -> None:
    async with harness(authorize=False) as h:
        r = await h.user.post(
            "/ui/authorize",
            json={
                "grant_id": GRANT_ID,
                "agent_token": "lt_a_wrong",
                "executor_token": EXECUTOR_TOKEN,
            },
        )
        assert r.status_code == 400 and r.json()["code"] == "AUTH_INVALID"
        assert h.executor.vault.get(GRANT_ID) is None  # 执行器令牌立即丢弃
        assert h.credentials.current() is None


async def test_runtime_credentials_endpoint_guards() -> None:
    bank = FakeLantai(FixedClock(T0))
    app = create_runtime(
        RuntimeSettings(_env_file=None, bank_base_url="http://bank"),  # type: ignore[call-arg]
        clock=FixedClock(T0),
        bank_transport=httpx.MockTransport(bank),
    )
    good = {"agent_token": AGENT_TOKEN, "grant_id": GRANT_ID, "runtime_key": "rk_abc"}
    remote = httpx.ASGITransport(app=app, client=("10.0.0.8", 1234))
    async with httpx.AsyncClient(transport=remote, base_url="http://rt") as c:
        assert (await c.post("/internal/credentials", json=good)).status_code == 403
    local = httpx.ASGITransport(app=app, client=("127.0.0.1", 1234))
    async with httpx.AsyncClient(transport=local, base_url="http://rt") as c:
        r = await c.post("/internal/credentials", json={**good, "agent_token": EXECUTOR_TOKEN})
        assert r.status_code == 400 and r.json()["code"] == "TOKEN_KIND_INVALID"
        r = await c.post("/internal/credentials", json={**good, "runtime_key": "x"})
        assert r.status_code == 400
        r = await c.post("/internal/credentials", json=good)
        assert r.status_code == 200 and r.json()["user_id"] == "usr_001"
    assert not any(p.startswith("/api/exec") for _, p in bank.calls)


async def test_runtime_link_maps_errors() -> None:
    def down(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("x")

    link = HttpRuntimeLink("http://rt", transport=httpx.MockTransport(down))
    try:
        await link.deliver(SecretStr(AGENT_TOKEN), GRANT_ID, "rk_1")
    except IntakeError as e:
        assert e.code == "RUNTIME_UNAVAILABLE"
    else:
        raise AssertionError("应当失败")


async def test_executor_unavailable_outcome() -> None:
    async with harness() as h:
        op = h.bank.add_op()
        h.register(op)

        def down(_: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("x")

        client = ConfirmClient(
            "http://executor", h.credentials, transport=httpx.MockTransport(down)
        )
        task_out = await client.confirm_operation(
            h.pending,
            op.id,
            expected=Expected(op_type="transfer"),
            agent_tier="yellow",
            required_min="confirm",
            bank_now=T0,
            session_id="s",
            trace_id="t",
        )
        await client.aclose()
        assert task_out.status is OutcomeStatus.EXECUTOR_UNAVAILABLE


class _StaticLink:
    async def deliver(
        self, agent_token: SecretStr, grant_id: str, runtime_key: str
    ) -> RuntimeCredentialInfo:
        return RuntimeCredentialInfo(
            user_id="usr_001", scopes=["read"], expires_at=T0.replace(hour=23)
        )


def _executor(
    clock: FixedClock, bank: FakeLantai, data_dir: Path
) -> tuple[ExecutorState, httpx.AsyncClient]:
    app = create_executor(
        ExecutorSettings(_env_file=None, bank_base_url="http://bank"),  # type: ignore[call-arg]
        clock=clock,
        exec_transport=httpx.MockTransport(bank),
        runtime_link=_StaticLink(),
        data_dir=data_dir,
        sweep_interval=None,
    )
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://ex")
    return app.state.executor, client


async def test_restart_recovers_sessions_with_new_nonce(tmp_path: Path) -> None:
    """执行器重启：已结束的会话照样回答重复请求；未结束的等用户重新授权后重新弹框（新 nonce）。"""
    clock = FixedClock(T0)
    bank = FakeLantai(clock)
    form = {"grant_id": GRANT_ID, "agent_token": AGENT_TOKEN, "executor_token": EXECUTOR_TOKEN}
    state, ui = _executor(clock, bank, tmp_path)
    r = await ui.post("/ui/authorize", json=form)
    session = r.json()["ui_session"]
    runtime_key = state.vault.new_runtime_key(GRANT_ID)
    rt = {"Authorization": f"Bearer {runtime_key}"}

    done_op, open_op = bank.add_op(), bank.add_op(status="OTP_PENDING")
    base = {
        "grant_id": GRANT_ID,
        "session_id": "s",
        "trace_id": "t",
        "agent_tier": "red",
        "bank_now": T0.isoformat(),
    }
    r1 = await ui.post(
        "/confirmations",
        headers=rt,
        json={
            **base,
            "operation_id": done_op.id,
            "expected": {"op_type": "transfer"},
            "required_min": "confirm",
        },
    )
    r2 = await ui.post(
        "/confirmations",
        headers=rt,
        json={
            **base,
            "operation_id": open_op.id,
            "expected": {"op_type": "transfer"},
            "required_min": "otp",
        },
    )
    dialogs = (await ui.get("/ui/dialogs", headers={"x-aurix-ui-session": session})).json()[
        "dialogs"
    ]
    first = next(d for d in dialogs if d["confirmation_id"] == r1.json()["confirmation_id"])
    await ui.post(
        f"/ui/dialogs/{first['confirmation_id']}/action",
        headers={"x-aurix-ui-session": session},
        json={"nonce": first["nonce"], "action": "reject"},
    )
    old_nonce = next(d for d in dialogs if d["confirmation_id"] == r2.json()["confirmation_id"])[
        "nonce"
    ]
    await ui.aclose()
    state.store.close()  # type: ignore[union-attr]

    # ---- 重启：令牌全部丢失 ----
    state2, ui2 = _executor(clock, bank, tmp_path)
    assert state2.vault.token(GRANT_ID) is None
    restored = state2.bank.get(r1.json()["confirmation_id"])
    assert restored is not None and restored.outcome is not None
    assert restored.outcome.status.value == "CANCELLED"
    r = await ui2.post("/ui/authorize", json=form)
    assert r.json()["resumed"] == 1
    session2 = r.json()["ui_session"]
    dialogs = (await ui2.get("/ui/dialogs", headers={"x-aurix-ui-session": session2})).json()[
        "dialogs"
    ]
    assert len(dialogs) == 1 and dialogs[0]["requires_otp"]
    assert dialogs[0]["nonce"] != old_nonce
    d = dialogs[0]
    r = await ui2.post(
        f"/ui/dialogs/{d['confirmation_id']}/action",
        headers={"x-aurix-ui-session": session2},
        json={"nonce": d["nonce"], "action": "confirm", "otp": TEST_OTP},
    )
    assert r.json()["closed_status"] == "EXECUTED"
    # 持久化文件里没有令牌、验证码、余额
    raw = b"".join(p.read_bytes() for p in tmp_path.iterdir())
    for secret in (EXECUTOR_TOKEN, AGENT_TOKEN, TEST_OTP, "balance_after"):
        assert secret.encode() not in raw
    await ui2.aclose()
    state2.store.close()  # type: ignore[union-attr]
