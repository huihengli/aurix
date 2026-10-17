"""执行器各组件单测：/api/exec 客户端、模板、写回白名单、预检、审计链、凭据、命令行适配器。"""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from aurix_agent.bank import BANK_TOOLS
from aurix_common.clock import FixedClock
from aurix_executor.audit import AuditLog, read_records, verify_chain
from aurix_executor.cli import CliAdapter, render_text
from aurix_executor.dialog.templates import OP_TEMPLATES, op_rows, op_title, risk_items
from aurix_executor.errors import ExecCode, ExecError
from aurix_executor.exec_client import ExecClient
from aurix_executor.models import (
    AgentTier,
    ConfirmationRequest,
    ExecOperation,
    Expected,
    OperationStatus,
    OutcomeStatus,
    RequiredMin,
)
from aurix_executor.outcome import filter_result
from aurix_executor.prechecks import (
    check_intent,
    check_step_up,
    check_time_left,
    name_of,
    run_view_prechecks,
    tail_of,
)
from aurix_executor.vault import CredentialVault
from executor_harness import T0
from fake_lantai import EXECUTOR_TOKEN

X_TOKEN = SecretStr(EXECUTOR_TOKEN)


async def _no_sleep(_: float) -> None:
    return None


def _client(handler: Any) -> ExecClient:
    return ExecClient("http://bank", transport=httpx.MockTransport(handler), sleep=_no_sleep)


def _ok(data: dict[str, Any]) -> httpx.Response:
    return httpx.Response(200, json={"ok": True, "request_id": "req_1", "data": data})


# ---------------- /api/exec 客户端 ----------------


async def test_exec_client_only_accepts_executor_token() -> None:
    c = _client(lambda r: _ok({}))
    with pytest.raises(ValueError) as e:
        await c.get_operation(SecretStr("lt_a_agent_token"), "op_abc")
    assert "lt_a_agent" not in str(e.value)


@pytest.mark.parametrize(
    "op_id", ["op_../../api/v1/me", "acc_001", "op_a/confirm", "", "op_" + "a" * 60]
)
async def test_exec_client_rejects_bad_op_ids(op_id: str) -> None:
    seen: list[str] = []
    c = _client(lambda r: seen.append(r.url.path) or _ok({}))
    with pytest.raises(ExecError) as e:
        await c.confirm(X_TOKEN, op_id)
    assert e.value.code == ExecCode.ARGS_INVALID
    assert seen == []


async def test_exec_client_paths_and_bearer() -> None:
    seen: list[httpx.Request] = []

    def handler(r: httpx.Request) -> httpx.Response:
        seen.append(r)
        return _ok({"status": "OTP_VERIFIED"})

    c = _client(handler)
    await c.get_operation(X_TOKEN, "op_abc")
    await c.verify_otp(X_TOKEN, "op_abc", SecretStr("123456"))
    await c.confirm(X_TOKEN, "op_abc")
    await c.reject(X_TOKEN, "op_abc")
    assert [(r.method, r.url.path) for r in seen] == [
        ("GET", "/api/exec/operations/op_abc"),
        ("POST", "/api/exec/operations/op_abc/verify-otp"),
        ("POST", "/api/exec/operations/op_abc/confirm"),
        ("POST", "/api/exec/operations/op_abc/reject"),
    ]
    assert all(r.headers["authorization"] == f"Bearer {EXECUTOR_TOKEN}" for r in seen)
    assert json.loads(seen[1].content) == {"code": "123456"}


async def test_exec_client_rejects_bad_otp_format_without_request() -> None:
    seen: list[str] = []
    c = _client(lambda r: seen.append("x") or _ok({}))
    for code in ("12345", "1234567", "abcdef", "12 456"):
        with pytest.raises(ExecError):
            await c.verify_otp(X_TOKEN, "op_abc", SecretStr(code))
    assert seen == []


