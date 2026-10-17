"""BankClient 单测：用 httpx.MockTransport 模拟澜台，不发真实请求。"""

import json
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import httpx
import pytest

from aurix_agent.bank import (
    BankClient,
    BankError,
    CallContext,
    ErrorCode,
    IdKind,
    OperationStatus,
    RetryPolicy,
    format_money,
    id_kind,
)
from aurix_agent.bank.errors import HTTP_STATUS
from aurix_common.clock import BackendSyncedClock

TOKEN = "lt_a_test_token_abcdef"
PLUS1 = timezone(timedelta(hours=1))

Handler = Callable[[httpx.Request], httpx.Response]


def ok(data: Any, request_id: str = "req_1") -> httpx.Response:
    return httpx.Response(200, json={"ok": True, "request_id": request_id, "data": data})


def fail(
    status: int, code: str, message: str = "", details: dict[str, Any] | None = None
) -> httpx.Response:
    body = {"ok": False, "request_id": "req_e", "error": {"code": code, "message": message}}
    body["error"]["details"] = details or {}  # type: ignore[index]
    return httpx.Response(status, json=body)


def op_view(
    status: str = "PREPARED",
    action: str = "confirm",
    op_id: str = "op_abc123",
    reasons: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "operation_id": op_id,
        "type": "transfer",
        "status": status,
        "initiator": "agent",
        "summary": {"from": "活期账户 ****1001", "to": "李四 ****5678", "amount": "200.00"},
        "risk": {"level": "low", "required_action": action, "reasons": reasons or []},
        "confirm_by": "user_interface",
        "expires_at": "2026-10-12T20:10:00+01:00",
        "created_at": "2026-10-12T20:05:00+01:00",
    }


class FakeBank:
    """按顺序返回预设响应，并记录收到的请求。"""

    def __init__(self, *responses: httpx.Response | Handler | Exception) -> None:
        self.responses = list(responses)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if not self.responses:
            raise AssertionError(f"意外的请求 {request.method} {request.url.path}")
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        if isinstance(r, httpx.Response):
            return r
        return r(request)

    def body(self, i: int = -1) -> Any:
        return json.loads(self.requests[i].content) if self.requests[i].content else None


class Sleeps:
    def __init__(self) -> None:
        self.calls: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)


def make_client(bank: FakeBank, sleeps: Sleeps | None = None, **kw: Any) -> BankClient:
    return BankClient(
        "http://bank",
        TOKEN,
        transport=httpx.MockTransport(bank),
        sleep=sleeps or Sleeps(),
        **kw,
    )


# ---------------- 令牌 ----------------


def test_rejects_executor_token() -> None:
    with pytest.raises(ValueError) as e:
        BankClient("http://bank", "lt_x_secret_exec_token")
    assert "lt_x_secret" not in str(e.value)


@pytest.mark.parametrize("token", ["", "Bearer lt_a_x", "lt_u_session", "sk-abcdefgh"])
def test_rejects_non_agent_token(token: str) -> None:
    with pytest.raises(ValueError):
        BankClient("http://bank", token)


async def test_sends_bearer_token() -> None:
    bank = FakeBank(ok({"user_id": "usr_001"}))
    async with make_client(bank) as c:
        await c.call("get_me")
    assert bank.requests[0].headers["authorization"] == f"Bearer {TOKEN}"
    assert bank.requests[0].url.path == "/api/v1/me"


async def test_set_token_rotates() -> None:
    bank = FakeBank(ok({}), ok({}))
    async with make_client(bank) as c:
        await c.call("get_me")
        c.set_token("lt_a_new_token")
        await c.call("get_me")
        with pytest.raises(ValueError):
            c.set_token("lt_x_exec")
    assert bank.requests[1].headers["authorization"] == "Bearer lt_a_new_token"


# ---------------- 统一响应与错误码 ----------------


async def test_returns_data_and_request_id() -> None:
    bank = FakeBank(ok([{"id": "acc_001"}], request_id="req_77"))
    async with make_client(bank) as c:
        r = await c.call("list_accounts")
    assert r.data == [{"id": "acc_001"}]
    assert r.request_id == "req_77"
    assert r.trust == "external"


