"""计划视图里每次运行的结果字段（docs/前端UIUX优化方案v2.md §4.5 结果卡）。

结果卡只能在确定性事实成立时说"办成了"（AGENTS.md §4.6）：澜台 EXECUTED，或直接生效接口
changed=true；其余情况一律不给 `effect`。结果字段走白名单，余额与内部编号不外传。
"""

from __future__ import annotations

from aurix_agent.graph.state import NodeRun, NodeStatus, run_view


def _run(**kw: object) -> NodeRun:
    base: dict[str, object] = {"key": "n1", "node_id": "n1", "tool": "prepare_transfer"}
    base.update(kw)
    return NodeRun(**base)  # type: ignore[arg-type]


def test_executed_transfer_carries_whitelisted_receipt() -> None:
    r = _run(
        status=NodeStatus.DONE,
        outcome="EXECUTED",
        display={"amount": "200.00", "payee": "张三（尾号3301）"},
        result={
            "transaction_id": "txn_5b1e7c6d2f",
            "fee": "0.00",
            "executed_at": "2026-10-09T14:05:07+01:00",
            "holding_id": "hld_1",
            "balance_after": "9800.00",
        },
    )
    v = run_view(r)
    assert v["effect"] == "executed"
    assert v["result"] == {
        "transaction_id": "txn_5b1e7c6d2f",
        "executed_at": "2026-10-09T14:05:07+01:00",
        "fee": "0.00",
    }
    assert v["display"] == {"amount": "200.00", "payee": "张三（尾号3301）"}


def test_not_done_has_no_effect_or_result() -> None:
    for status in (
        NodeStatus.PREPARED,
        NodeStatus.CONFIRMING,
        NodeStatus.BLOCKED,
        NodeStatus.FAILED,
    ):
        v = run_view(_run(status=status, outcome="EXECUTED", result={"transaction_id": "txn_x"}))
        assert "effect" not in v and "result" not in v


def test_done_without_executed_outcome_is_not_reported_as_executed() -> None:
    v = run_view(_run(status=NodeStatus.DONE, outcome=None, result={"transaction_id": "txn_x"}))
    assert "effect" not in v
    assert v["result"] == {"transaction_id": "txn_x"}


def test_direct_effect_uses_changed_flag() -> None:
    assert (
        run_view(_run(tool="freeze_card", status=NodeStatus.DONE, changed=True))["effect"]
        == "changed"
    )
    assert (
        run_view(_run(tool="freeze_card", status=NodeStatus.DONE, changed=False))["effect"]
        == "unchanged"
    )


def test_read_nodes_never_expose_result() -> None:
    v = run_view(
        _run(
            tool="get_balance", status=NodeStatus.DONE, result={"amount": "1.00", "available": "9"}
        )
    )
    assert "result" not in v and "effect" not in v


def test_non_scalar_and_bool_values_are_dropped() -> None:
    v = run_view(
        _run(
            status=NodeStatus.DONE,
            outcome="EXECUTED",
            result={"fee": True, "amount": {"x": 1}, "shares": 100},
        )
    )
    assert v["result"] == {"shares": "100"}
