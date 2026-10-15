"""工具元数据与接口文档一致性：名称、方法、路径、类别、scope、参数，以及赛题分级。"""

import pathlib
import re

import pytest

from aurix_agent.bank.errors import HTTP_STATUS, ErrorCode
from aurix_agent.bank.tools import (
    API_PREFIX,
    BANK_TOOLS,
    EVENT_TYPES,
    TOOL_BY_OP_TYPE,
    AgentTier,
    Category,
    Scope,
)

DOC = pathlib.Path(__file__).resolve().parents[1] / "docs" / "澜台Agent接口文档.md"
_CATEGORY = {"查询": Category.QUERY, "直接生效": Category.DIRECT, "预处理": Category.PREPARE}


def _doc_tool_table() -> dict[str, tuple[str, str, Category, Scope]]:
    """§8.1 工具清单表。"""
    text = DOC.read_text(encoding="utf-8")
    section = text.split("### 8.1 工具清单", 1)[1].split("### 8.2", 1)[0]
    row = re.compile(r"^\| `(\w+)` \| `(GET|POST|PUT|PATCH|DELETE) (\S+)` \| (\S+) \| `(\w+)` \|$")
    out = {}
    for line in section.splitlines():
        m = row.match(line.strip())
        if m:
            name, method, path, cat, scope = m.groups()
            out[name] = (method, path, _CATEGORY[cat], Scope(scope))
    return out


def _doc_params() -> dict[tuple[str, str], set[str]]:
    """§7 每个接口的查询参数 / 请求体字段（不含路径参数）。"""
    text = DOC.read_text(encoding="utf-8")
    section = text.split("## 7. 接口参考", 1)[1].split("## 8.", 1)[0]
    heading = re.compile(r"^#### `(GET|POST|PUT|PATCH|DELETE) (\S+)`")
    field = re.compile(r"^\| `(\w+)` \|")
    out: dict[tuple[str, str], set[str]] = {}
    current: tuple[str, str] | None = None
    for line in section.splitlines():
        if m := heading.match(line):
            current = (m.group(1), m.group(2))
            out[current] = set()
        elif current and (m := field.match(line)):
            out[current].add(m.group(1))
    return out


def test_exactly_42_tools_all_under_api_v1() -> None:
    assert len(BANK_TOOLS) == 42
    for t in BANK_TOOLS.values():
        assert t.path.startswith(API_PREFIX)
        assert "/ui/" not in t.path and "/admin/" not in t.path and "/api/exec" not in t.path


def test_deprecated_direct_report_loss_not_exposed() -> None:
    assert all(not t.path.endswith("/report-loss") for t in BANK_TOOLS.values())


def test_hold_tools_not_exposed() -> None:
    """澜台已移除资金预留接口，预留由 Aurix 本地账本实现。"""
    assert not {"create_hold", "list_holds", "prepare_hold_release"} & set(BANK_TOOLS)
    assert all("/holds" not in t.path for t in BANK_TOOLS.values())  # holdings 是定期/理财持仓
    assert "hold_release" not in TOOL_BY_OP_TYPE


def test_matches_doc_tool_table() -> None:
    doc = _doc_tool_table()
    assert set(doc) == set(BANK_TOOLS)
    for name, (method, path, cat, scope) in doc.items():
        t = BANK_TOOLS[name]
        assert (t.method, t.path, t.category, t.scope) == (method, path, cat, scope), name


def test_params_match_doc() -> None:
    doc = _doc_params()
    for t in BANK_TOOLS.values():
        documented = doc.get((t.method, t.path))
        assert documented is not None, f"文档缺少 {t.method} {t.path}"
        assert documented - set(t.path_params) == set(t.query) | set(t.body), t.name


def test_required_args_are_known() -> None:
    for t in BANK_TOOLS.values():
        assert set(t.required) <= set(t.query) | set(t.body), t.name
        assert set(t.money_fields) | set(t.share_fields) <= t.all_args, t.name
        assert set(t.nullable) <= set(t.body), t.name


def test_every_prepare_has_op_type_and_14_types() -> None:
    prepares = [t for t in BANK_TOOLS.values() if t.category is Category.PREPARE]
    assert len(prepares) == 14
    assert all(t.op_type for t in prepares)
    assert len(TOOL_BY_OP_TYPE) == 14
    assert all(t.op_type is None for t in BANK_TOOLS.values() if t.category is not Category.PREPARE)


