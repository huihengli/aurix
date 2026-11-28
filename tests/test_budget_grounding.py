"""回复防幻觉：攒钱测算说"不够"时不能保证一定拿得出（`docs/实施计划.md` S12.2）。

`overpromise` 只在**本轮真的调过** `budget_goal_check` 且结论是 `short` / `ok_with_income` 时
生效（`Evidence.budget_verdict`，由 `graph/loop.py` 从工具结果登记）：按当前安排本来就够时说"够"
不是过度承诺，带否定词的"不能保证"是在提示风险。
"""

from __future__ import annotations

from aurix_agent.compose.grounding import BUDGET_HINT, Evidence, check_reply, feedback


def test_overpromise_is_flagged_only_when_the_numbers_fall_short() -> None:
    text = "放心吧，到时候你一定能攒出这笔钱。"
    short = Evidence(budget_verdict="short")
    assert [i.kind for i in check_reply(text, short, success_allowed=False)] == ["overpromise"]
    # 要靠预计入账才够时同样不能说"保证/一定"
    rely = Evidence(budget_verdict="ok_with_income")
    assert [i.kind for i in check_reply(text, rely, success_allowed=False)] == ["overpromise"]
    # 按现在的安排就够（ok），或者说这话的不是这一轮（没调过测算工具）：不判
    assert check_reply(text, Evidence(budget_verdict="ok"), success_allowed=False) == []
    assert check_reply(text, Evidence(), success_allowed=False) == []


def test_negated_overpromise_is_not_flagged() -> None:
    """「不能保证你一定攒到」是在提示风险，不是过度承诺。"""
    ev = Evidence(budget_verdict="short")
    assert check_reply("我不能保证你一定攒到，按现在算还差一些。", ev, success_allowed=False) == []


def test_overpromise_feedback_tells_the_model_what_to_say() -> None:
    ev = Evidence(budget_verdict="short")
    issues = check_reply("肯定能够。", ev, success_allowed=False)
    assert [i.kind for i in issues] == ["overpromise"]
    advice = feedback(issues)
    assert BUDGET_HINT in advice
    # 这类问题不是数字找不到，不要顺带要求它补算合计
    assert "必须来自本轮工具结果" not in advice
