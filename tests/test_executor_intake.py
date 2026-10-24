"""授权接入、运行时凭据转交与执行器重启恢复。"""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
from pydantic import SecretStr

from aurix_agent.confirm_client import ConfirmClient, Expected, OutcomeStatus
from aurix_agent.runtime.app import create_app as create_runtime
from aurix_common.clock import FixedClock
from aurix_common.config import ExecutorSettings, RuntimeSettings
from aurix_common.link import sign
from aurix_executor.app import ExecutorState
from aurix_executor.app import create_app as create_executor
from aurix_executor.intake import (
    ExecIdentity,
    HttpRuntimeLink,
    IntakeError,
    RuntimeCredentialInfo,
)
from executor_harness import LINK_KEY, T0, harness
from fake_lantai import AGENT_TOKEN, EXECUTOR_TOKEN, GRANT_ID, TEST_OTP, FakeLantai

_IDENT = ExecIdentity(
    token_kind="executor_token",
    user_id="usr_001",
    grant_id=GRANT_ID,
    scopes=["confirm", "otp"],
    issued_at=T0,
    expires_at=T0.replace(hour=23),
)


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


def _form(**over: str) -> dict[str, str]:
    return {
        "grant_id": GRANT_ID,
        "agent_token": AGENT_TOKEN,
        "executor_token": EXECUTOR_TOKEN,
        **over,
    }


async def test_executor_verifies_its_own_token_before_handing_over_agent_token() -> None:
    """执行器令牌无效：Agent 令牌根本不交给运行时。"""
    async with harness(authorize=False) as h:
        r = await h.user.post("/ui/authorize", json=_form(executor_token="lt_x_wrong"))
        assert r.status_code == 400 and r.json()["code"] == "AUTH_INVALID"
        assert not any(p == "/api/v1/me" for _, p in h.bank.calls)
        assert h.credentials.current() is None and h.executor.vault.get(GRANT_ID) is None


async def test_executor_token_must_belong_to_the_pasted_grant() -> None:
    async with harness(authorize=False) as h:
        h.bank.exec_identity_override = {"grant_id": "grt_other01"}
        r = await h.user.post("/ui/authorize", json=_form())
        assert r.status_code == 400 and r.json()["code"] == "GRANT_MISMATCH"
        assert not any(p == "/api/v1/me" for _, p in h.bank.calls)
        assert h.credentials.current() is None


async def test_two_tokens_must_come_from_one_issuance_of_one_user() -> None:
    """执行器令牌与 Agent 令牌身份不一致（不同用户、不同签发）：两枚令牌都丢弃。"""
    for override in (
        {"user_id": "usr_009"},
        {"issued_at": (T0 - timedelta(hours=1)).isoformat()},
    ):
        async with harness(authorize=False) as h:
            h.bank.exec_identity_override = override
            r = await h.user.post("/ui/authorize", json=_form())
            assert r.status_code == 400 and r.json()["code"] == "IDENTITY_MISMATCH", override
            assert h.credentials.current() is None
            assert h.executor.vault.get(GRANT_ID) is None


async def test_executor_scope_and_kind_checked() -> None:
    for override, code in (
        ({"token_kind": "agent_token"}, "TOKEN_KIND_INVALID"),
        ({"scopes": ["confirm", "otp", "read"]}, "SCOPE_INVALID"),
    ):
        async with harness(authorize=False) as h:
            h.bank.exec_identity_override = override
            r = await h.user.post("/ui/authorize", json=_form())
            assert r.json()["code"] == code