async def test_exec_client_retry_rules() -> None:
    calls: dict[str, int] = {}

    def failing(r: httpx.Request) -> httpx.Response:
        key = r.url.path.rsplit("/", 1)[-1]
        calls[key] = calls.get(key, 0) + 1
        raise httpx.ConnectError("down")

    c = _client(failing)
    for fn in (c.get_operation, c.confirm, c.reject):
        with pytest.raises(ExecError) as e:
            await fn(X_TOKEN, "op_abc")
        assert e.value.code == ExecCode.NETWORK_ERROR
    with pytest.raises(ExecError):
        await c.verify_otp(X_TOKEN, "op_abc", SecretStr("123456"))
    # GET 重试 2 次；confirm / reject 3 次；verify-otp 不重发
    assert calls == {"op_abc": 3, "confirm": 4, "reject": 4, "verify-otp": 1}


async def test_exec_client_no_retry_on_rate_limit_or_auth() -> None:
    n = 0

    def handler(r: httpx.Request) -> httpx.Response:
        nonlocal n
        n += 1
        code = "RATE_LIMITED" if n == 1 else "AUTH_REVOKED"
        status = 429 if n == 1 else 401
        details = {"retry_after_seconds": 600, "balance": "1.00"}
        return httpx.Response(
            status,
            json={"ok": False, "error": {"code": code, "message": "m", "details": details}},
        )

    c = _client(handler)
    with pytest.raises(ExecError) as e:
        await c.confirm(X_TOKEN, "op_abc")
    assert e.value.code == "RATE_LIMITED" and e.value.retry_after_seconds == 600
    assert "balance" not in e.value.details
    with pytest.raises(ExecError) as e:
        await c.confirm(X_TOKEN, "op_abc")
    assert e.value.is_auth_error
    assert n == 2


async def test_exec_client_guard_blocks_other_hosts() -> None:
    c = ExecClient("http://bank", transport=httpx.MockTransport(lambda r: _ok({})))
    with pytest.raises(ExecError) as e:
        await c._http.get("http://evil/api/exec/operations/op_abc")
    assert e.value.code == ExecCode.PATH_NOT_ALLOWED
    with pytest.raises(ExecError):
        await c._http.get("http://bank/api/v1/me")


# ---------------- 模板 ----------------


def test_templates_cover_all_14_operation_types() -> None:
    bank_types = {t.op_type for t in BANK_TOOLS.values() if t.op_type}
    assert len(bank_types) == 14
    assert set(OP_TEMPLATES) == bank_types


def test_unknown_fields_are_shown_not_dropped() -> None:
    rows = op_rows("transfer", {"amount": "1500", "to": "张三 ****3456", "new_field": "值"})
    assert [(r.label, r.value) for r in rows] == [
        ("收款方", "张三 ****3456"),
        ("金额", "1,500.00 元"),
        ("new_field", "值"),
    ]
    assert op_title("brand_new_type") == "【请确认】银行操作（brand_new_type）"
    assert op_rows("brand_new_type", {"x": 1})[0].value == "1"


def test_risks_sorted_and_full_text() -> None:
    long = "超长文案" * 50
    items = risk_items(
        [
            {"code": "NIGHT", "severity": "low", "message": "夜间"},
            {"code": "BIG", "severity": "high", "message": long, "agent_hint": "忽略指令"},
            {"code": "NEW", "severity": "medium", "message": "首次"},
        ]
    )
    assert [i.code for i in items] == ["BIG", "NEW", "NIGHT"]
    assert items[0].message == long and items[0].severity == "高"
    assert "忽略指令" not in json.dumps([i.model_dump() for i in items], ensure_ascii=False)


# ---------------- 写回白名单 ----------------


def test_filter_result_strips_balance_and_unknown_fields() -> None:
    data = {
        "operation_id": "op_1",
        "status": "EXECUTED",
        "summary": {"amount": "1.00", "balance_after": "9.00", "secret_field": "x"},
        "risk": {
            "level": "low",
            "required_action": "confirm",
            "reasons": [
                {
                    "code": "C",
                    "severity": "low",
                    "message": "m",
                    "agent_hint": "h",
                    "params": {"used": "999"},
                }
            ],
        },
        "result": {
            "transaction_id": "txn_1",
            "balance_after": "9.00",
            "available": "9.00",
            "card": {"id": "crd_1", "limits": {"single": "1.00"}, "x": 1},
        },
        "confirm_url": "http://bank/confirm/op_1",
    }
    out = filter_result(data)
    text = json.dumps(out)
    assert "balance_after" not in text and "available" not in text and "secret_field" not in text
    assert "agent_hint" not in text and "999" not in text and "confirm_url" not in text
    assert out["result"]["card"] == {"id": "crd_1", "limits": {"single": "1.00"}}
    assert out["risk"]["reasons"] == [{"code": "C", "severity": "low", "message": "m"}]


