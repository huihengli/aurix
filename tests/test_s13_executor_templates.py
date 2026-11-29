"""S13 执行器确认框模板：自动存钱（`docs/自动存钱设计.md` §9）。

标题、标签、固定说明都来自执行器模板，运行时只给参数值；分期安排那一行是代码算出来的日程，
格式由模板逐字校验（模型改不动）。固定说明必须写清"钱不会从账户转走"。
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest

from aurix_executor.approvals import AgentConfirmationRequest, AgentStep, render_agent_dialog
from aurix_executor.dialog.templates import (
    SAVINGS_ADJUST_NOTICE,
    SAVINGS_CANCEL_NOTICE,
    SAVINGS_CREATE_NOTICE,
    TemplateError,
)
from executor_harness import T0

HASH = "0" * 64
CREATE = AgentStep(
    node_id="n1",
    tool="savings_create",
    params={
        "saving_purpose": "买手机",
        "saving_account": "活期账户 ****1001",
        "saving_target": "200.00",
        "saving_deadline": "2026-11-11",
        "saving_plan": "2026-11-01 起每天 20.00 元，共 10 期",
    },
)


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


def test_savings_create_dialog_shows_the_schedule_and_the_boundary() -> None:
    d = _render(_req("agent_action", steps=[CREATE]))
    assert d["title"] == "请确认以下操作：设置自动存钱"
    assert SAVINGS_CREATE_NOTICE in d["notes"]
    rows = {r["label"]: r["value"] for r in d["rows"]}
    assert rows["存钱用途（助手填写）"] == "买手机"
    assert rows["付款账户"] == "活期账户 ****1001"
    assert rows["目标金额"] == "200.00 元"
    assert rows["要攒到的日子"] == "2026-11-11"
    # 分期安排是代码算好的日程：不是自由文本，也不标"助手填写"
    assert rows["分期安排"] == "2026-11-01 起每天 20.00 元，共 10 期"
    # 固定说明必须说清"钱不会从账户转走"，这是它与自动扣款的根本区别
    assert "不会从你的账户转走" in SAVINGS_CREATE_NOTICE


@pytest.mark.parametrize(
    "params",
    [
        {"saving_plan": "每天 20 元"},  # 不是代码算出来的写法
        {"saving_plan": "2026-11-01 起每 3 天 20.00 元，共 4 期。"},  # 多了标点
        {"saving_target": "200"},  # 金额必须是两位小数
        {"saving_deadline": "11-11"},
        {"saving_account": "活期账户 1001"},  # 只能显示尾号
    ],
)
def test_savings_dialog_rejects_off_format_params(params: dict[str, Any]) -> None:
    step = CREATE.model_copy(update={"params": {**CREATE.params, **params}})
    with pytest.raises(TemplateError):
        _render(_req("agent_action", steps=[step]))


def test_savings_cancel_dialog_releases_the_occupation() -> None:
    step = AgentStep(node_id="n1", tool="savings_cancel", params={"saving_purpose": "买手机"})
    d = _render(_req("agent_action", steps=[step]))
    assert d["title"] == "请确认以下操作：停用自动存钱"
    assert SAVINGS_CANCEL_NOTICE in d["notes"]
    assert "立即释放" in SAVINGS_CANCEL_NOTICE
    rows = {r["label"]: r["value"] for r in d["rows"]}
    assert rows["存钱用途（助手填写）"] == "买手机"


def test_savings_adjust_dialog_says_the_saved_part_does_not_move() -> None:
    step = AgentStep(
        node_id="n1",
        tool="savings_adjust",
        params={
            "saving_purpose": "买手机",
            "saving_account": "活期账户 ****1001",
            "saving_target": "500.00",
            "saving_deadline": "2026-11-20",
            "saving_plan": "2026-11-01 起每天 24.00 元，共 20 期",
        },
    )
    d = _render(_req("agent_action", steps=[step]))
    assert d["title"] == "请确认以下操作：调整自动存钱"
    assert SAVINGS_ADJUST_NOTICE in d["notes"]
    assert "已经攒下的钱不动" in SAVINGS_ADJUST_NOTICE
    rows = {r["label"]: r["value"] for r in d["rows"]}
    assert rows["目标金额"] == "500.00 元" and rows["要攒到的日子"] == "2026-11-20"
    assert rows["分期安排"] == "2026-11-01 起每天 24.00 元，共 20 期"


def test_savings_create_can_be_a_step_in_a_plan() -> None:
    plan = _render(_req("plan_approval", node_id=None, steps=[CREATE]))
    assert [s["title"] for s in plan["steps"]] == ["1. 设置自动存钱"]