@pytest.mark.parametrize(("code", "status"), sorted(HTTP_STATUS.items()))
async def test_all_documented_error_codes(code: ErrorCode, status: int) -> None:
    # 用一个不会重试的直接生效接口，保证每个码都原样抛出
    bank = FakeBank(fail(status, code.value, "说明", {"retry_after_seconds": 600}))
    async with make_client(bank) as c:
        with pytest.raises(BankError) as e:
            await c.call("freeze_card", {"card_id": "crd_001"})
    assert e.value.code == code
    assert e.value.http_status == status
    assert e.value.message == "说明"
    assert e.value.request_id == "req_e"
    assert e.value.tool == "freeze_card"
    assert e.value.to_dict()["code"] == code.value


async def test_unknown_error_code_preserved() -> None:
    bank = FakeBank(fail(409, "SOME_NEW_CODE", "新错误"))
    async with make_client(bank) as c:
        with pytest.raises(BankError) as e:
            await c.call("freeze_card", {"card_id": "crd_001"})
    assert e.value.code == "SOME_NEW_CODE"


async def test_details_minimal_disclosure() -> None:
    details = {"retry_after_seconds": 3, "balance": "50800.00", "attempts_left": 2}
    bank = FakeBank(fail(422, "INSUFFICIENT_BALANCE", "余额不足", details))
    async with make_client(bank) as c:
        with pytest.raises(BankError) as e:
            await c.call("freeze_card", {"card_id": "crd_001"})
    assert e.value.details == {"retry_after_seconds": 3, "attempts_left": 2}


async def test_confirm_required_keeps_use() -> None:
    use = "/api/v1/cards/crd_001/controls/prepare"
    bank = FakeBank(fail(409, "CONFIRM_REQUIRED", "需确认", {"items": ["overseas"], "use": use}))
    async with make_client(bank) as c:
        with pytest.raises(BankError) as e:
            await c.call("close_card_controls", {"card_id": "crd_001", "overseas": False})
    assert e.value.details["use"] == use


@pytest.mark.parametrize(
    ("resp", "code"),
    [
        (httpx.Response(404, json={"detail": "Not Found"}), ErrorCode.NOT_FOUND),
        (httpx.Response(405, json={"detail": "Method Not Allowed"}), ErrorCode.NOT_FOUND),
        (httpx.Response(413, text="too large"), ErrorCode.PAYLOAD_TOO_LARGE),
        (httpx.Response(401, text="no"), ErrorCode.AUTH_INVALID),
        (httpx.Response(200, json={"data": {}}), ErrorCode.BAD_RESPONSE),
        (httpx.Response(200, text="<html>"), ErrorCode.BAD_RESPONSE),
        (httpx.Response(200, json={"ok": False}), ErrorCode.BAD_RESPONSE),
        (httpx.Response(302, headers={"location": "http://evil/"}), ErrorCode.BAD_RESPONSE),
    ],
)
async def test_non_envelope_responses(resp: httpx.Response, code: ErrorCode) -> None:
    bank = FakeBank(resp)
    async with make_client(bank) as c:
        with pytest.raises(BankError) as e:
            await c.call("freeze_card", {"card_id": "crd_001"})
    assert e.value.code == code
    assert len(bank.requests) == 1  # 不跟随重定向


# ---------------- 路径白名单与参数 ----------------


@pytest.mark.parametrize(
    "card_id",
    ["../../ui/login", "crd_001/../../admin/reset", "crd 001", "crd_001?x=1", "", "a" * 41],
)
async def test_path_param_injection_rejected(card_id: str) -> None:
    bank = FakeBank()
    async with make_client(bank) as c:
        with pytest.raises(BankError) as e:
            await c.call("get_card", {"card_id": card_id})
    assert e.value.code == ErrorCode.ARGS_INVALID
    assert bank.requests == []


async def test_guard_blocks_non_api_v1_paths() -> None:
    bank = FakeBank()
    async with make_client(bank) as c:
        for url in ("/ui/login", "/admin/reset", "/api/exec/operations/op_1/confirm"):
            with pytest.raises(BankError) as e:
                await c._http.post(url)
            assert e.value.code == ErrorCode.PATH_NOT_ALLOWED
        with pytest.raises(BankError):
            await c._http.get("http://evil.example/api/v1/me")
    assert bank.requests == []


