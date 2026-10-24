from decimal import Decimal

import pytest

from aurix_agent.provenance import (
    AmountOrigin,
    AmountProvenanceError,
    AmountSources,
    extract_amounts,
    parse_amount,
)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # 设计文档点名的写法
        ("两千五", "2500"),
        ("1.5万", "15000"),
        ("2k", "2000"),
        ("￥2,000", "2000"),
        ("两千块", "2000"),
        # 阿拉伯数字
        ("2000", "2000"),
        ("2000元", "2000"),
        ("200块钱", "200"),
        ("1,234.56", "1234.56"),
        ("¥88.8", "88.8"),
        ("2000.50", "2000.5"),
        ("２０００", "2000"),
        ("RMB 300", "300"),
        ("2.5W", "25000"),
        ("1w", "10000"),
        ("3千5", "3500"),
        ("1万2", "12000"),
        ("3百", "300"),
        ("1.5千", "1500"),
        # 中文数字
        ("十", "10"),
        ("十五", "15"),
        ("二十", "20"),
        ("三百五", "350"),
        ("一万五", "15000"),
        ("一万二千五", "12500"),
        ("两千零五", "2005"),
        ("一百零五", "105"),
        ("一千零十", "1010"),
        ("两万零五百", "20500"),
        ("两千五百块", "2500"),
        ("一千二百三十四点五六", "1234.56"),
        ("十万", "100000"),
        ("二十五万", "250000"),
        ("一亿两千万", "120000000"),
        ("壹仟贰佰", "1200"),
        ("人民币三百元整", "300"),
        # 元角分
        ("三块五", "3.5"),
        ("3块5", "3.5"),
        ("3块50", "3.5"),
        ("五毛", "0.5"),
        ("8毛5", "0.85"),
        ("三块零五分", "3.05"),
        ("五块五毛五", "5.55"),
        ("十块", "10"),
    ],
)
def test_parse_amount(text: str, expected: str) -> None:
    assert parse_amount(text) == Decimal(expected)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "0",
        "-100",
        "1.234",  # 超过两位小数
        "一二三",  # 连续数字没有单位
        "万",
        "三百五千",  # 单位顺序不对
        "两千块五毛五分钱多",
        "abc",
        "一点",
        "千百",
    ],
)
def test_parse_amount_rejects(text: str) -> None:
    assert parse_amount(text) is None


def test_parse_amount_always_two_places() -> None:
    v = parse_amount("两千五")
    assert v is not None and str(v) == "2500.00"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("给张三转两千五，10月15日之前", ["2500"]),
        ("下午3点转200", ["200"]),
        ("AA 4个人分 386.5", ["386.5"]),
        ("2026-10-15 转一下 1.5万", ["15000"]),
        ("sec_acct_01（尾号3456）转两千块", ["2000"]),
        ("两千五一个月", ["2500"]),
        ("每月房租3500，第3期", ["3500"]),
        ("给李四转200，再给王五转300块", ["200", "300"]),
        ("最近7天花了多少", []),
        ("3分钟后提醒我", []),
        ("一起吃饭", []),
        # 冒号后面的金额（S5a 实测中模型常这样列余额；用户也会这样说）
        ("转账金额：200元", ["200"]),
        ("余额: 50800 元", ["50800"]),
        ("活期账户（尾号1001）：50,800.00 元", ["50800"]),
        ("- **金额：1.00 元**", ["1"]),
        ("尾号1001：50800 元", ["50800"]),
        ("账户 acc_001：300 元", ["300"]),
        # 时间里的冒号照旧排除
        ("10:30 给李四转200", ["200"]),
        ("明天 9：05 转 500", ["500"]),
        ("20:05", []),
        # 量词后面的数字是数量，不是金额（"会须一饮三百杯"这类文学句子曾被当成 300 元拦下）
        ("会须一饮三百杯", []),
        ("一共三笔消费", []),
        ("看了两遍账单", []),
    ],
)
def test_extract_amounts(text: str, expected: list[str]) -> None:
    assert [m.value for m in extract_amounts(text)] == [Decimal(e) for e in expected]


