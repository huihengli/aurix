"""澜台账户类型代码 → 中文展示名（aurix_agent.bank.labels）。"""

from __future__ import annotations

from aurix_agent.bank.labels import account_kind_name
from aurix_agent.compose.cards import bill_card


def test_english_codes_map_to_lantai_wording() -> None:
    assert account_kind_name("demand") == "活期账户"
    assert account_kind_name("savings") == "储蓄账户"
    assert account_kind_name("saving") == "储蓄账户"
    assert account_kind_name("DEMAND") == "活期账户"


def test_unknown_english_code_is_not_shown() -> None:
    """认不出的代码不原样给用户看（不出现「brokerage账户」这种半中半英）。"""
    assert account_kind_name("brokerage") is None
    assert account_kind_name("") is None
    assert account_kind_name(None) is None


def test_chinese_kind_is_completed_with_suffix() -> None:
    assert account_kind_name("活期") == "活期账户"
    assert account_kind_name("储蓄账户") == "储蓄账户"


def test_bill_card_uses_mapped_name() -> None:
    month = {"period": "2026-10", "income": "0.00", "expense": "5.00"}
    card = bill_card(month, {"account_no_masked": "****1002", "type": "savings"})
    assert card is not None and card["account_name"] == "储蓄账户"
    card = bill_card(month, {"account_no_masked": "****1002", "type": "brokerage"})
    assert card is not None and "account_name" not in card