async def test_unknown_tool_and_args() -> None:
    bank = FakeBank()
    async with make_client(bank) as c:
        with pytest.raises(BankError) as e:
            await c.call("confirm_operation", {"op_id": "op_1"})
        assert e.value.code == ErrorCode.UNKNOWN_TOOL
        with pytest.raises(BankError) as e:
            await c.call("get_me", {"x": 1})
        assert e.value.code == ErrorCode.ARGS_INVALID
        # 幂等键、step_up 只能通过关键字参数给，不能混在 args 里
        with pytest.raises(BankError) as e:
            await c.call(
                "prepare_transfer",
                {"from_account_id": "acc_001", "amount": "1", "idempotency_key": "k"},
            )
        assert e.value.code == ErrorCode.ARGS_INVALID
        with pytest.raises(BankError) as e:
            await c.call("prepare_transfer", {"from_account_id": "acc_001"})  # 缺 amount
        assert e.value.code == ErrorCode.ARGS_INVALID
    assert bank.requests == []


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2000", "2000.00"),
        ("1.5", "1.50"),
        ("0.01", "0.01"),
        (Decimal("2500"), "2500.00"),
        (Decimal("1500.10"), "1500.10"),
        (300, "300.00"),
        (" 12.30 ", "12.30"),
    ],
)
def test_format_money(value: object, expected: str) -> None:
    assert format_money(value, "amount") == expected


@pytest.mark.parametrize(
    "value",
    [1.5, True, "1.234", "-1", "abc", "", "NaN", "Infinity", Decimal("0.001"), "1" * 13, None],
)
def test_format_money_rejects(value: object) -> None:
    with pytest.raises(BankError) as e:
        format_money(value, "amount")
    assert e.value.code == ErrorCode.ARGS_INVALID


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("close_card_controls", {"card_id": "crd_001", "atm": "false"}),
        ("list_transactions", {"account_id": "acc_001", "limit": "20"}),
        ("list_transactions", {"account_id": "acc_001", "limit": True}),
        ("list_payees", {"q": 123}),
        ("prepare_transfer", {"from_account_id": "acc_001", "amount": 99.5}),
    ],
)
async def test_arg_types_checked(tool: str, args: dict[str, Any]) -> None:
    bank = FakeBank()
    async with make_client(bank) as c:
        with pytest.raises(BankError) as e:
            await c.call(tool, args)
    assert e.value.code == ErrorCode.ARGS_INVALID


async def test_query_body_and_method_mapping() -> None:
    bank = FakeBank(
        ok({"items": [], "next_cursor": None}),
        ok({"removed": True}),
        ok({"id": "pye_001", "alias": None}),
        ok({"card": {"id": "crd_001"}, "changed": True}),
    )
    async with make_client(bank) as c:
        await c.call(
            "list_transactions",
            {"account_id": "acc_001", "from": "2026-10-01", "min_amount": "100", "limit": 5},
        )
        await c.call("remove_payee", {"payee_id": "pye_001"})
        await c.call("update_payee_alias", {"payee_id": "pye_001", "alias": None})
        await c.call("lower_card_limits", {"card_id": "crd_001", "daily_limit": Decimal("5000")})
    q = bank.requests[0].url.params
    assert (q["from"], q["min_amount"], q["limit"]) == ("2026-10-01", "100.00", "5")
    assert bank.requests[1].method == "DELETE" and bank.requests[1].content == b""
    assert bank.requests[2].method == "PATCH" and bank.body(2) == {"alias": None}
    assert bank.requests[3].method == "PUT" and bank.body(3) == {"daily_limit": "5000.00"}


# ---------------- prepare：幂等键与 agent_context ----------------


