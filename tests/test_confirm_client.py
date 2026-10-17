"""运行时一侧：P7 期望值生成与 P1（只为本会话登记过的操作发确认请求）。"""

from __future__ import annotations

import pytest

from aurix_agent.bank import BankError
from aurix_agent.confirm_client import Expected, OutcomeStatus, build_expected
from executor_harness import harness


def test_build_expected_transfer_by_account() -> None:
    exp = build_expected(
        "prepare_transfer",
        {
            "from_account_id": "acc_001",
            "payee_account_no": "6217000040003456",
            "payee_name": "张三",
            "amount": "2000",
        },
    )
    assert exp == Expected(
        op_type="transfer", amount="2000.00", payee_tail="3456", payee_name="张三"
    )
    assert "6217000040003456" not in exp.model_dump_json()


def test_build_expected_other_types() -> None:
    pay = build_expected(
        "prepare_merchant_payment",
        {"card_id": "crd_001", "merchant_id": "mch_flower", "amount": "399", "order_ref": "o1"},
        card_tail="0001",
        merchant_name="澜花坊",
    )
    assert (pay.op_type, pay.amount, pay.order_ref, pay.card_tail) == (
        "merchant_payment",
        "399.00",
        "o1",
        "0001",
    )
    loss = build_expected("prepare_card_report_loss", {"card_id": "crd_001"}, card_tail="0001")
    assert loss.amount is None and loss.op_type == "card_report_loss"
    with pytest.raises(BankError):
        build_expected("freeze_card", {"card_id": "crd_001"})


async def test_plan_node_mismatch_is_not_registered() -> None:
    async with harness() as h:
        op = h.bank.add_op()
        h.register(op, plan_id="pln_1", node_id="n1")
        out = await h.confirm.confirm_operation(
            h.pending,
            op.id,
            expected=Expected(op_type="transfer"),
            agent_tier="yellow",
            required_min="confirm",
            bank_now=h.clock.now(),
            session_id="s",
            trace_id="t",
            plan_id="pln_1",
            node_id="n2",
        )
        assert out.status is OutcomeStatus.OPERATION_NOT_REGISTERED
        assert not h.bank.exec_calls()


async def test_no_credentials_means_no_request() -> None:
    async with harness(authorize=False) as h:
        op = h.bank.add_op()
        h.register(op)
        out = await h.start(op)
        assert out.status is OutcomeStatus.AUTH_EXPIRED
        assert not h.bank.exec_calls()
