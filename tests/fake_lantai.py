"""有状态的假澜台：`GET /api/v1/me` 与 `/api/exec/*` 四个接口，行为对照
`docs/澜台Agent接口文档.md` §4、§12 与澜台后端实现。只用于测试。

另有 `GET /api/exec/me`（执行器令牌身份）；`/api/v1/me` 带授权编号与签发时间。

`TEST_OTP` 是这个假银行自己的验证码（相当于澜台的保底固定验证码）：测试脚本扮演用户，
在确认框里输入它，走与真人相同的路径。Aurix 产品代码里没有任何验证码配置。
"""

from __future__ import annotations

import copy
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

import httpx

from aurix_common.clock import FixedClock

AGENT_TOKEN = "lt_a_test_agent_token_0001"
EXECUTOR_TOKEN = "lt_x_test_executor_token_0001"
GRANT_ID = "grt_test01"
USER_ID = "usr_001"
TEST_OTP = "246810"
CLIENT_SECRET = "test-client-secret-0123456789abcdefgh"
CONNECT_CODE = "lt_c_test_connect_code_0001"

_EXEC = re.compile(r"^/api/exec/operations/(op_[A-Za-z0-9]+)(?:/(verify-otp|confirm|reject))?$")
ACTIVE = {"PREPARED", "OTP_PENDING", "OTP_VERIFIED"}


@dataclass
class FakeOp:
    id: str
    type: str
    status: str
    summary: dict[str, Any]
    reasons: list[dict[str, Any]]
    required_action: str
    expires_at: datetime
    created_at: datetime
    initiator: str = "agent"
    result: dict[str, Any] | None = None
    otp_attempts: int = 0
    otp_expired: bool = False
    fail_on_confirm: str | None = None  # 确认时失败的错误码（如余额已不足）
    block_on_confirm: bool = False
    executions: int = 0