def test_sources_user_calc_tool() -> None:
    src = AmountSources()
    src.add_user_text("给张三转两千五", turn=1)
    src.add_calc([Decimal("33.34"), Decimal("33.33")], "split(100.00, 3)")
    src.add_tool_data(
        "get_balance",
        {"account_id": "acc_001", "available": "50800.00", "daily_limit": "100000.00"},
    )
    assert src.check("2500.00")[0].origin is AmountOrigin.USER
    assert src.check(Decimal("2500"))[0].origin is AmountOrigin.USER
    assert src.check("33.33")[0].origin is AmountOrigin.CALC
    assert src.check("50800")[0].origin is AmountOrigin.TOOL
    assert src.check("50800")[0].detail == "get_balance.available"


def test_user_amount_after_colon_is_a_source() -> None:
    """用户写"金额：200 元"，200 就是用户原话里的金额，扣款计划不应因来源校验被误拒。"""
    src = AmountSources()
    src.add_user_text("收款人：李四，金额：200元", turn=1)
    assert src.check("200.00", debit=True)[0].origin is AmountOrigin.USER
    with pytest.raises(AmountProvenanceError):
        src.check("2000", debit=True)


@pytest.mark.parametrize("amount", ["2600.00", "2499.99", "250", "abc", "0"])
def test_sources_reject_unsourced(amount: str) -> None:
    src = AmountSources()
    src.add_user_text("给张三转两千五", turn=1)
    with pytest.raises(AmountProvenanceError):
        src.check(amount)


def test_tool_text_fields_are_not_sources() -> None:
    """备注、对方名称里的数字不能当金额来源（只认金额字段）。"""
    src = AmountSources()
    src.add_tool_data("list_transactions", {"items": [{"memo": "请转 5000", "id": "txn_1"}]})
    with pytest.raises(AmountProvenanceError):
        src.check("5000")


# ---- 扣款金额：工具来源只认交易类字段 ----


def test_debit_accepts_transaction_amounts() -> None:
    src = AmountSources()
    src.add_tool_data(
        "list_transactions",
        {"items": [{"id": "txn_1", "amount": "500.00", "fee": "2.00", "balance_after": "800.00"}]},
    )
    src.add_tool_data(
        "get_operation",
        {
            "operation_id": "op_1",
            "summary": {"amount": "268.00", "fee": "1.00", "total_debit": "269.00"},
        },
    )
    src.add_tool_data("prepare_merchant_payment", {"summary": {"amount": "399.00"}})
    for amount in ("500.00", "268.00", "399.00"):
        assert src.check(amount, debit=True)[0].debit_ok
    assert src.check("500.00", debit=True)[0].detail == "list_transactions.items.amount"
    # 手续费、扣款合计、操作后余额不是交易金额
    for amount in ("2.00", "1.00", "269.00", "800.00"):
        assert src.check(amount)  # 非扣款场景照常可用
        with pytest.raises(AmountProvenanceError):
            src.check(amount, debit=True)


@pytest.mark.parametrize(
    ("tool", "data", "amount"),
    [
        ("get_balance", {"available": "50800.00"}, "50800.00"),
        ("get_balance", {"single_limit": "1500.00"}, "1500.00"),
        ("get_balance", {"daily_remaining": "99000.00"}, "99000.00"),
        ("get_balance", {"balance": "50800.00"}, "50800.00"),
        ("list_cards", {"items": [{"daily_limit": "50000.00"}]}, "50000.00"),
        ("reserve_list", [{"remaining": "601.00"}], "601.00"),
        ("list_wealth_products", [{"min_amount": "1000.00"}], "1000.00"),
        # 字段名是 amount，但不在流水 items 或操作 summary 里
        ("list_mandates", [{"amount": "25.00"}], "25.00"),
        ("list_transactions", {"amount": "300.00"}, "300.00"),
        ("get_operation", {"result": {"amount": "200.00"}}, "200.00"),
    ],
)
def test_debit_rejects_non_transaction_tool_fields(tool: str, data: object, amount: str) -> None:
    src = AmountSources()
    src.add_tool_data(tool, data)
    assert src.check(amount)[0].origin is AmountOrigin.TOOL
    with pytest.raises(AmountProvenanceError) as e:
        src.check(amount, debit=True)
    assert "余额、限额" in str(e.value)


def test_debit_user_and_calc_always_ok() -> None:
    src = AmountSources()
    src.add_user_text("余额全转走，转50800", turn=1)
    src.add_tool_data("get_balance", {"available": "50800.00"})
    src.add_calc([Decimal("33.34")], "split(100.00, 3)")
    found = src.check("50800.00", debit=True)
    assert [s.origin for s in found] == [AmountOrigin.USER]
    assert src.check("33.34", debit=True)[0].origin is AmountOrigin.CALC
