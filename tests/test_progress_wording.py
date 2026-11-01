"""步骤条文案（`runtime/service.py` 的 `_progress_detail`）：说人话，但不能瞎说。

这里的用例都按运行时**实际写入**的审计取值来测：工具参数长什么样、确认结果用哪个枚举，都与
`analysis/tools.py`、`graph/runner.py`、`confirm_client/models.py` 对齐，避免出现"照猜的枚举
写映射，写错了也没人发现"。
"""

from __future__ import annotations

from typing import Any

import pytest

from aurix_agent.confirm_client.models import AgentOutcomeStatus, OutcomeStatus
from aurix_agent.runtime.service import _CONFIRM_STATUS_SAY, _progress_detail


@pytest.mark.parametrize(
    ("period", "want"),
    [
        # `bill_report.period` 的真实取值见 `analysis/tools.py`：YYYY-MM / YYYY / last12m
        ("2026-10", "2026 年 10 月"),
        ("2026", "2026 年"),
        ("last12m", "最近 12 个月"),
    ],
)
def test_bill_period_is_rendered_as_plain_words(period: str, want: str) -> None:
    text = _progress_detail("tool_call", {"tool": "bill_report", "args": {"period": period}})
    assert want in text
    # 模型传进来的内部取值不能直接甩给用户看（曾经把 last12m 原样显示出来）
    for raw in ("last12m", "last_month", "this_month"):
        assert raw not in text


def test_reference_ids_are_not_shown_to_users() -> None:
    """`sec_*` / `ext_*` 是运行时内部占位符，步骤条是用户可见的，不能回显。"""
    for ref in ("sec_phone_01", "ext_payee_02", "sec_acct_01"):
        assert _progress_detail("tool_call", {"tool": "list_payees", "args": {"q": ref}}) == (
            "正在核对收款人"
        )
    # 用户自己的说法照常带上，读起来像真人客服
    said = _progress_detail("tool_call", {"tool": "list_payees", "args": {"q": "李四"}})
    assert "李四" in said


def test_confirm_status_map_only_uses_real_status_codes() -> None:
    """映射表的键必须来自两个真实枚举，否则就是又一个"照猜的枚举写文案"。"""
    known = {s.value for s in AgentOutcomeStatus} | {s.value for s in OutcomeStatus}
    assert set(_CONFIRM_STATUS_SAY) <= known


@pytest.mark.parametrize(
    ("status", "want"),
    [
        ("APPROVED", "你已确认"),
        ("CANCELLED", "你取消了这一步"),
        ("user_dismissed", "你关掉了确认框"),
        ("EXECUTOR_UNAVAILABLE", "确认服务没连上"),
        # 银行侧操作确认回写的是 OutcomeStatus
        ("BLOCKED", "银行拦下了这一步"),
        ("EXECUTED", "银行已经受理"),
        ("OTP_LOCKED", "验证码错太多次"),
    ],
)
def test_confirmation_says_what_actually_happened(status: str, want: str) -> None:
    data: dict[str, Any] = {"kind": "plan_approval", "status": status}
    assert want in _progress_detail("confirmation", data)


def test_unfinished_confirmation_waits_but_finished_one_never_does() -> None:
    # 还没结果：等用户在框里核对
    assert "等你" in _progress_detail("confirmation", {"kind": "plan_approval"})
    # 有结果（哪怕是从没见过的结果码）就不能再说"等你核对"，否则用户以为框还开着
    for status in ("SOME_NEW_CODE", "FAILED", "AUTH_REVOKED"):
        said = _progress_detail("confirmation", {"operation_id": "op_1", "status": status})
        assert "等你" not in said, (status, said)
