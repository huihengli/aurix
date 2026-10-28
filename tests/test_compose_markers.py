"""系统注记清理（`compose/markers.py`、`docs/Agent详细设计.md` §9 4c）。

模型会把写进上下文的"给用户的选项，用户可以回复编号"这段注记当成回复格式抄出来：气泡最上面
是一行〔给用户的选项，用户可以回复编号〕，下面才是 1./2. 两个账户。注记对用户没有意义，
必须去掉；选项本身照常展示。
"""

from __future__ import annotations

from aurix_agent.compose.markers import strip_markers
from aurix_agent.graph.session import OPTIONS_HEAD, _options_note


def test_the_note_the_model_sees_is_stripped_from_a_reply() -> None:
    reply = "请选择转出账户。" + _options_note(["活期账户（尾号1001）", "储蓄账户（尾号1002）"])
    text, stripped = strip_markers(reply)
    assert stripped == 1
    assert "给用户的选项" not in text
    # 选项本身照常留着，编号与内容都还在
    assert text.strip().splitlines() == [
        "请选择转出账户。",
        "1. 活期账户（尾号1001）",
        "2. 储蓄账户（尾号1002）",
    ]


def test_a_marker_only_reply_leaves_nothing_behind() -> None:
    assert strip_markers(OPTIONS_HEAD) == ("", 1)
    # 去掉了括号的同一句话同样去掉
    assert strip_markers("给用户的选项，用户可以回复编号") == ("", 1)


def test_brackets_that_are_not_system_notes_stay() -> None:
    """引用编号标签、验证码占位符要显示给用户，不能当成注记删掉。"""
    for text in (
        "验证码已发送，请输入〔验证码已隐藏〕。",
        "〔验证码已隐藏〕已收到，正在办理。",
        "卡号 ****8821（尾号 8821）在冻结状态。",
    ):
        assert strip_markers(text) == (text, 0)
    # 句中提到的"给用户的选项"不是整行注记，不动
    assert strip_markers("我给用户的选项只有这两个。") == ("我给用户的选项只有这两个。", 0)
