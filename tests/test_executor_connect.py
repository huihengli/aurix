"""一键授权（授权码 + PKCE）：执行器的发起、回调、兑换，以及各种应当被拒绝的情形。"""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from aurix_agent.runtime.app import create_app as create_runtime
from aurix_common.config import ExecutorSettings, RuntimeSettings
from aurix_common.redact import redact
from aurix_executor.app import UI_COOKIE
from aurix_executor.app import create_app as create_executor
from aurix_executor.connect import ATTEMPT_TTL_SECONDS, CONNECT_COOKIE, MAX_ATTEMPTS
from aurix_executor.intake import AuthorizeForm
from executor_harness import Harness, harness
from fake_lantai import AGENT_TOKEN, CLIENT_SECRET, CONNECT_CODE, EXECUTOR_TOKEN, GRANT_ID


async def _start(h: Harness, **headers: str) -> dict[str, str]:
    r = await h.user.get("/ui/authorize/start", headers=headers)
    assert r.status_code == 302, r.text
    url = urlsplit(r.headers["location"])
    assert f"{url.scheme}://{url.netloc}{url.path}" == "http://localhost:5172/authorize"
    return {k: v[0] for k, v in parse_qs(url.query).items()}


async def _complete(h: Harness, state: str, *, cookie: bool = False) -> httpx.Response:
    return await h.user.post(
        "/ui/authorize/complete", json={"code": CONNECT_CODE, "state": state, "cookie": cookie}
    )


async def test_connect_exchanges_code_and_hands_over_only_agent_token() -> None:
    async with harness(authorize=False) as h:
        q = await _start(h)
        assert q["client_id"] == "aurix" and q["code_challenge_method"] == "S256"
        assert q["redirect_uri"] == "http://executor:8200/ui/authorize/callback"
        assert "scope" not in q and CLIENT_SECRET not in json.dumps(q)
        r = await _complete(h, q["state"])
        body = r.json()
        assert body["ok"] and body["grant_id"] == GRANT_ID and body["ui_session"]
        assert AGENT_TOKEN not in r.text and EXECUTOR_TOKEN not in r.text
        sent = h.bank.exchanges[0]
        digest = hashlib.sha256(sent["code_verifier"].encode()).digest()
        assert base64.urlsafe_b64encode(digest).rstrip(b"=").decode() == q["code_challenge"]
        assert sent["redirect_uri"] == q["redirect_uri"]
        cred = h.credentials.current()
        assert cred is not None and cred.agent_token.get_secret_value() == AGENT_TOKEN
        token = h.executor.vault.token(GRANT_ID)
        assert token is not None and token.get_secret_value() == EXECUTOR_TOKEN
        assert h.executor.audit.events("authorize")[-1]["fields"]["via"] == "connect"


async def test_start_cookie_is_bound_to_this_browser() -> None:
    async with harness(authorize=False) as h:
        r = await h.user.get("/ui/authorize/start")
        cookie = r.headers["set-cookie"].lower()
        assert f"{CONNECT_COOKIE}=" in cookie and "path=/ui/authorize" in cookie
        assert "httponly" in cookie and "samesite=strict" in cookie


@pytest.mark.parametrize("site", ["cross-site", "same-site"])
async def test_other_pages_cannot_start(site: str) -> None:
    """聊天页、其它网页不能替用户发起（浏览器带的 Sec-Fetch-Site 会如实说明来源）。"""
    async with harness(authorize=False) as h:
        r = await h.user.get("/ui/authorize/start", headers={"Sec-Fetch-Site": site})
        assert r.status_code == 403 and "set-cookie" not in r.headers
        assert (await _start(h, **{"Sec-Fetch-Site": "same-origin"}))["state"]