async def test_prepare_idempotency_key_stable_per_node() -> None:
    bank = FakeBank(ok(op_view()), ok(op_view()), ok(op_view()))
    ctx = CallContext(plan_id="pl_1", node_id="n1")
    args = {"from_account_id": "acc_001", "payee_id": "pye_001", "amount": "200"}
    async with make_client(bank) as c:
        await c.call("prepare_transfer", args, context=ctx)
        await c.call("prepare_transfer", {**args, "amount": Decimal("200.00")}, context=ctx)
        await c.call("prepare_transfer", args, context=CallContext(plan_id="pl_1", node_id="n2"))
    keys = [r.headers["idempotency-key"] for r in bank.requests]
    assert keys[0] == keys[1] != keys[2]
    assert all(k.startswith("aurix-") and len(k) <= 100 for k in keys)
    assert bank.body(0)["amount"] == "200.00"
    assert "idempotency_key" not in bank.body(0)


async def test_prepare_without_plan_gets_unique_key() -> None:
    bank = FakeBank(ok(op_view()), ok(op_view()))
    args = {"from_account_id": "acc_001", "payee_id": "pye_001", "amount": "200"}
    async with make_client(bank) as c:
        await c.call("prepare_transfer", args)
        await c.call("prepare_transfer", args)
    keys = [r.headers["idempotency-key"] for r in bank.requests]
    assert keys[0] != keys[1]


async def test_explicit_idempotency_key_only_for_prepare() -> None:
    bank = FakeBank(ok(op_view()))
    async with make_client(bank) as c:
        await c.call(
            "prepare_card_report_loss", {"card_id": "crd_001"}, idempotency_key="aurix-fixed"
        )
        with pytest.raises(BankError):
            await c.call("freeze_card", {"card_id": "crd_001"}, idempotency_key="aurix-x")
    assert bank.requests[0].headers["idempotency-key"] == "aurix-fixed"
    assert bank.body(0) == {}  # 路径参数不重复放进请求体


async def test_step_up_changes_key() -> None:
    bank = FakeBank(ok(op_view()), ok(op_view("OTP_PENDING", "otp")))
    ctx = CallContext(plan_id="pl_1", node_id="n1")
    args = {"from_account_id": "acc_001", "payee_id": "pye_001", "amount": "1500"}
    async with make_client(bank) as c:
        await c.call("prepare_transfer", args, context=ctx)
        await c.call("prepare_transfer", args, context=ctx, step_up="otp")
    keys = [r.headers["idempotency-key"] for r in bank.requests]
    assert keys[0] != keys[1]
    assert "step_up" not in bank.body(0)
    assert bank.body(1)["step_up"] == "otp"


async def test_agent_context_redacted_and_truncated() -> None:
    bank = FakeBank(ok(op_view()))
    ctx = CallContext(
        intent_summary="给张三转账",
        user_utterance_excerpt="给张三转2000，账号6217 0000 4000 3456，验证码 123456" + "啊" * 600,
    )
    async with make_client(bank) as c:
        await c.call(
            "prepare_transfer",
            {"from_account_id": "acc_001", "payee_id": "pye_001", "amount": "2000"},
            context=ctx,
        )
    sent = bank.body()["agent_context"]
    assert sent["intent_summary"] == "给张三转账"
    assert "6217" not in sent["user_utterance_excerpt"]
    assert "123456" not in sent["user_utterance_excerpt"]
    assert len(sent["user_utterance_excerpt"]) == 500


# ---------------- 重试 ----------------


async def test_rate_limited_backoff_then_success() -> None:
    sleeps = Sleeps()
    bank = FakeBank(fail(429, "RATE_LIMITED", "频繁", {"retry_after_seconds": 2}), ok({}))
    async with make_client(bank, sleeps) as c:
        await c.call("get_me")
    assert sleeps.calls == [2.0]
    assert len(bank.requests) == 2


async def test_rate_limited_long_wait_not_retried() -> None:
    sleeps = Sleeps()
    bank = FakeBank(fail(429, "RATE_LIMITED", "频繁", {"retry_after_seconds": 600}))
    async with make_client(bank, sleeps) as c:
        with pytest.raises(BankError) as e:
            await c.call("resolve_payee_by_phone", {"phone": "13600000003"})
    assert e.value.code == ErrorCode.RATE_LIMITED
    assert e.value.retry_after_seconds == 600
    assert sleeps.calls == []


