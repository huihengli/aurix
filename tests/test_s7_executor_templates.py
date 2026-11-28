"""S7 执行器确认框模板：记忆的记住 / 忘掉、定时提醒与 AA 跟踪。

标题、标签、固定说明都来自执行器模板，运行时只给参数值。
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest

from aurix_executor.approvals import AgentConfirmationRequest, AgentStep, render_agent_dialog
from aurix_executor.dialog.templates import INCOME_NOTICE, SCHEDULE_NOTICE, TemplateError
from executor_harness import T0

HASH = "0" * 64


def _req(kind: str, **kw: Any) -> AgentConfirmationRequest:
    base: dict[str, Any] = {
        "kind": kind,
        "grant_id": "grt_1",
        "session_id": "ses_1",
        "trace_id": "trc_1",
        "plan_id": "pln_1",
        "node_id": "n1",
        "payload_hash": HASH,
        "bank_now": T0,
    }
    return AgentConfirmationRequest(**{**base, **kw})


def _render(req: AgentConfirmationRequest) -> dict[str, Any]:
    return render_agent_dialog("acf_1", req, T0 + timedelta(minutes=2)).model_dump()


def test_memory_write_remember_and_forget_titles() -> None:
    d = _render(_req("memory_write", memory={"relation": "爱人", "birthday": "11-22"}))
    assert d["title"] == "要我记住以下信息吗？"
    forget = _render(_req("memory_write", memory={"forget": "爱人"}))
    assert forget["title"] == "要我忘掉以下信息吗？"
    with pytest.raises(TemplateError):  # 同一个框里不能既记又忘
        _render(_req("memory_write", memory={"forget": "爱人", "relation": "妈妈"}))
    with pytest.raises(TemplateError):  # 生日格式不对
        _render(_req("memory_write", memory={"birthday": "十一月"}))


def test_schedule_dialog_has_fixed_notice_and_checked_format() -> None:
    step = AgentStep(
        node_id="n1",
        tool="schedule_create",
        params={
            "payee": "李四 ****1234",
            "amount": "2000.00",
            "schedule": "每月 1 日",
            "note": "生活费",
        },
    )
    d = _render(_req("agent_action", steps=[step]))
    assert d["title"] == "请确认以下操作：设置定时提醒"
    assert SCHEDULE_NOTICE in d["notes"]
    labels = {r["label"] for r in d["rows"]}
    assert {"提醒时间", "收款方", "金额"} <= labels
    bad = step.model_copy(update={"params": {"schedule": "每天"}})
    with pytest.raises(TemplateError):
        _render(_req("agent_action", steps=[bad]))


def test_aa_and_cancel_are_agent_actions_and_plan_steps() -> None:
    aa = AgentStep(
        node_id="n1",
        tool="aa_track",
        params={"participants": "张三、李四", "amount": "300.00", "note": "聚餐"},
    )
    assert _render(_req("agent_action", steps=[aa]))["title"] == "请确认以下操作：跟踪 AA 收款"
    cancel = AgentStep(node_id="n2", tool="trigger_cancel", params={"note": "交物业费"})
    plan = _render(_req("plan_approval", node_id=None, steps=[aa, cancel]))
    assert [s["title"] for s in plan["steps"]] == [
        "1. 跟踪 AA 收款",
        "2. 取消提醒、AA 跟踪或固定收入",
    ]


def test_income_dialog_is_a_local_calendar_entry_only() -> None:
    """每月固定收入的确认框：标题、参数标签、固定说明都来自执行器模板。

    固定说明必须写清"只作预计入账、不进可用余额与预留"——这是它与定时转账的根本区别。
    """
    step = AgentStep(
        node_id="n1",
        tool="income_create",
        params={"income_name": "工资", "income_schedule": "每月 10 日", "amount": "8000.00"},
    )
    d = _render(_req("agent_action", steps=[step]))
    assert d["title"] == "请确认以下操作：设置每月固定收入"
    assert INCOME_NOTICE in d["notes"]
    labels = {r["label"] for r in d["rows"]}
    # 收入名称与提醒事项一样是用户原话的自由文本：照实标"助手填写"，让用户自己核对
    assert {"收入名称（助手填写）", "每月入账日", "金额"} <= labels
    # 入账账户只显示尾号，且格式由模板校验
    masked = step.model_copy(update={"params": {"income_account": "活期账户 ****1001"}})
    rows = {r["label"]: r["value"] for r in _render(_req("agent_action", steps=[masked]))["rows"]}
    assert rows["入账账户"] == "活期账户 ****1001"
    bad = step.model_copy(update={"params": {"income_schedule": "每月第 10 天"}})
    with pytest.raises(TemplateError):
        _render(_req("agent_action", steps=[bad]))