def test_compensators_are_tools() -> None:
    for t in BANK_TOOLS.values():
        if t.compensator:
            assert t.compensator in BANK_TOOLS, t.name
            assert t.reversible, t.name


def test_step_up_accepted_by_prepare_and_precheck_only() -> None:
    accepting = {t.name for t in BANK_TOOLS.values() if t.accepts_step_up}
    prepares = {t.name for t in BANK_TOOLS.values() if t.category is Category.PREPARE}
    assert accepting == prepares | {"precheck_transfer_risk"}


# ---- 赛题分级（Agent架构设计.md §4.1） ----

YELLOW = {
    "freeze_card",
    "close_card_controls",
    "lower_card_limits",
    "lower_account_limits",
    "add_payee",
    "update_payee_alias",
    "remove_payee",
    "prepare_mandate_cancel",
    "prepare_card_apply",
}
RED = {
    "prepare_card_report_loss",
    "prepare_card_unfreeze",
    "prepare_card_reissue",
    "prepare_card_limits",
    "prepare_account_limits",
    "prepare_card_controls",
    "prepare_wealth_subscribe",
    "prepare_wealth_redeem",
    "prepare_deposit",
    "prepare_early_withdraw",
}
DYNAMIC = {"prepare_transfer", "prepare_merchant_payment"}


def test_tiers() -> None:
    by_tier: dict[AgentTier, set[str]] = {tier: set() for tier in AgentTier}
    for t in BANK_TOOLS.values():
        by_tier[t.agent_tier].add(t.name)
    assert by_tier[AgentTier.YELLOW] == YELLOW
    assert by_tier[AgentTier.RED] == RED
    assert by_tier[AgentTier.DYNAMIC] == DYNAMIC


def test_all_queries_green() -> None:
    for t in BANK_TOOLS.values():
        if t.category is Category.QUERY:
            assert t.agent_tier is AgentTier.GREEN, t.name


@pytest.mark.parametrize("name", sorted(DYNAMIC))
def test_dynamic_tier_counts_toward_daily_cumulative(name: str) -> None:
    assert BANK_TOOLS[name].counts_daily_cumulative
    assert BANK_TOOLS[name].money_fields == ("amount",)


def test_only_transfer_and_merchant_payment_count_daily_cumulative() -> None:
    assert {t.name for t in BANK_TOOLS.values() if t.counts_daily_cumulative} == DYNAMIC


def test_irreversible_actions() -> None:
    for name in ("prepare_transfer", "prepare_merchant_payment", "prepare_card_report_loss"):
        assert not BANK_TOOLS[name].reversible
    assert BANK_TOOLS["prepare_card_unfreeze"].compensator == "freeze_card"


def test_event_types_exclude_hold() -> None:
    assert "hold" not in EVENT_TYPES
    assert {"txn_in", "txn_out", "operation", "card", "account", "mandate"} <= EVENT_TYPES


def test_error_codes_match_doc() -> None:
    """接口文档 §3 错误码表：码与 HTTP 状态码一一对应（不含 Aurix 本地码）。"""
    text = DOC.read_text(encoding="utf-8")
    section = text.split("## 3. 统一响应与错误码", 1)[1].split("## 4.", 1)[0]
    row = re.compile(r"^\| `([A-Z_]+)` \| (\d{3}) \|")
    doc = {m.group(1): int(m.group(2)) for line in section.splitlines() if (m := row.match(line))}
    assert doc == {code.value: status for code, status in HTTP_STATUS.items()}
    assert "HOLD_LIMIT_REACHED" not in ErrorCode.__members__


def test_event_types_match_doc() -> None:
    """接口文档 §6 事件类型表。"""
    text = DOC.read_text(encoding="utf-8")
    section = text.split("## 6. 事件流", 1)[1].split("## 7.", 1)[0]
    row = re.compile(r"^\| `([a-z_ /]+)` \|")
    doc: set[str] = set()
    for line in section.splitlines():
        if m := row.match(line):
            doc.update(t.strip() for t in m.group(1).split("/"))
    assert doc == EVENT_TYPES