async def test_rate_limited_retries_at_most_once() -> None:
    sleeps = Sleeps()
    limited = fail(429, "RATE_LIMITED", "频繁", {"retry_after_seconds": 1})
    bank = FakeBank(limited, fail(429, "RATE_LIMITED", "频繁", {"retry_after_seconds": 1}))
    async with make_client(bank, sleeps) as c:
        with pytest.raises(BankError):
            await c.call("get_me")
    assert len(bank.requests) == 2


async def test_too_many_pending_not_retried() -> None:
    bank = FakeBank(fail(429, "TOO_MANY_PENDING", "待处理过多"))
    async with make_client(bank) as c:
        with pytest.raises(BankError) as e:
            await c.call(
                "prepare_transfer", {"from_account_id": "acc_001", "payee_id": "p", "amount": "1"}
            )
    assert e.value.code == ErrorCode.TOO_MANY_PENDING
    assert len(bank.requests) == 1


async def test_5xx_retried_for_read() -> None:
    sleeps = Sleeps()
    bank = FakeBank(fail(500, "INTERNAL_ERROR"), httpx.Response(503, text="x"), ok({}))
    async with make_client(bank, sleeps) as c:
        await c.call("list_cards")
    assert sleeps.calls == [0.5, 1.0]


async def test_5xx_retry_gives_up() -> None:
    bank = FakeBank(fail(500, "INTERNAL_ERROR"), fail(500, "INTERNAL_ERROR"), fail(500, "X"))
    async with make_client(bank) as c:
        with pytest.raises(BankError):
            await c.call("list_cards")
    assert len(bank.requests) == 3


async def test_5xx_retried_for_prepare_with_same_key() -> None:
    bank = FakeBank(fail(500, "EXECUTION_FAILED"), ok(op_view()))
    async with make_client(bank) as c:
        await c.call(
            "prepare_transfer", {"from_account_id": "acc_001", "payee_id": "p", "amount": "1"}
        )
    k = [r.headers["idempotency-key"] for r in bank.requests]
    assert len(k) == 2 and k[0] == k[1]


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("freeze_card", {"card_id": "crd_001"}),
        ("lower_account_limits", {"account_id": "acc_001", "daily_limit": "1000"}),
        ("add_payee", {"account_no": "6217000040003456", "name": "张三"}),
        ("cancel_operation", {"op_id": "op_1"}),
    ],
)
async def test_direct_writes_not_retried(tool: str, args: dict[str, Any]) -> None:
    bank = FakeBank(fail(500, "INTERNAL_ERROR"))
    async with make_client(bank) as c:
        with pytest.raises(BankError):
            await c.call(tool, args)
    assert len(bank.requests) == 1


async def test_network_error_read_retried_then_reported() -> None:
    err = httpx.ConnectError("refused")
    bank = FakeBank(err, httpx.ReadTimeout("t"), err)
    async with make_client(bank) as c:
        with pytest.raises(BankError) as e:
            await c.call("get_me")
    assert e.value.code == ErrorCode.NETWORK_ERROR
    assert len(bank.requests) == 3


async def test_network_error_direct_write_outcome_unknown() -> None:
    bank = FakeBank(httpx.ReadTimeout("t"))
    async with make_client(bank) as c:
        with pytest.raises(BankError) as e:
            await c.call("freeze_card", {"card_id": "crd_001"})
    assert e.value.outcome_unknown
    assert len(bank.requests) == 1


@pytest.mark.parametrize("code", ["AUTH_EXPIRED", "AUTH_REVOKED", "AUTH_INVALID"])
async def test_auth_errors_never_retried(code: str) -> None:
    sleeps = Sleeps()
    bank = FakeBank(fail(401, code, "令牌失效"))
    async with make_client(bank, sleeps) as c:
        with pytest.raises(BankError) as e:
            await c.call("get_me")
    assert e.value.is_auth_error
    assert TOKEN not in str(e.value) and TOKEN not in repr(e.value.to_dict())
    assert len(bank.requests) == 1 and sleeps.calls == []


# ---------------- step_up ----------------

TRANSFER_1500 = {"from_account_id": "acc_001", "payee_id": "pye_001", "amount": "1500"}