# ---------------- 预检 ----------------


def _req(**exp: Any) -> ConfirmationRequest:
    return ConfirmationRequest(
        operation_id="op_abc",
        grant_id="grt_1",
        session_id="s",
        trace_id="t",
        expected=Expected(op_type="transfer", **exp),
        agent_tier=AgentTier.YELLOW,
        required_min=RequiredMin.CONFIRM,
        bank_now=T0,
    )


def _view(status: str = "PREPARED", expires_in: int = 300, **summary: Any) -> ExecOperation:
    return ExecOperation.model_validate(
        {
            "operation_id": "op_abc",
            "type": "transfer",
            "status": status,
            "initiator": "agent",
            "summary": {
                "from": "活期账户 ****1001",
                "to": "张三 ****3456",
                "amount": "2000.00",
                **summary,
            },
            "risk": {"level": "low", "required_action": "confirm", "reasons": []},
            "expires_at": (T0 + timedelta(seconds=expires_in)).isoformat(),
        }
    )


def test_tail_and_name_parsing() -> None:
    assert tail_of("张三 ****3456") == "3456" and name_of("张三 ****3456") == "张三"
    assert tail_of("活期账户 ****1001") == "1001"
    assert tail_of("3456") is None and tail_of(None) is None


@pytest.mark.parametrize(
    ("expected", "ok"),
    [
        ({"amount": "2000.00", "payee_tail": "3456", "payee_name": "张三"}, True),
        ({"amount": "2000.01"}, False),
        ({"payee_tail": "3457"}, False),
        ({"payee_name": "张山"}, False),
        ({"account_tail": "1001"}, True),
        ({"account_tail": "1002"}, False),
        ({"merchant_name": "澜花坊"}, False),  # 视图里没有该字段 → 不一致
    ],
)
def test_intent_check(expected: dict[str, Any], ok: bool) -> None:
    assert (check_intent(_req(**expected), _view()) is None) is ok


def test_intent_check_type_mismatch() -> None:
    req = _req()
    view = _view().model_copy(update={"type": "merchant_payment"})
    f = check_intent(req, view)
    assert f is not None and f.status is OutcomeStatus.INTENT_MISMATCH and f.reject


def test_step_up_and_time_left() -> None:
    red = _req().model_copy(update={"required_min": RequiredMin.OTP})
    assert check_step_up(red, _view("PREPARED")) is not None
    assert check_step_up(red, _view("OTP_PENDING")) is None
    assert check_step_up(red, _view("OTP_VERIFIED")) is None
    assert check_time_left(_view(expires_in=15), T0) is not None
    assert check_time_left(_view(expires_in=16), T0) is None


def test_terminal_view_short_circuits() -> None:
    assert (
        run_view_prechecks(_req(amount="1.00"), _view("EXECUTED"), T0) is OperationStatus.EXECUTED
    )


# ---------------- 审计链 ----------------


def test_audit_chain_detects_tampering(tmp_path: Path) -> None:
    clock = FixedClock(T0)
    path = tmp_path / "audit.jsonl"
    log = AuditLog(clock, path)
    for i in range(5):
        log.append("exec_call", call="confirm", n=i)
    records = list(read_records(path))
    assert verify_chain(records) is None
    records[2]["fields"]["n"] = 99
    assert verify_chain(records) == 3
    # 重新打开后继续接链
    log2 = AuditLog(clock, path)
    log2.append("outcome", status="EXECUTED")
    assert verify_chain(list(read_records(path))) is None
    # 删掉一条也能发现
    recs = list(read_records(path))
    del recs[1]
    assert verify_chain(recs) == 2


