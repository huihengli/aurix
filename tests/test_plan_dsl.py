from decimal import Decimal
from typing import Any

import pytest

from aurix_agent.plan import (
    ExprError,
    PlanNode,
    PlanSchemaError,
    RefError,
    RefPath,
    bind_args,
    compile_expr,
    expand,
    iter_refs,
    output_lookup,
    parse_plan,
    parse_ref,
    resolve_path,
)

# ---- 计划结构 ----


def test_parse_plan_assigns_plan_id_and_aliases() -> None:
    plan = parse_plan(
        {
            "plan_id": "llm_chosen",  # 大模型给的 plan_id 被忽略
            "goal": "AA",
            "nodes": [
                {"id": "n1", "tool": "list_payees", "args": {}},
                {
                    "id": "n2",
                    "tool": "prepare_transfer",
                    "for_each": [1, 2],
                    "as": "p",
                    "depends_on": ["n1"],
                    "on_failure": "skip",
                },
            ],
        },
        plan_id="pln_1",
        turn=3,
    )
    assert plan.plan_id == "pln_1" and plan.created_from_turn == 3
    assert plan.nodes[1].as_ == "p" and plan.nodes[1].on_failure == "skip"


def test_empty_for_each_without_as_means_no_loop() -> None:
    plan = parse_plan(
        {"nodes": [{"id": "n1", "tool": "freeze_card", "for_each": [], "as": None}]},
        plan_id="pln_1",
    )
    assert plan.nodes[0].for_each is None
    # 写了循环变量的空列表不改写，仍由校验器判断
    looped = parse_plan(
        {"nodes": [{"id": "n1", "tool": "freeze_card", "for_each": [], "as": "c"}]},
        plan_id="pln_2",
    )
    assert looped.nodes[0].for_each == [] and looped.nodes[0].as_ == "c"


@pytest.mark.parametrize(
    "raw",
    [
        {"nodes": []},
        {"nodes": [{"id": "N1", "tool": "get_me"}]},  # id 格式
        {"nodes": [{"id": "n1", "tool": "get_me", "exec": "rm -rf /"}]},  # 多余字段
        {"nodes": [{"id": "n1", "tool": "get_me", "on_failure": "retry_forever"}]},
        {"nodes": [{"id": "n1", "tool": "get_me", "when": "1" * 300}]},
        {"goal": "x" * 300, "nodes": [{"id": "n1", "tool": "get_me"}]},
    ],
)
def test_parse_plan_rejects_bad_schema(raw: dict[str, Any]) -> None:
    with pytest.raises(PlanSchemaError):
        parse_plan(raw, plan_id="pln_1")


# ---- `$` 引用 ----


def test_parse_ref() -> None:
    assert parse_ref("$n1.items[0].id") == RefPath("n1", ("items", 0, "id"))
    assert parse_ref("$p") == RefPath("p", ())
    assert str(parse_ref("$n1.items[0].id")) == "$n1.items[0].id"
    assert parse_ref("plain") is None
    assert parse_ref("acc_001") is None


@pytest.mark.parametrize(
    "text",
    [
        "$n1.__class__",
        "$n1.items.__globals__",
        "$n1.items()",
        "$n1 + 1",
        "$N1.x",
        "$n1..x",
        "$n1[abc]",
        "$n1" + ".a" * 9,  # 路径过深
        "${n1}",
    ],
)
def test_parse_ref_rejects(text: str) -> None:
    with pytest.raises(RefError):
        parse_ref(text)


def test_resolve_path_only_mapping_and_list() -> None:
    data = {"items": [{"id": "pye_001"}], "obj": object()}
    assert resolve_path(data, ["items", 0, "id"]) == "pye_001"
    assert resolve_path(data, ["items", -1, "id"]) == "pye_001"
    with pytest.raises(RefError):
        resolve_path(data, ["items", 5])
    with pytest.raises(RefError):
        resolve_path(data, ["obj", "__class__"])
    with pytest.raises(RefError):
        resolve_path("text", ["upper"])


def test_iter_and_bind_refs() -> None:
    args = {"payee_id": "$n1.items[0].id", "amount": "200.00", "nested": {"x": ["$n2.v"]}}
    assert [w for w, _ in iter_refs(args)] == ["payee_id", "nested.x[0]"]
    outputs = {"n1": {"items": [{"id": "pye_001"}]}, "n2": {"v": 3}}
    bound = bind_args(args, output_lookup(outputs))
    assert bound == {"payee_id": "pye_001", "amount": "200.00", "nested": {"x": [3]}}
    with pytest.raises(RefError):
        bind_args({"a": "$n9.x"}, output_lookup(outputs))