async def test_code_from_someone_else_is_never_exchanged() -> None:
    """诱导来的授权码（state 对不上，或这个浏览器没有发起过）：直接丢弃，不向澜台兑换。"""
    async with harness(authorize=False) as h:
        q = await _start(h)
        for client, state in ((h.user, "forged-state"), (h.executor_http, q["state"])):
            r = await client.post(
                "/ui/authorize/complete", json={"code": CONNECT_CODE, "state": state}
            )
            assert r.status_code == 400 and r.json()["code"] == "CONNECT_STATE_INVALID"
            assert "ui_session" not in r.text
        # state 猜错一次，这次事务就作废
        assert (await _complete(h, q["state"])).json()["code"] == "CONNECT_STATE_INVALID"
        assert h.bank.exchanges == [] and h.credentials.current() is None


async def test_attempt_is_single_use_and_expires() -> None:
    async with harness(authorize=False) as h:
        q = await _start(h)
        assert (await _complete(h, q["state"])).json()["ok"]
        assert (await _complete(h, q["state"])).json()["code"] == "CONNECT_STATE_INVALID"
        assert len(h.bank.exchanges) == 1  # 同一授权码绝不兑换第二次
        q = await _start(h)
        h.clock.advance(timedelta(seconds=ATTEMPT_TTL_SECONDS))
        assert (await _complete(h, q["state"])).json()["code"] == "CONNECT_STATE_INVALID"
        assert len(h.bank.exchanges) == 1


async def test_network_error_does_not_resend_the_code() -> None:
    async with harness(authorize=False) as h:
        h.bank.fail_before["/api/exec/token"] = 1
        q = await _start(h)
        r = await _complete(h, q["state"])
        assert r.status_code == 400 and r.json()["code"] == "NETWORK_ERROR"
        assert [p for _, p in h.bank.calls].count("/api/exec/token") == 1
        assert h.credentials.current() is None


async def test_bank_rejection_discards_everything() -> None:
    async with harness(authorize=False) as h:
        q = await _start(h)
        r = await h.user.post(
            "/ui/authorize/complete", json={"code": "lt_c_wrong", "state": q["state"]}
        )
        assert r.status_code == 400 and r.json()["code"] == "AUTH_INVALID"
        assert "lt_c_" not in r.text
        assert h.credentials.current() is None and h.executor.vault.get(GRANT_ID) is None


@pytest.mark.parametrize(
    ("override", "code"),
    [
        ({"agent_token": EXECUTOR_TOKEN}, "CONNECT_BAD_RESPONSE"),
        ({"executor_token": AGENT_TOKEN}, "CONNECT_BAD_RESPONSE"),
        ({"grant_id": "grt_other01"}, "GRANT_MISMATCH"),
    ],
)
async def test_issued_tokens_go_through_the_same_checks(
    override: dict[str, str], code: str
) -> None:
    async with harness(authorize=False) as h:
        h.bank.exchange_override = override
        q = await _start(h)
        assert (await _complete(h, q["state"])).json()["code"] == code
        assert h.credentials.current() is None and h.executor.vault.get(GRANT_ID) is None


async def test_ui_cookie_only_when_there_is_no_opener() -> None:
    async with harness(authorize=False) as h:
        q = await _start(h)
        r = await _complete(h, q["state"], cookie=False)
        assert f"{UI_COOKIE}=" not in r.headers.get("set-cookie", "")
        q = await _start(h)
        cookies = (await _complete(h, q["state"], cookie=True)).headers.get_list("set-cookie")
        ui = next(c for c in cookies if c.startswith(f"{UI_COOKIE}="))
        assert "httponly" in ui.lower() and "samesite=strict" in ui.lower()


async def test_attempts_are_bounded() -> None:
    async with harness(authorize=False) as h:
        first = await _start(h)
        for _ in range(MAX_ATTEMPTS):
            await h.executor_http.get("/ui/authorize/start")
        assert (await _complete(h, first["state"])).json()["code"] == "CONNECT_STATE_INVALID"


async def test_session_probe_says_whether_connect_is_available() -> None:
    async with harness(authorize=False) as h:
        assert (await h.user.get("/ui/session")).json() == {"authorized": False, "connect": True}