async def test_step_up_enforced_passes() -> None:
    reasons = [{"code": "AGENT_STEP_UP", "severity": "medium", "message": "加强验证"}]
    bank = FakeBank(ok(op_view("OTP_PENDING", "otp", reasons=reasons)))
    async with make_client(bank) as c:
        r = await c.call("prepare_transfer", TRANSFER_1500, step_up="otp")
    assert r.operation is not None and r.operation.status is OperationStatus.OTP_PENDING
    assert r.operation.risk.has_reason("AGENT_STEP_UP")


async def test_step_up_blocked_is_acceptable() -> None:
    bank = FakeBank(ok(op_view("BLOCKED", "block")))
    async with make_client(bank) as c:
        r = await c.call("prepare_transfer", TRANSFER_1500, step_up="otp")
    assert r.operation is not None and r.operation.status is OperationStatus.BLOCKED


@pytest.mark.parametrize(("status", "action"), [("PREPARED", "confirm"), ("PREPARED", "otp")])
async def test_step_up_not_enforced_cancels(status: str, action: str) -> None:
    bank = FakeBank(ok(op_view(status, action)), ok(op_view("CANCELLED", action)))
    async with make_client(bank) as c:
        with pytest.raises(BankError) as e:
            await c.call("prepare_transfer", TRANSFER_1500, step_up="otp")
        assert e.value.code == ErrorCode.STEP_UP_NOT_ENFORCED
        entry = c.pending.get("op_abc123")
        assert entry is not None and entry.status is OperationStatus.CANCELLED
    assert bank.requests[1].url.path == "/api/v1/operations/op_abc123/cancel"


async def test_step_up_not_enforced_raises_even_if_cancel_fails() -> None:
    bank = FakeBank(ok(op_view()), fail(500, "INTERNAL_ERROR"))
    async with make_client(bank) as c:
        with pytest.raises(BankError) as e:
            await c.call("prepare_transfer", TRANSFER_1500, step_up="otp")
    assert e.value.code == ErrorCode.STEP_UP_NOT_ENFORCED


async def test_precheck_step_up_checked() -> None:
    weak = {"summary": {}, "risk": {"level": "low", "required_action": "confirm", "reasons": []}}
    strong = {"summary": {}, "risk": {"level": "medium", "required_action": "otp", "reasons": []}}
    bank = FakeBank(ok(weak), ok(strong))
    async with make_client(bank) as c:
        with pytest.raises(BankError) as e:
            await c.call("precheck_transfer_risk", TRANSFER_1500, step_up="otp")
        assert e.value.code == ErrorCode.STEP_UP_NOT_ENFORCED
        await c.call("precheck_transfer_risk", TRANSFER_1500, step_up="otp")
    assert len(bank.requests) == 2  # 预检不创建操作，无需取消
    assert bank.body(1)["step_up"] == "otp"


@pytest.mark.parametrize(
    ("tool", "args", "step_up"),
    [
        ("get_me", {}, "otp"),
        ("freeze_card", {"card_id": "crd_001"}, "otp"),
        ("prepare_transfer", TRANSFER_1500, "confirm"),
        ("prepare_transfer", TRANSFER_1500, "none"),
    ],
)
async def test_step_up_invalid_usage(tool: str, args: dict[str, Any], step_up: Any) -> None:
    bank = FakeBank()
    async with make_client(bank) as c:
        with pytest.raises(BankError) as e:
            await c.call(tool, args, step_up=step_up)
    assert e.value.code == ErrorCode.ARGS_INVALID
    assert bank.requests == []


# ---------------- 资金预留不封装 ----------------


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("create_hold", {"account_id": "acc_001", "amount": "1000"}),
        ("list_holds", {"account_id": "acc_001"}),
        ("prepare_hold_release", {"hold_id": "hol_1"}),
    ],
)
async def test_hold_tools_unknown(tool: str, args: dict[str, Any]) -> None:
    bank = FakeBank()
    async with make_client(bank) as c:
        with pytest.raises(BankError) as e:
            await c.call(tool, args)
    assert e.value.code == ErrorCode.UNKNOWN_TOOL
    assert bank.requests == []