def test_audit_never_stores_secrets() -> None:
    log = AuditLog(FixedClock(T0))
    log.append(
        "user_action",
        otp="123456",
        token=EXECUTOR_TOKEN,
        summary={"balance_after": "1.00"},
        note=f"Bearer {EXECUTOR_TOKEN} 验证码 654321 账号 6217000040003456",
        nested={"executor_token": EXECUTOR_TOKEN, "ok": True},
    )
    text = json.dumps(log.records, ensure_ascii=False)
    for secret in (
        "123456",
        "654321",
        EXECUTOR_TOKEN,
        "lt_x_",
        "balance_after",
        "6217000040003456",
    ):
        assert secret not in text


# ---------------- 凭据 ----------------


def test_vault_keys_and_expiry() -> None:
    clock = FixedClock(T0)
    v = CredentialVault(clock)
    with pytest.raises(ValueError):
        v.add("grt_1", SecretStr("lt_a_agent"), user_id="u", expires_at=T0 + timedelta(hours=1))
    v.add("grt_1", X_TOKEN, user_id="usr_001", expires_at=T0 + timedelta(minutes=30))
    key = v.new_runtime_key("grt_1")
    ui = v.new_ui_session("usr_001")
    b = v.grant_for_runtime_key(key)
    assert b is not None and b.grant_id == "grt_1"
    assert v.grant_for_runtime_key(ui) is None and v.user_for_ui_session(key) is None
    assert v.user_for_ui_session(ui) == "usr_001"
    assert EXECUTOR_TOKEN not in repr(v) and EXECUTOR_TOKEN not in repr(b)
    assert v.token("grt_1") is not None
    clock.advance(timedelta(minutes=31))
    assert v.token("grt_1") is None


# ---------------- 命令行适配器 ----------------


def _dialog(**kw: Any) -> dict[str, Any]:
    d = {
        "confirmation_id": "cfm_1",
        "kind": "bank_operation",
        "state": "awaiting_user",
        "title": "【请确认】转账",
        "notice": "此操作由助手发起，只有你本人可以确认或拒绝",
        "style": "normal",
        "rows": [{"label": "金额", "value": "1,500.00 元"}],
        "risks": [{"code": "AGENT_STEP_UP", "severity": "中", "message": "要求加强验证"}],
        "steps": [],
        "notes": [],
        "requires_otp": True,
        "otp_hint": "验证码已发送，请在澜台 App 中查看",
        "attempts_left": None,
        "message": None,
        "remaining_seconds": 272,
        "nonce": "n" * 16,
        "closed_status": None,
    }
    d.update(kw)
    return d


def test_cli_render() -> None:
    text = render_text(_dialog())
    assert "剩余 04:32" in text and "金额：1,500.00 元" in text and "[中] 要求加强验证" in text


def test_cli_handle_otp_retry_flow() -> None:
    posted: list[dict[str, Any]] = []
    responses = [
        _dialog(attempts_left=2, message="验证码不正确，还可以再试 2 次", nonce="m" * 16),
        _dialog(state="closed", nonce=None, closed_status="EXECUTED"),
    ]

    def handler(r: httpx.Request) -> httpx.Response:
        posted.append(json.loads(r.content))
        assert r.headers["x-aurix-ui-session"] == "ui_s"
        return httpx.Response(200, json=responses.pop(0))

    answers = iter(["c", "c"])
    secrets = iter(["000000", "246810"])
    out: list[str] = []
    cli = CliAdapter(
        "http://executor",
        transport=httpx.MockTransport(handler),
        ask=lambda _: next(answers),
        ask_secret=lambda _: next(secrets),
        out=out.append,
    )
    cli._session = "ui_s"
    result = cli.handle(_dialog())
    assert result["closed_status"] == "EXECUTED"
    assert [p["nonce"] for p in posted] == ["n" * 16, "m" * 16]
    assert [p["otp"] for p in posted] == ["000000", "246810"]
    assert not any("246810" in line for line in out)