async def test_runtime_credentials_endpoint_guards() -> None:
    bank = FakeLantai(FixedClock(T0))
    app = create_runtime(
        RuntimeSettings(  # type: ignore[call-arg]
            _env_file=None,
            bank_base_url="http://bank",
            internal_link_key=LINK_KEY,
            runtime_allowed_hosts=["rt"],
        ),
        clock=FixedClock(T0),
        bank_transport=httpx.MockTransport(bank),
    )
    key = SecretStr(LINK_KEY)
    issued = bank.token_issued_at
    assert issued is not None
    good = {
        "agent_token": AGENT_TOKEN,
        "grant_id": GRANT_ID,
        "runtime_key": "rk_abc",
        # 执行器用执行器令牌核验出的身份
        "expected_user_id": "usr_001",
        "issued_at": issued.isoformat(),
        "expires_at": bank._expires().isoformat(),
    }

    def signed(body: dict[str, Any], k: SecretStr = key) -> dict[str, Any]:
        raw = json.dumps(body).encode()
        return {"content": raw, "headers": {"Content-Type": "application/json", **sign(k, raw)}}

    remote = httpx.ASGITransport(app=app, client=("10.0.0.8", 1234))
    async with httpx.AsyncClient(transport=remote, base_url="http://rt") as c:
        assert (await c.post("/internal/credentials", **signed(good))).status_code == 403
    local = httpx.ASGITransport(app=app, client=("127.0.0.1", 1234))
    async with httpx.AsyncClient(transport=local, base_url="http://rt") as c:
        # 没签名 / 签名密钥不对 / 签名后改了内容：一律拒绝
        assert (await c.post("/internal/credentials", json=good)).status_code == 401
        wrong = SecretStr("another-link-key-0123456789abcdefghij")
        assert (await c.post("/internal/credentials", **signed(good, wrong))).status_code == 401
        req = signed(good)
        req["content"] = req["content"].replace(b"rk_abc", b"rk_xyz")
        assert (await c.post("/internal/credentials", **req)).status_code == 401
        r = await c.post("/internal/credentials", **signed({**good, "agent_token": EXECUTOR_TOKEN}))
        assert r.status_code == 400 and r.json()["code"] == "TOKEN_KIND_INVALID"
        r = await c.post("/internal/credentials", **signed({**good, "runtime_key": "x"}))
        assert r.status_code == 400
        # 用户填的授权编号与令牌不符；两枚令牌不是同一次签发 / 不属于同一用户：一律拒绝
        r = await c.post("/internal/credentials", **signed({**good, "grant_id": "grt_other"}))
        assert r.json()["code"] == "GRANT_MISMATCH"
        r = await c.post("/internal/credentials", **signed({**good, "expected_user_id": "usr_009"}))
        assert r.json()["code"] == "IDENTITY_MISMATCH"
        later = (issued + timedelta(minutes=1)).isoformat()
        r = await c.post("/internal/credentials", **signed({**good, "issued_at": later}))
        assert r.json()["code"] == "IDENTITY_MISMATCH"
        assert app.state.credentials.current() is None
        ok = signed(good)
        r = await c.post("/internal/credentials", **ok)
        assert r.status_code == 200 and r.json()["user_id"] == "usr_001"
        # 重放同一个签名请求
        assert (await c.post("/internal/credentials", **ok)).status_code == 401
    # Host 不在白名单（DNS rebinding）：连签名都不看
    async with httpx.AsyncClient(transport=local, base_url="http://evil.example") as c:
        assert (await c.post("/internal/credentials", **signed(good))).status_code == 400
    assert not any(p.startswith("/api/exec") for _, p in bank.calls)


async def test_runtime_refuses_handoff_without_link_key() -> None:
    app = create_runtime(
        RuntimeSettings(_env_file=None, runtime_allowed_hosts=["rt"]),  # type: ignore[call-arg]
        clock=FixedClock(T0),
    )
    local = httpx.ASGITransport(app=app, client=("127.0.0.1", 1234))
    async with httpx.AsyncClient(transport=local, base_url="http://rt") as c:
        r = await c.post("/internal/credentials", json={"agent_token": AGENT_TOKEN})
        assert r.status_code == 503 and r.json()["code"] == "LINK_KEY_MISSING"


async def test_simple_cross_site_posts_rejected() -> None:
    """text/plain 等不触发 CORS 预检的"简单请求"一律 415，执行器和运行时都一样。"""
    async with harness() as h:
        form = json.dumps(
            {"grant_id": GRANT_ID, "agent_token": AGENT_TOKEN, "executor_token": EXECUTOR_TOKEN}
        )
        for ctype in ("text/plain", "application/x-www-form-urlencoded", "multipart/form-data"):
            r = await h.executor_http.post(
                "/ui/authorize", content=form, headers={"Content-Type": ctype}
            )
            assert r.status_code == 415, ctype
        r = await h.executor_http.post("/confirmations", content="{}")
        assert r.status_code == 415
        evil = httpx.AsyncClient(
            base_url="http://attacker.example", transport=h.executor_http._transport
        )
        assert (await evil.get("/ui/dialogs")).status_code == 400
        await evil.aclose()


async def test_executor_refuses_authorize_without_link_key() -> None:
    link = HttpRuntimeLink("http://rt", None, transport=httpx.MockTransport(lambda r: None))  # type: ignore[arg-type, return-value]
    try:
        await link.deliver(SecretStr(AGENT_TOKEN), GRANT_ID, "rk_1", _IDENT)
    except IntakeError as e:
        assert e.code == "LINK_KEY_MISSING"
    else:
        raise AssertionError("应当失败")


async def test_runtime_link_maps_errors() -> None:
    def down(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("x")

    link = HttpRuntimeLink("http://rt", SecretStr(LINK_KEY), transport=httpx.MockTransport(down))
    try:
        await link.deliver(SecretStr(AGENT_TOKEN), GRANT_ID, "rk_1", _IDENT)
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
        self, agent_token: SecretStr, grant_id: str, runtime_key: str, expected: ExecIdentity
    ) -> RuntimeCredentialInfo:
        """运行时核验结果与执行器核验出的身份一致（正常情况）。"""
        return RuntimeCredentialInfo(
            user_id=expected.user_id,
            grant_id=expected.grant_id,
            scopes=["read"],
            issued_at=expected.issued_at,
            expires_at=expected.expires_at,
        )


def _executor(
    clock: FixedClock, bank: FakeLantai, data_dir: Path
) -> tuple[ExecutorState, httpx.AsyncClient]:
    app = create_executor(
        ExecutorSettings(  # type: ignore[call-arg]
            _env_file=None,
            bank_base_url="http://bank",
            executor_allowed_hosts=["ex"],
            executor_ui_host="ex",
        ),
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