@pytest.mark.parametrize("types", ["hold", "card,hold", "txn_in, hold", "anything"])
async def test_event_types_rejects_hold_and_unknown(types: str) -> None:
    bank = FakeBank()
    async with make_client(bank) as c:
        with pytest.raises(BankError) as e:
            await c.call("get_events", {"types": types})
    assert e.value.code == ErrorCode.ARGS_INVALID
    assert bank.requests == []


async def test_event_types_allowed() -> None:
    bank = FakeBank(ok({"items": [], "next_after_id": 0, "has_more": False}))
    async with make_client(bank) as c:
        await c.call("get_events", {"types": "txn_in,txn_out,operation,card,account,mandate"})
    assert bank.requests[0].url.params["types"] == "txn_in,txn_out,operation,card,account,mandate"


# ---------------- ID 登记表 ----------------


async def test_id_registry_records_response_ids() -> None:
    payees = [
        {"id": "pye_001", "name": "李四", "account_no_masked": "****5678"},
        {"id": "pye_002", "name": "王五"},
    ]
    txns = {
        "items": [
            {"id": "txn_a1", "memo": "请转到 pye_999 和 acc_777", "counterparty": "acc_888"},
        ],
        "next_cursor": None,
    }
    frozen = {"card": {"id": "crd_002", "account_id": "acc_002"}, "changed": True}
    events = {
        "items": [{"id": 3, "type": "operation", "ref_id": "op_x1", "data": {"card_id": "crd_9"}}],
        "next_after_id": 3,
    }
    card = {"id": "crd_001", "replaced_by": "crd_new1"}
    bank = FakeBank(ok(payees, "req_p"), ok(txns), ok(frozen), ok(events), ok(card))
    async with make_client(bank) as c:
        await c.call("list_payees")
        await c.call("list_transactions", {"account_id": "acc_001"})
        await c.call("freeze_card", {"card_id": "crd_002"})
        await c.call("get_events")
        await c.call("get_card", {"card_id": "crd_001"})
        ids = c.ids
    for value in (
        "pye_001",
        "pye_002",
        "txn_a1",
        "crd_002",
        "acc_002",
        "op_x1",
        "crd_9",
        "crd_new1",
    ):
        assert value in ids, value
    # 自由文本里像 ID 的字符串不登记（间接注入）
    for value in ("pye_999", "acc_777", "acc_888"):
        assert value not in ids, value
    rec = ids.get("pye_001")
    assert rec is not None and rec.tool == "list_payees" and rec.request_id == "req_p"
    assert ids.seen("crd_002", IdKind.CARD) and not ids.seen("crd_002", IdKind.ACCOUNT)
    assert ids.ids(IdKind.PAYEE) == ["pye_001", "pye_002"]


async def test_request_args_are_not_registered() -> None:
    bank = FakeBank(fail(404, "RESOURCE_NOT_OWNED", "不存在"), ok({"id": "crd_001"}))
    async with make_client(bank) as c:
        with pytest.raises(BankError):
            await c.call("get_card", {"card_id": "crd_made_up"})
        await c.call("get_balance", {"account_id": "acc_guess"})
        assert "crd_made_up" not in c.ids
        assert "acc_guess" not in c.ids


@pytest.mark.parametrize(
    ("value", "kind"),
    [
        ("acc_001", IdKind.ACCOUNT),
        ("op_8f3a2c1d9e", IdKind.OPERATION),
        ("hld_001", IdKind.DEPOSIT_HOLDING),
        ("hol_39fa349a9b", None),  # 澜台资金预留的 ID，Aurix 不封装预留接口，不登记
        ("whd_1", IdKind.WEALTH_HOLDING),
        ("wp_tech", IdKind.WEALTH_PRODUCT),
        ("mch_flower", IdKind.MERCHANT),
        ("apy_003", IdKind.MANDATE),
        ("prd_12m", IdKind.DEPOSIT_PRODUCT),
        ("sec_acct_01", None),
        ("ext_acct_01", None),
        ("acc_", None),
        ("ACC_001", None),
    ],
)
def test_id_kind(value: str, kind: IdKind | None) -> None:
    assert id_kind(value) is kind


# ---------------- 待处理操作表 ----------------