def test_expand_for_each() -> None:
    node = PlanNode.model_validate(
        {
            "id": "n2",
            "tool": "prepare_transfer",
            "args": {"payee_id": "$p.id", "amount": "$p.share"},
            "for_each": "$n1.participants",
            "as": "p",
        }
    )
    outputs = {
        "n1": {
            "participants": [
                {"id": "pye_001", "share": "100.00"},
                {"id": "pye_002", "share": "99.99"},
            ]
        }
    }
    out = expand(node, outputs)
    assert [e.key for e in out] == ["n2#0", "n2#1"]
    assert out[1].args == {"payee_id": "pye_002", "amount": "99.99"}

    too_many = {"n1": {"participants": [{"id": "x", "share": "1"}] * 11}}
    with pytest.raises(RefError):
        expand(node, too_many)
    with pytest.raises(RefError):
        expand(node, {"n1": {"participants": "not a list"}})


def test_expand_plain_node() -> None:
    node = PlanNode.model_validate(
        {"id": "n1", "tool": "get_balance", "args": {"account_id": "acc_001"}}
    )
    (only,) = expand(node, {})
    assert only.key == "n1" and only.index is None


# ---- 表达式解释器 ----


@pytest.mark.parametrize(
    ("expr", "env", "result"),
    [
        ("$n1.available >= 500", {"n1": {"available": "800.00"}}, True),
        ("$n1.available >= 500", {"n1": {"available": "499.99"}}, False),
        (
            "$n1.available - 200 > 100 and not $n1.frozen",
            {"n1": {"available": "301", "frozen": False}},
            True,
        ),
        (
            "$n1.status == 'EXECUTED' or $n2.ok",
            {"n1": {"status": "BLOCKED"}, "n2": {"ok": True}},
            True,
        ),
        ('$n1.status != "EXECUTED"', {"n1": {"status": "EXECUTED"}}, False),
        ("($n1.a + $n1.b) * 2 == 10", {"n1": {"a": 2, "b": "3"}}, True),
        ("-$n1.a < 0", {"n1": {"a": "1.5"}}, True),
        ("$n1.x == null", {"n1": {"x": None}}, True),
        ("$n1.a / 4 == 0.25", {"n1": {"a": 1}}, True),
    ],
)
def test_expr_evaluates(expr: str, env: dict[str, Any], result: bool) -> None:
    e = compile_expr(expr)
    assert e.evaluate(output_lookup(env)) is result


def test_expr_uses_decimal() -> None:
    e = compile_expr("$n1.a + $n1.b == 0.3")
    assert e.evaluate(output_lookup({"n1": {"a": "0.1", "b": "0.2"}})) is True
    assert {r.root for r in compile_expr("$n1.a > $n2.b").refs} == {"n1", "n2"}
    assert isinstance(compile_expr("1").tree[1], Decimal)


@pytest.mark.parametrize(
    "expr",
    [
        # 访问属性 / 调用函数 / 导入
        "__import__('os').system('dir')",
        "$n1.__class__",
        "$n1.available.__class__ == 1",
        "$n1.items()",
        "len($n1.items) > 0",
        "eval('1')",
        "open('x')",
        "$n1.available.real > 0",  # 字段名合法，但下面的 .real 不是字典键：执行时也不会 getattr
        "x > 1",
        "lambda: 1",
        "[1, 2]",
        "1 if 1 else 2",
        "2 ** 10",
        "$n1.a[0:2]",
        "1 < 2 < 3",
        "{}",
        "",
        "   ",
        "1 +",
        "(1 + 2",
        "1 2",
        "1;2",
        "`1`",
        "'" + "a" * 60 + "'",
        "1 + " * 60 + "1",  # 记号过多
        "(" * 25 + "1" + ")" * 25,  # 嵌套过深
        "x" * 201,  # 超长
        "not " * 30 + "true",
    ],
)
def test_expr_rejects_malicious(expr: str) -> None:
    if expr == "$n1.available.real > 0":
        e = compile_expr(expr)  # 语法合法
        with pytest.raises(RefError):
            e.evaluate(output_lookup({"n1": {"available": 1}}))
        return
    with pytest.raises(ExprError):
        compile_expr(expr)


@pytest.mark.parametrize(
    ("expr", "env"),
    [
        ("$n1.a", {"n1": {"a": "1"}}),  # 结果不是布尔
        ("$n1.a > 'x'", {"n1": {"a": 1}}),
        ("$n1.a + 1 > 0", {"n1": {"a": "abc"}}),
        ("$n1.a / 0 > 1", {"n1": {"a": 1}}),
        ("$n1.a > 0", {"n1": {"a": {"nested": 1}}}),
        ("$n1.a and true", {"n1": {"a": 1}}),
        ("'a' * 3 == 'aaa'", {}),  # 字符串不能做算术
        ("$n1.a * $n1.a > 0", {"n1": {"a": "1e14"}}),  # 数值超限
    ],
)
def test_expr_runtime_errors(expr: str, env: dict[str, Any]) -> None:
    with pytest.raises(ExprError):
        compile_expr(expr).evaluate(output_lookup(env))
