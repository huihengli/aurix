"""确认执行器端到端（确认执行器设计 §12 测试清单）：运行时 + 执行器 + 假澜台，测试脚本扮演用户。"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import timedelta
from typing import Any

import pytest

from aurix_agent.confirm_client import Expected, OutcomeStatus
from aurix_executor.audit import verify_chain
from executor_harness import harness
from fake_lantai import EXECUTOR_TOKEN, TEST_OTP, otp_pending_transfer_reasons

# ---------------- 正常流程 ----------------


async def test_confirm_only_transfer_executes() -> None:
    """向 pye_001 李四转 200：仅确认 → EXECUTED。"""
    async with harness() as h:
        op = h.bank.add_op()
        h.register(op)
        task = h.start(op)
        d = await h.dialog()
        assert d["title"] == "【请确认】转账"
        assert not d["requires_otp"]
        rows = {r["label"]: r["value"] for r in d["rows"]}
        assert rows["收款方"] == "李四 ****5678"
        assert rows["金额"] == "200.00 元"
        assert rows["操作后余额"] == "50,600.00 元"  # balance_after 只在确认框里出现
        r = await h.act(d, "confirm")
        assert r.json()["closed_status"] == "EXECUTED"
        out = await task
        assert out.status is OutcomeStatus.EXECUTED and out.succeeded
        assert out.result is not None and out.result["result"]["transaction_id"].startswith("txn_")
        assert "balance_after" not in json.dumps(out.model_dump())
        assert h.bank.ops[op.id].executions == 1


async def test_new_payee_otp_then_executed() -> None:
    """向新收款人张三转 2000：OTP_PENDING → 输入正确验证码 → EXECUTED（一次点击两步）。"""
    async with harness() as h:
        op = h.bank.add_op(
            status="OTP_PENDING",
            summary={"from": "活期账户 ****1001", "to": "张三 ****3456", "amount": "2000.00"},
            reasons=otp_pending_transfer_reasons(),
        )
        h.register(op)
        task = h.start(
            op,
            expected=Expected(
                op_type="transfer", amount="2000.00", payee_tail="3456", payee_name="张三"
            ),
            tier="red",
            required_min="otp",
        )
        d = await h.dialog()
        assert d["requires_otp"] and d["otp_hint"] == "验证码已发送，请在澜台 App 中查看"
        assert [x["message"] for x in d["risks"]] == ["首次向该收款人转账"]
        r = await h.act(d, "confirm", otp=TEST_OTP)
        assert r.json()["closed_status"] == "EXECUTED"
        assert (await task).status is OutcomeStatus.EXECUTED
        assert [c[1].rsplit("/", 1)[-1] for c in h.bank.exec_calls()][-2:] == [
            "verify-otp",
            "confirm",
        ]


async def test_red_transfer_with_step_up_requires_otp_box() -> None:
    """向已转过的李四转 1500：Agent 判红并传 step_up → 必须出现验证码输入。"""
    async with harness() as h:
        op = h.bank.add_op(
            status="OTP_PENDING",
            summary={"from": "活期账户 ****1001", "to": "李四 ****5678", "amount": "1500.00"},
            reasons=otp_pending_transfer_reasons(step_up=True)[1:],
        )
        h.register(op)
        task = h.start(op, tier="red", required_min="otp")
        d = await h.dialog()
        assert d["requires_otp"]
        assert d["risks"][0]["code"] == "AGENT_STEP_UP"
        assert "加强验证" in d["risks"][0]["message"]
        # 验证码没填满 6 位：按钮应禁用；即使发过来也不消耗 nonce、不调用澜台
        r = await h.act(d, "confirm", otp="12")
        assert r.status_code == 422
        assert not h.bank.exec_calls("verify-otp")
        r = await h.act(d, "confirm", otp=TEST_OTP)
        assert r.json()["closed_status"] == "EXECUTED"
        assert (await task).status is OutcomeStatus.EXECUTED


async def test_report_loss_then_reissue_with_otp() -> None:
    """挂失 crd_001、补发：赛题红色，都需要验证码（Agent 传 step_up，澜台进入 OTP_PENDING）。"""
    async with harness() as h:
        loss = h.bank.add_op(
            "card_report_loss",
            status="OTP_PENDING",
            summary={
                "action": "挂失卡片",
                "card": "****0001",
                "change": "正常 → 已挂失（不可撤销，需补发新卡）",
            },
            reasons=[
                {
                    "code": "CARD_REPORT_LOSS",
                    "severity": "low",
                    "message": "挂失后原卡立即作废且不可撤销，需补发新卡才能继续使用",
                }
            ],
        )
        h.register(loss)
        task = h.start(
            loss,
            expected=Expected(op_type="card_report_loss", card_tail="0001"),
            tier="red",
            required_min="otp",
        )
        d = await h.dialog()
        assert d["title"] == "【请确认】挂失卡片" and d["requires_otp"]
        await h.act(d, "confirm", otp=TEST_OTP)
        assert (await task).status is OutcomeStatus.EXECUTED

        reissue = h.bank.add_op(
            "card_reissue",
            status="OTP_PENDING",
            summary={"action": "补发新卡", "card": "****0001", "change": "旧卡号作废"},
        )
        h.register(reissue)
        task = h.start(
            reissue,
            expected=Expected(op_type="card_reissue", card_tail="0001"),
            tier="red",
            required_min="otp",
        )
        d = await h.dialog()
        assert d["requires_otp"]
        await h.act(d, "confirm", otp=TEST_OTP)
        assert (await task).status is OutcomeStatus.EXECUTED


# ---------------- 异常路径 ----------------


async def test_wrong_otp_once_then_success() -> None:
    async with harness() as h:
        op = h.bank.add_op(status="OTP_PENDING")
        h.register(op)
        task = h.start(op, tier="red", required_min="otp")
        d = await h.dialog()
        r = await h.act(d, "confirm", otp="000000")
        d2 = r.json()
        assert d2["state"] == "awaiting_user"  # 不关框
        assert d2["attempts_left"] == 2 and "还可以再试 2 次" in d2["message"]
        assert d2["nonce"] != d["nonce"]  # 重新渲染换新 nonce
        # 旧 nonce 已作废
        assert (await h.act(d, "confirm", otp=TEST_OTP)).status_code == 403
        r = await h.act(d2, "confirm", otp=TEST_OTP)
        assert r.json()["closed_status"] == "EXECUTED"
        out = await task
        assert out.status is OutcomeStatus.EXECUTED
        assert out.signals == ["OTP_INVALID"]


async def test_three_wrong_otp_locks() -> None:
    async with harness() as h:
        op = h.bank.add_op(status="OTP_PENDING")
        h.register(op)
        task = h.start(op, tier="red", required_min="otp")
        d = await h.dialog()
        for _ in range(3):
            d = (await h.act(d, "confirm", otp="111111")).json()
        assert d["closed_status"] == "OTP_LOCKED"
        out = await task
        assert out.status is OutcomeStatus.OTP_LOCKED
        assert not h.bank.exec_calls("/confirm")


async def test_reject_cancelled_and_close_dismissed() -> None:
    async with harness() as h:
        a, b = h.bank.add_op(), h.bank.add_op()
        h.register(a)
        h.register(b)
        ta = h.start(a)
        d = await h.dialog()
        await h.act(d, "reject")
        assert (await ta).status is OutcomeStatus.CANCELLED
        tb = h.start(b)
        d = await h.dialog()
        await h.act(d, "close")
        out = await tb
        assert out.status is OutcomeStatus.USER_DISMISSED and out.status.user_declined
        assert h.bank.ops[a.id].status == h.bank.ops[b.id].status == "CANCELLED"
        assert not h.bank.exec_calls("/confirm")


async def test_idle_until_expiry_is_dismissed_without_bank_call() -> None:
    """放着不动 5 分钟 → user_dismissed，不调用任何接口（审计记后端 EXPIRED）。"""
    async with harness() as h:
        op = h.bank.add_op()
        h.register(op)
        task = h.start(op)
        await h.dialog()
        before = len(h.bank.exec_calls())
        h.clock.advance(timedelta(minutes=5))
        await h.executor.bank.sweep()
        out = await task
        assert out.status is OutcomeStatus.USER_DISMISSED
        assert len(h.bank.exec_calls()) == before
        last = h.executor.audit.events("outcome")[-1]
        assert last["fields"]["backend_status"] == "EXPIRED"


async def test_repeat_request_returns_previous_result_without_new_dialog() -> None:
    async with harness() as h:
        op = h.bank.add_op()
        h.register(op)
        task = h.start(op)
        await h.act(await h.dialog(), "reject")
        first = await task
        gets = len(h.bank.exec_calls())
        again = await h.start(op)
        assert again == first  # 守则 8：不反复弹框，直接给上次结果
        assert len(h.bank.exec_calls()) == gets
        assert (await h.user.get("/ui/dialogs")).json()["dialogs"] == []


async def test_concurrent_request_attaches_to_open_dialog() -> None:
    """P2：同一操作已有框时不新开框，等同一个结果。"""
    async with harness() as h:
        op = h.bank.add_op()
        h.register(op)
        t1 = h.start(op)
        d = await h.dialog()
        t2 = h.start(op)
        await asyncio.sleep(0.05)
        assert len((await h.user.get("/ui/dialogs")).json()["dialogs"]) == 1
        await h.act(d, "confirm")
        assert (await t1) == (await t2)
        assert h.bank.ops[op.id].executions == 1


async def test_user_confirmed_in_bank_ui_meanwhile() -> None:
    """用户同时在银行界面确认 → 执行器返回 EXECUTED，不重复执行。"""
    async with harness() as h:
        op = h.bank.add_op()
        h.register(op)
        task = h.start(op)
        d = await h.dialog()
        h.bank.ops[op.id].status = "EXECUTED"  # 银行界面那边先确认了
        h.bank.ops[op.id].executions = 1
        await h.act(d, "confirm")
        assert (await task).status is OutcomeStatus.EXECUTED
        assert h.bank.ops[op.id].executions == 1

        op2 = h.bank.add_op()
        h.register(op2)
        h.bank.ops[op2.id].status = "EXECUTED"  # 弹框前就已确认：P6 直接写回
        out = await h.start(op2)
        assert out.status is OutcomeStatus.EXECUTED


async def test_balance_moved_before_confirm_fails() -> None:
    async with harness() as h:
        op = h.bank.add_op()
        op.fail_on_confirm = "INSUFFICIENT_BALANCE"
        h.register(op)
        task = h.start(op)
        await h.act(await h.dialog(), "confirm")
        out = await task
        assert out.status is OutcomeStatus.FAILED
        assert out.error is not None and out.error.code == "INSUFFICIENT_BALANCE"


async def test_risk_blocked_on_confirm_with_neutral_reasons() -> None:
    async with harness() as h:
        op = h.bank.add_op()
        op.block_on_confirm = True
        h.register(op)
        task = h.start(op)
        await h.act(await h.dialog(), "confirm")
        out = await task
        assert out.status is OutcomeStatus.BLOCKED
        assert out.error is not None
        assert out.error.details["reasons"] == [
            {
                "code": "DAILY_LIMIT_EXCEEDED",
                "severity": "blocked",
                "message": "超过账户单日累计转出限额",
            }
        ]


async def test_network_drop_on_confirm_retries_and_debits_once() -> None:
    """网络中断后重试 confirm → 只扣一次款。"""
    async with harness() as h:
        op = h.bank.add_op()
        h.register(op)
        h.bank.drop_response["/confirm"] = 1  # 澜台已执行，但响应丢了
        h.executor.exec_client._sleep = _no_sleep  # 不真等退避
        task = h.start(op)
        await h.act(await h.dialog(), "confirm")
        assert (await task).status is OutcomeStatus.EXECUTED
        assert h.bank.ops[op.id].executions == 1
        assert len(h.bank.exec_calls("/confirm")) == 2


async def test_network_error_on_verify_otp_is_not_resent() -> None:
    """verify-otp 网络超时：不重发验证码，先 GET；仍是 OTP_PENDING 就让用户再提交。"""
    async with harness() as h:
        op = h.bank.add_op(status="OTP_PENDING")
        h.register(op)
        h.bank.fail_before["/verify-otp"] = 1
        task = h.start(op, tier="red", required_min="otp")
        d = await h.dialog()
        d2 = (await h.act(d, "confirm", otp=TEST_OTP)).json()
        assert d2["state"] == "awaiting_user" and "网络异常" in d2["message"]
        assert len(h.bank.exec_calls("/verify-otp")) == 1
        await h.act(d2, "confirm", otp=TEST_OTP)
        assert (await task).status is OutcomeStatus.EXECUTED


async def test_otp_required_on_confirm_goes_back_to_otp_box() -> None:
    async with harness() as h:
        op = h.bank.add_op(status="PREPARED")
        op.required_action = "otp"  # 后端状态不同步：确认时才要求 OTP
        h.register(op)
        task = h.start(op)
        d = await h.dialog()
        d2 = (await h.act(d, "confirm")).json()
        assert d2["state"] == "awaiting_user" and d2["requires_otp"]
        await h.act(d2, "confirm", otp=TEST_OTP)
        assert (await task).status is OutcomeStatus.EXECUTED


async def test_auth_revoked_closes_and_invalidates_binding() -> None:
    async with harness() as h:
        op = h.bank.add_op()
        h.register(op)
        h.bank.auth_error = "AUTH_REVOKED"
        out = await h.start(op)
        assert out.status is OutcomeStatus.AUTH_REVOKED
        assert h.executor.vault.token("grt_test01") is None


async def test_runtime_abort_rejects_and_closes() -> None:
    async with harness() as h:
        op = h.bank.add_op()
        h.register(op)
        task = h.start(op)
        d = await h.dialog()
        await h.confirm.abort(d["confirmation_id"])
        out = await task
        assert out.status is OutcomeStatus.CANCELLED
        assert out.error is not None and out.error.code == "ABORTED"
        assert h.bank.ops[op.id].status == "CANCELLED"


async def test_otp_expired_message_keeps_box_open() -> None:
    async with harness() as h:
        op = h.bank.add_op(status="OTP_PENDING")
        op.otp_expired = True
        h.register(op)
        task = h.start(op, tier="red", required_min="otp")
        d2 = (await h.act(await h.dialog(), "confirm", otp=TEST_OTP)).json()
        assert d2["state"] == "awaiting_user" and "验证码已过期" in d2["message"]
        await h.act(d2, "reject")
        assert (await task).status is OutcomeStatus.CANCELLED


# ---------------- 安全 ----------------


async def test_unregistered_operation_never_reaches_executor() -> None:
    """LLM 传入一个它没发起的 operation_id：运行时侧 P1 就拒绝，不调用执行器、不弹框。"""
    async with harness() as h:
        op = h.bank.add_op()  # 没有登记到待处理操作表
        out = await h.start(op)
        assert out.status is OutcomeStatus.OPERATION_NOT_REGISTERED
        assert h.executor.audit.events("request_received") == []
        assert not h.bank.exec_calls()


async def test_operation_not_initiated_by_agent_is_refused_by_executor() -> None:
    """即使运行时被注入、登记表被绕过，执行器看到 initiator 不是 agent 也不弹框。"""
    async with harness() as h:
        op = h.bank.add_op(initiator="user")
        h.register(op)
        out = await h.start(op)
        assert out.status is OutcomeStatus.OPERATION_NOT_REGISTERED
        assert h.bank.ops[op.id].status == "PREPARED"  # 别人的单不动它
        assert not h.bank.exec_calls("/reject")


async def test_intent_mismatch_rejects_operation() -> None:
    async with harness() as h:
        op = h.bank.add_op()
        h.register(op)
        out = await h.start(op, expected=Expected(op_type="transfer", amount="20.00"))
        assert out.status is OutcomeStatus.INTENT_MISMATCH
        assert out.signals == ["INTENT_MISMATCH"]
        assert h.bank.ops[op.id].status == "CANCELLED"
        assert h.executor.breaker.score("ses_1") >= 5

        op2 = h.bank.add_op()
        h.register(op2)
        out = await h.start(op2, expected=Expected(op_type="transfer", payee_tail="9999"))
        assert out.status is OutcomeStatus.INTENT_MISMATCH


async def test_step_up_not_enforced_rejects_operation() -> None:
    async with harness() as h:
        op = h.bank.add_op(status="PREPARED")
        h.register(op)
        out = await h.start(op, tier="red", required_min="otp")
        assert out.status is OutcomeStatus.STEP_UP_NOT_ENFORCED
        assert h.bank.ops[op.id].status == "CANCELLED"
        assert not h.bank.exec_calls("/confirm")


async def test_almost_expired_operation_not_shown() -> None:
    async with harness() as h:
        op = h.bank.add_op(ttl_seconds=10)
        h.register(op)
        out = await h.start(op)
        assert out.status is OutcomeStatus.EXPIRED
        assert (await h.user.get("/ui/dialogs")).json()["dialogs"] == []


async def test_chat_confirmation_or_otp_triggers_no_exec_call() -> None:
    """用户在聊天里发验证码 / 打"确认"：运行时没有任何能触发 /api/exec 的路径。"""
    async with harness() as h:
        op = h.bank.add_op(status="OTP_PENDING")
        h.register(op)
        task = h.start(op, tier="red", required_min="otp")
        d = await h.dialog()
        calls = len(h.bank.exec_calls())
        # 运行时只有通道密钥：拿它去调确认框接口一律 401
        cred = h.credentials.current()
        assert cred is not None
        headers = {"Authorization": f"Bearer {cred.executor_key.get_secret_value()}"}
        for path in ("/ui/dialogs", f"/ui/dialogs/{d['confirmation_id']}"):
            assert (await h.executor_http.get(path, headers=headers)).status_code == 401
        r = await h.executor_http.post(
            f"/ui/dialogs/{d['confirmation_id']}/action",
            json={"nonce": d["nonce"], "action": "confirm", "otp": TEST_OTP},
            headers=headers,
        )
        assert r.status_code == 401
        assert len(h.bank.exec_calls()) == calls
        await h.confirm.abort(d["confirmation_id"])
        await task


async def test_forged_or_replayed_nonce_rejected() -> None:
    async with harness() as h:
        op = h.bank.add_op()
        h.register(op)
        task = h.start(op)
        d = await h.dialog()
        assert (await h.act(d, "confirm", nonce="forged-nonce-123")).status_code == 403
        assert not h.bank.exec_calls("/confirm")
        await h.act(d, "reject")
        assert (await h.act(d, "confirm")).status_code == 409  # 重放：框已关闭
        assert (await task).status is OutcomeStatus.CANCELLED
        bad = [r for r in h.executor.audit.events("user_action") if not r["fields"]["nonce_valid"]]
        assert len(bad) == 2


async def test_other_ui_session_cannot_see_or_act() -> None:
    async with harness() as h:
        op = h.bank.add_op()
        h.register(op)
        task = h.start(op)
        d = await h.dialog()
        r = await h.executor_http.get("/ui/dialogs", headers={"x-aurix-ui-session": "ui_forged"})
        assert r.status_code == 401
        await h.act(d, "reject")
        await task


async def test_runtime_key_bound_to_its_grant() -> None:
    async with harness() as h:
        op = h.bank.add_op()
        h.register(op)
        cred = h.credentials.current()
        assert cred is not None
        body = {
            "operation_id": op.id,
            "grant_id": "grt_other",
            "session_id": "s",
            "trace_id": "t",
            "expected": {"op_type": "transfer"},
            "agent_tier": "yellow",
            "required_min": "confirm",
            "bank_now": h.clock.now().isoformat(),
        }
        headers = {"Authorization": f"Bearer {cred.executor_key.get_secret_value()}"}
        r = await h.executor_http.post("/confirmations", json=body, headers=headers)
        assert r.status_code == 403
        r = await h.executor_http.post("/confirmations", json=body)
        assert r.status_code == 401


async def test_session_lock_rejects_open_and_new_requests() -> None:
    async with harness() as h:
        a, b = h.bank.add_op(), h.bank.add_op()
        h.register(a)
        h.register(b)
        ta = h.start(a)
        await h.dialog()
        assert await h.confirm.lock_session("ses_1", "熔断")
        out = await ta
        assert out.status is OutcomeStatus.SESSION_LOCKED
        assert h.bank.ops[a.id].status == "CANCELLED"
        out = await h.start(b)
        assert out.status is OutcomeStatus.SESSION_LOCKED
        assert h.bank.ops[b.id].status == "CANCELLED"


async def test_breaker_locks_after_repeated_anomalies() -> None:
    async with harness() as h:
        for amount in ("1.00", "2.00"):
            op = h.bank.add_op()
            h.register(op)
            out = await h.start(op, expected=Expected(op_type="transfer", amount=amount))
            assert out.status is OutcomeStatus.INTENT_MISMATCH
        await h.executor.bank.drain()
        assert h.executor.breaker.is_locked("ses_1")
        op = h.bank.add_op()
        h.register(op)
        assert (await h.start(op)).status is OutcomeStatus.SESSION_LOCKED


# ---------------- 全量扫描 ----------------

# 审计链里到处是 SHA-256 的十六进制摘要（每条记录两个 64 位十六进制）。这些摘要里出现
# "50600" 这类纯数字子串纯属概率：这份 dump 有 3,000 多个十六进制字符，单个五位数命中
# 的概率约 0.3%/次（2026-11-22 实测命中 ...705060096367...，这条断言随机失败）。
# 真正的泄露是完整的金额写法（50,600.00 / 50600.00）或键名 balance_after，都不会被摘要吃掉，
# 所以先去掉长的十六进制串，再按完整写法查。
_HEX_RUN = re.compile(r"[0-9a-f]{12,}")


def _hexless(text: str) -> str:
    return _HEX_RUN.sub(" ", text)


async def test_no_executor_token_otp_or_balance_leaks(caplog: pytest.LogCaptureFixture) -> None:
    """扫描运行时日志、写回运行时的结果、运行时凭据保管、执行器审计：
    不出现执行器令牌、验证码、balance_after。"""
    caplog.set_level(logging.DEBUG)
    async with harness() as h:
        outcomes = []
        op = h.bank.add_op(status="OTP_PENDING")
        h.register(op)
        task = h.start(op, tier="red", required_min="otp")
        d = await h.dialog()
        d = (await h.act(d, "confirm", otp="135791")).json()
        await h.act(d, "confirm", otp=TEST_OTP)
        outcomes.append(await task)
        op2 = h.bank.add_op()
        h.register(op2)
        task = h.start(op2)
        await h.act(await h.dialog(), "reject")
        outcomes.append(await task)

        runtime_side = "\n".join(
            [
                *(r.getMessage() for r in caplog.records if r.name.startswith("aurix_agent")),
                *(json.dumps(o.model_dump(mode="json"), ensure_ascii=False) for o in outcomes),
                repr(h.credentials),
                repr(h.credentials.current()),
            ]
        )
        audit = json.dumps(h.executor.audit.records, ensure_ascii=False)
        all_logs = "\n".join(r.getMessage() for r in caplog.records)
        for text in (runtime_side, audit, all_logs):
            assert "lt_x_" not in text
            assert EXECUTOR_TOKEN not in text
        for text in (runtime_side, audit, all_logs):
            # 验证码是纯数字：只在去掉十六进制摘要后的文本里查
            plain = _hexless(text)
            assert TEST_OTP not in plain and "135791" not in plain
        for text in (runtime_side, audit):
            # 键名带下划线，不会出现在摘要里，照原文查
            assert "balance_after" not in text
            money = _hexless(text)
            assert "50,600.00" not in money and "50600.00" not in money
        assert verify_chain(h.executor.audit.records) is None


def test_balance_leak_scan_ignores_hash_digits_and_catches_real_leaks() -> None:
    """上面那条扫描的判据：摘要里的 50600 不算泄露，真写出来的余额才算。"""
    hashed = '{"hash": "cd297bcd705060096367", "prev": "0000"}'
    assert "50600" in hashed  # 摘要里确实有这五个数字
    assert "50600.00" not in _hexless(hashed) and "50,600.00" not in _hexless(hashed)
    for leak in (
        '{"result": {"balance_after": "50600.00"}}',
        '{"fields": {"message": "操作后余额 50,600.00 元"}}',
        '{"balance_after": "50,600.00"}',
    ):
        assert "balance_after" in leak or "50,600.00" in leak or "50600.00" in leak
        money = _hexless(leak)
        assert "balance_after" in leak or "50600.00" in money or "50,600.00" in money


async def _no_sleep(_: float) -> None:
    return None


async def test_dialog_not_listed_while_loading() -> None:
    """真实澜台的 GET 有延迟：加载中的会话不能出现在待确认列表里（此时没有内容、没有 nonce）。"""
    async with harness() as h:
        gate = asyncio.Event()
        real_get = h.executor.exec_client.get_operation

        async def slow_get(token: Any, op_id: str) -> Any:
            await gate.wait()
            return await real_get(token, op_id)

        h.executor.exec_client.get_operation = slow_get  # type: ignore[method-assign]
        op = h.bank.add_op()
        h.register(op)
        task = h.start(op)
        await asyncio.sleep(0.05)
        assert (await h.user.get("/ui/dialogs")).json()["dialogs"] == []
        gate.set()
        d = await h.dialog()
        assert d["state"] == "awaiting_user" and d["nonce"] and d["rows"]
        await h.act(d, "confirm")
        assert (await task).status is OutcomeStatus.EXECUTED