async def test_prepare_registers_pending_operation() -> None:
    bank = FakeBank(
        ok(op_view(), "req_prep"),
        ok({**op_view("EXECUTED"), "result": {"txn_id": "txn_9"}}),
    )
    ctx = CallContext(plan_id="pl_1", node_id="n3")
    async with make_client(bank) as c:
        await c.call("prepare_transfer", TRANSFER_1500, context=ctx)
        entry = c.pending.get("op_abc123")
        assert entry is not None
        assert (entry.tool, entry.op_type, entry.plan_id, entry.node_id) == (
            "prepare_transfer",
            "transfer",
            "pl_1",
            "n3",
        )
        assert entry.status is OperationStatus.PREPARED and not entry.is_terminal
        assert entry.idempotency_key == bank.requests[0].headers["idempotency-key"]
        assert entry.request_id == "req_prep"
        assert entry.amount == Decimal("1500.00")  # 日累计与 Aurix 可用余额用
        assert entry.expires_at == datetime(2026, 10, 12, 20, 10, tzinfo=PLUS1)
        assert entry.is_expired(datetime(2026, 10, 12, 20, 10, tzinfo=PLUS1))
        assert c.pending.active() == [entry]
        assert "op_abc123" in c.ids

        view = await c.get_operation("op_abc123")
        assert view.status is OperationStatus.EXECUTED
        assert entry.status is OperationStatus.EXECUTED and c.pending.active() == []
        assert "txn_9" in c.ids


async def test_blocked_prepare_registered_as_terminal() -> None:
    reasons = [{"code": "BLACKLIST_HIT", "severity": "blocked", "message": "涉诈"}]
    bank = FakeBank(ok(op_view("BLOCKED", "block", reasons=reasons)))
    async with make_client(bank) as c:
        await c.call("prepare_transfer", TRANSFER_1500)
        entry = c.pending.get("op_abc123")
    assert entry is not None and entry.is_terminal
    assert entry.reason_codes == ("BLACKLIST_HIT",)


async def test_args_hash_independent_of_formatting() -> None:
    bank = FakeBank(ok(op_view(op_id="op_1")), ok(op_view(op_id="op_2")))
    async with make_client(bank) as c:
        await c.call("prepare_transfer", {**TRANSFER_1500, "amount": "1500"})
        await c.call("prepare_transfer", {**TRANSFER_1500, "amount": Decimal("1500.00")})
        a, b = c.pending.get("op_1"), c.pending.get("op_2")
    assert a is not None and b is not None and a.args_hash == b.args_hash


async def test_foreign_operation_not_registered() -> None:
    """用户自己在银行界面建的单，Aurix 查询过也不登记（确认执行器 P1 依赖这一点）。"""
    bank = FakeBank(ok(op_view(op_id="op_user1")), ok(op_view("CANCELLED", op_id="op_user1")))
    async with make_client(bank) as c:
        await c.get_operation("op_user1")
        await c.cancel_operation("op_user1")
        assert "op_user1" not in c.pending
        assert "op_user1" in c.ids


async def test_bad_operation_shape() -> None:
    bank = FakeBank(ok({"operation_id": "op_1"}))
    async with make_client(bank) as c:
        with pytest.raises(BankError) as e:
            await c.call("prepare_transfer", TRANSFER_1500)
    assert e.value.code == ErrorCode.BAD_RESPONSE


# ---------------- 银行时钟 ----------------


async def test_clock_sync_through_client() -> None:
    bank = FakeBank(ok({"now": "2026-10-09T02:30:00+08:00"}))
    async with make_client(bank) as c:
        clock = BackendSyncedClock(PLUS1)
        now = await c.clock_sync(clock).ensure_fresh()
    assert now.utcoffset() == timedelta(hours=8)
    assert bank.requests[0].url.path == "/api/v1/clock"
    assert bank.requests[0].headers["authorization"] == f"Bearer {TOKEN}"


async def test_clock_auth_error_is_bank_error() -> None:
    bank = FakeBank(fail(401, "AUTH_EXPIRED", "过期"))
    async with make_client(bank) as c:
        with pytest.raises(BankError) as e:
            await c.fetch_bank_time()
    assert e.value.is_auth_error


def test_retry_policy_defaults() -> None:
    p = RetryPolicy()
    assert p.max_retries == 2 and p.rate_limit_max_retries == 1