@dataclass
class FakeLantai:
    clock: FixedClock
    ops: dict[str, FakeOp] = field(default_factory=dict)
    calls: list[tuple[str, str]] = field(default_factory=list)
    drop_response: dict[str, int] = field(default_factory=dict)  # 处理后丢掉响应（网络中断）
    fail_before: dict[str, int] = field(default_factory=dict)  # 处理前就连接失败
    auth_error: str | None = None  # 让 /api/exec 返回 AUTH_*
    agent_auth_error: str | None = None  # 让 /api/v1 的令牌核验返回 AUTH_*（用户撤销授权）
    token_expires_at: datetime | None = None
    token_issued_at: datetime | None = None  # 默认取创建时的银行时间
    exec_identity_override: dict[str, Any] = field(default_factory=dict)  # 篡改 /api/exec/me
    exchanges: list[dict[str, Any]] = field(default_factory=list)  # 一键授权的兑换请求
    exchange_override: dict[str, Any] = field(default_factory=dict)  # 篡改兑换结果
    _seq: int = 0

    def __post_init__(self) -> None:
        if self.token_issued_at is None:
            self.token_issued_at = self.clock.now() - timedelta(minutes=1)

    def _expires(self) -> datetime:
        if self.token_expires_at is None:
            # 与签发时间绑定，不随测试拨钟变化（真实澜台的到期时间是签发时就定下的）
            issued = self.token_issued_at or self.clock.now()
            self.token_expires_at = issued + timedelta(minutes=31)
        return self.token_expires_at

    # ---- 造数据 ----

    def add_op(
        self,
        type_: str = "transfer",
        *,
        status: str = "PREPARED",
        summary: dict[str, Any] | None = None,
        reasons: list[dict[str, Any]] | None = None,
        initiator: str = "agent",
        ttl_seconds: int = 300,
    ) -> FakeOp:
        self._seq += 1
        now = self.clock.now()
        if summary is None:
            summary = {
                "from": "活期账户 ****1001",
                "to": "李四 ****5678",
                "bank": "澜台",
                "amount": "200.00",
                "fee": "0.00",
                "total_debit": "200.00",
                "balance_after": "50600.00",
                "memo": None,
            }
        action = {"OTP_PENDING": "otp", "BLOCKED": "block"}.get(status, "confirm")
        op = FakeOp(
            id=f"op_fake{self._seq:04d}",
            type=type_,
            status=status,
            summary=summary,
            reasons=reasons or [],
            required_action=action,
            expires_at=now + timedelta(seconds=ttl_seconds),
            created_at=now,
            initiator=initiator,
        )
        self.ops[op.id] = op
        return op

    def agent_view(self, op: FakeOp) -> dict[str, Any]:
        """Agent 视图（verify / confirm / reject 等的返回）：无 balance_after。"""
        return self._trim(self.full_view(op))

    def full_view(self, op: FakeOp) -> dict[str, Any]:
        out: dict[str, Any] = {
            "operation_id": op.id,
            "type": op.type,
            "status": op.status,
            "initiator": op.initiator,
            "summary": copy.deepcopy(op.summary),
            "risk": {
                "level": "medium" if op.reasons else "low",
                "required_action": op.required_action,
                "reasons": copy.deepcopy(op.reasons),
            },
            "confirm_by": "user_interface",
            "expires_at": op.expires_at.isoformat(),
            "created_at": op.created_at.isoformat(),
        }
        if op.status in ACTIVE:
            out["confirm_url"] = f"http://bank/confirm/{op.id}"
        if op.result is not None:
            out["result"] = copy.deepcopy(op.result)
        return out

    @staticmethod
    def _trim(view: dict[str, Any]) -> dict[str, Any]:
        view["summary"] = {k: v for k, v in view["summary"].items() if k != "balance_after"}
        if isinstance(view.get("result"), dict):
            view["result"] = {k: v for k, v in view["result"].items() if k != "balance_after"}
        return view

    def exec_calls(self, kind: str | None = None) -> list[tuple[str, str]]:
        return [
            c
            for c in self.calls
            # 只数操作类调用（确认、验证码、拒绝、详情）；授权接入时的身份查询不算
            if c[1].startswith("/api/exec/operations/") and (kind is None or c[1].endswith(kind))
        ]

    # ---- HTTP ----

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.calls.append((request.method, path))
        auth = request.headers.get("authorization", "")
        token = auth[7:] if auth.startswith("Bearer ") else ""
        for suffix, n in list(self.fail_before.items()):
            if path.endswith(suffix) and n > 0:
                self.fail_before[suffix] = n - 1
                raise httpx.ConnectError("injected")
        if path == "/api/v1/me":
            if token != AGENT_TOKEN:
                return _fail(401, "AUTH_INVALID", "令牌无效")
            if self.agent_auth_error:
                return _fail(401, self.agent_auth_error, "授权已失效")
            return _ok(
                {
                    "user_id": USER_ID,
                    "name": "测试1",
                    "phone_masked": "138****0001",
                    "token_kind": "agent_token",
                    "scopes": ["prepare", "protect", "read"],
                    "grant_id": GRANT_ID,
                    "token_issued_at": (self.token_issued_at or self.clock.now()).isoformat(),
                    "token_expires_at": self._expires().isoformat(),
                }
            )
        if path == "/api/exec/token":
            body = json.loads(request.content)
            self.exchanges.append(body)
            if token or body["client_secret"] != CLIENT_SECRET or body["code"] != CONNECT_CODE:
                return _fail(401, "AUTH_INVALID", "授权码无效或已过期")
            return _ok(
                {
                    "grant_id": GRANT_ID,
                    "agent_token": AGENT_TOKEN,
                    "executor_token": EXECUTOR_TOKEN,
                    "scopes": ["prepare", "protect", "read"],
                    "executor_scopes": ["confirm", "otp"],
                    "expires_at": self._expires().isoformat(),
                    **self.exchange_override,
                }
            )
        if path == "/api/exec/me":
            if token != EXECUTOR_TOKEN:
                code = "CHANNEL_NOT_ALLOWED" if token == AGENT_TOKEN else "AUTH_INVALID"
                return _fail(403 if token == AGENT_TOKEN else 401, code, "仅限执行器令牌")
            if self.auth_error:
                return _fail(401, self.auth_error, "令牌失效")
            return _ok(
                {
                    "token_kind": "executor_token",
                    "user_id": USER_ID,
                    "grant_id": GRANT_ID,
                    "scopes": ["confirm", "otp"],
                    "issued_at": (self.token_issued_at or self.clock.now()).isoformat(),
                    "expires_at": self._expires().isoformat(),
                    **self.exec_identity_override,
                }
            )
        m = _EXEC.match(path)
        if m is None:
            return _fail(404, "NOT_FOUND", "接口不存在")
        if token != EXECUTOR_TOKEN:
            return _fail(403, "CHANNEL_NOT_ALLOWED", "仅限执行器令牌")
        if self.auth_error:
            return _fail(401, self.auth_error, "令牌失效")
        op = self.ops.get(m.group(1))
        if op is None:
            return _fail(404, "OPERATION_NOT_FOUND", "操作不存在")
        if op.status in ACTIVE and self.clock.now() >= op.expires_at:
            op.status = "EXPIRED"
        action = m.group(2)
        if action is None:
            resp = _ok(self.full_view(op))
        elif action == "verify-otp":
            resp = self._verify(op, json.loads(request.content or b"{}").get("code", ""))
        elif action == "confirm":
            resp = self._confirm(op)
        else:
            resp = self._reject(op)
        for suffix, n in list(self.drop_response.items()):
            if path.endswith(suffix) and n > 0:
                self.drop_response[suffix] = n - 1
                raise httpx.ReadTimeout("injected")
        return resp

    def _verify(self, op: FakeOp, code: str) -> httpx.Response:
        if op.status == "OTP_VERIFIED":
            return _ok(self.agent_view(op))
        if op.status == "EXPIRED":
            return _fail(409, "OPERATION_EXPIRED", "操作已过期，请重新发起")
        if op.status == "OTP_LOCKED":
            return _fail(403, "OTP_LOCKED", "OTP 已锁定，请重新发起操作")
        if op.status != "OTP_PENDING":
            return _fail(409, "OPERATION_STATE_INVALID", "当前状态无需验证 OTP")
        if op.otp_expired:
            return _fail(400, "OTP_EXPIRED", "OTP 已过期，请重新发起操作")
        if code == TEST_OTP:
            op.status = "OTP_VERIFIED"
            return _ok(self.agent_view(op))
        op.otp_attempts += 1
        left = 3 - op.otp_attempts
        if left <= 0:
            op.status = "OTP_LOCKED"
            return _fail(403, "OTP_LOCKED", "OTP 错误次数过多，操作已锁定，请重新发起")
        return _fail(400, "OTP_INVALID", "OTP 不正确", {"attempts_left": left})

    def _confirm(self, op: FakeOp) -> httpx.Response:
        if op.status == "EXECUTED":
            return _ok(self.agent_view(op))  # 重复确认返回首次结果
        if op.status == "EXPIRED":
            return _fail(409, "OPERATION_EXPIRED", "操作已过期，请重新发起")
        if op.status == "BLOCKED":
            return _fail(409, "RISK_BLOCKED", "该操作已被风控拦截，无法确认")
        if op.status == "OTP_LOCKED":
            return _fail(403, "OTP_LOCKED", "OTP 已锁定，请重新发起操作")
        if op.status not in ACTIVE:
            return _fail(409, "OPERATION_STATE_INVALID", f"当前状态 {op.status} 不可确认")
        if op.block_on_confirm:
            op.status = "BLOCKED"
            reasons = [
                {
                    "code": "DAILY_LIMIT_EXCEEDED",
                    "severity": "blocked",
                    "message": "超过账户单日累计转出限额",
                    "agent_hint": "",
                    "params": {},
                }
            ]
            return _fail(409, "RISK_BLOCKED", "确认时风控复核未通过", {"reasons": reasons})
        if op.required_action == "otp" and op.status != "OTP_VERIFIED":
            op.status = "OTP_PENDING"
            return _fail(403, "OTP_REQUIRED", "该操作需要先通过 OTP 验证")
        if op.fail_on_confirm:
            op.status = "FAILED"
            op.result = {"error": op.fail_on_confirm, "message": "余额不足"}
            return _fail(422, op.fail_on_confirm, "余额不足")
        op.status = "EXECUTED"
        op.executions += 1
        op.result = {
            "transaction_id": f"txn_{op.id[3:]}",
            "balance_after": "50600.00",
            "fee": "0.00",
            "executed_at": self.clock.now().isoformat(),
        }
        return _ok(self.agent_view(op))

    def _reject(self, op: FakeOp) -> httpx.Response:
        if op.status == "CANCELLED":
            return _ok(self.agent_view(op))
        if op.status not in ACTIVE:
            return _fail(409, "OPERATION_STATE_INVALID", f"当前状态 {op.status} 不可取消")
        op.status = "CANCELLED"
        return _ok(self.agent_view(op))


def _ok(data: Any) -> httpx.Response:
    return httpx.Response(200, json={"ok": True, "request_id": "req_fake", "data": data})


def _fail(
    status: int, code: str, message: str, details: dict[str, Any] | None = None
) -> httpx.Response:
    return httpx.Response(
        status,
        json={
            "ok": False,
            "request_id": "req_fake_err",
            "error": {"code": code, "message": message, "details": details or {}},
        },
    )


def otp_pending_transfer_reasons(step_up: bool = False) -> list[dict[str, Any]]:
    reasons = [
        {
            "code": "NEW_PAYEE",
            "severity": "medium",
            "message": "首次向该收款人转账",
            "agent_hint": "向用户说明并提醒核实对方身份",
            "params": {},
        },
    ]
    if step_up:
        reasons.append(
            {
                "code": "AGENT_STEP_UP",
                "severity": "medium",
                "message": "智能助手判定本次操作风险较高，要求加强验证（短信验证码）",
                "agent_hint": "不要替用户输入或索要验证码",
                "params": {},
            }
        )
    return reasons