def _client(settings: ExecutorSettings) -> TestClient:
    return TestClient(
        create_executor(settings, sweep_interval=None, bank_probe_seconds=0),
        base_url="http://127.0.0.1:8200",
        follow_redirects=False,
    )


@pytest.mark.parametrize(
    "over", [{"lantai_client_secret": ""}, {"internal_link_key": ""}], ids=["secret", "link"]
)
def test_disabled_without_secret_or_link_key(over: dict[str, str]) -> None:
    cfg = {"lantai_client_secret": CLIENT_SECRET, "internal_link_key": "k" * 40, **over}
    with _client(ExecutorSettings(_env_file=None, **cfg)) as c:  # type: ignore[arg-type,call-arg]
        assert c.get("/ui/session").json()["connect"] is False
        assert c.get("/ui/authorize/start").status_code == 404
        r = c.post("/ui/authorize/complete", json={"code": "lt_c_x", "state": "s"})
        assert r.status_code == 404


def test_only_the_popup_pages_relax_opener_policy() -> None:
    """COOP 只在一键授权弹窗经过的两页与聊天页放宽，其余保持 same-origin；弹窗页仍不可嵌入。"""
    name = "cross-origin-opener-policy"
    with _client(
        ExecutorSettings(  # type: ignore[call-arg]
            _env_file=None,
            lantai_client_secret=CLIENT_SECRET,  # type: ignore[arg-type]
            internal_link_key="k" * 40,  # type: ignore[arg-type]
        )
    ) as c:
        for path in ("/ui/authorize/start", "/ui/authorize/callback"):
            r = c.get(path)
            assert r.headers[name] == "unsafe-none", path
            assert r.headers["x-frame-options"] == "DENY", path
        for path in ("/", "/ui/app/", "/ui/session", "/ui/dialogs", "/ui/authorize"):
            assert c.get(path).headers[name] == "same-origin", path
    runtime = create_runtime(
        RuntimeSettings(  # type: ignore[call-arg]
            _env_file=None, runtime_allowed_hosts=["localhost"]
        ),
        event_poll_seconds=None,
    )
    with TestClient(runtime, base_url="http://localhost:8100", client=("127.0.0.1", 1)) as rt:
        assert rt.get("/").headers[name] == "same-origin-allow-popups"


def test_client_secret_belongs_to_the_executor_only() -> None:
    assert "lantai_client_secret" not in RuntimeSettings.model_fields
    s = ExecutorSettings(_env_file=None, lantai_client_secret=CLIENT_SECRET)  # type: ignore[arg-type,call-arg]
    assert CLIENT_SECRET not in repr(s)
    for bad in (
        {"lantai_client_secret": "short"},
        {"bank_ui_url": "http://localhost:5172/x"},
        {"bank_ui_url": "javascript:alert(1)"},
        {"bank_ui_url": "http://user@localhost"},
    ):
        with pytest.raises(ValidationError):
            ExecutorSettings(_env_file=None, **bad)  # type: ignore[arg-type,call-arg]


def test_code_in_access_log_is_redacted() -> None:
    line = f'"GET /ui/authorize/callback?code={CONNECT_CODE}&state=abc HTTP/1.1" 200'
    assert CONNECT_CODE not in redact(line)


def test_paste_form_no_longer_needs_grant_id() -> None:
    form = AuthorizeForm.model_validate(
        {"agent_token": AGENT_TOKEN, "executor_token": EXECUTOR_TOKEN}
    )
    assert form.grant_id is None


async def test_paste_without_grant_id_uses_the_bank_verified_one() -> None:
    async with harness(authorize=False) as h:
        r = await h.user.post(
            "/ui/authorize",
            json={"agent_token": AGENT_TOKEN, "executor_token": EXECUTOR_TOKEN},
        )
        assert r.json()["ok"] and r.json()["grant_id"] == GRANT_ID
        assert h.executor.vault.token(GRANT_ID) is not None
