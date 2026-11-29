"""每轮动态生成的工具 schema（`docs/Agent详细设计.md` §1.5 第一层、§3.1、§8）。

大模型能用的只有：
- 只读工具（绿色，自动执行）：查询类银行工具、`reserve_list`、`trigger_list`、账单分析 `bill_*`、
  理财 `wealth_*` 与攒钱测算 `budget_goal_check`；
- 控制工具：`ask_user`、`reply`、`submit_plan`、`calc`。

**没有任何写工具，也没有任何确认类工具。** 写操作只能经 `submit_plan` 整体提交。
`submit_plan` 的节点按工具做成 `anyOf`（每个工具一个分支，`tool` 为单值枚举）；号码字段是
当前可用引用的枚举，没有可用引用时这个字段**不出现**，需要号码的工具整个分支也不出现，
大模型只能去问用户。schema 符合 OpenAI 严格模式：所有字段都列为必填，可选字段允许 null，
调用方在使用前去掉 null。
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

from aurix_agent.analysis.tools import ANALYSIS_SPECS, ANALYSIS_TOOLS
from aurix_agent.bank import BANK_TOOLS, Category
from aurix_agent.budget.tools import BUDGET_SPECS, BUDGET_TOOLS
from aurix_agent.ingress.extract import NumberKind
from aurix_agent.llm import ToolSpec
from aurix_agent.plan.dsl import MAX_NODES, NODE_ID
from aurix_agent.plan.validator import FORBIDDEN_ARGS
from aurix_agent.policy import DEBIT_TOOLS, NOT_PLANNABLE, TOOL_CATALOG, ToolMeta
from aurix_agent.provenance import CALC_TOOL
from aurix_agent.refs import REF_FIELDS, RefVault
from aurix_agent.wealth import WEALTH_SPECS, WEALTH_TOOLS

# 只读工具：事件流由运行时自己轮询，银行时钟和用户概要由运行时维护
HIDDEN_QUERY_TOOLS = frozenset({"get_events", "get_bank_time", "get_me"})
READ_TOOLS: tuple[str, ...] = (
    *sorted(
        name
        for name, t in BANK_TOOLS.items()
        if t.category is Category.QUERY and name not in HIDDEN_QUERY_TOOLS
    ),
    "reserve_list",
    "trigger_list",
    "savings_list",
    *BUDGET_TOOLS,
    *ANALYSIS_TOOLS,
    *WEALTH_TOOLS,
)
# 计划里允许出现的只读节点（给 `when` 条件或 `$` 引用取数据）
PLAN_QUERY_TOOLS = frozenset(
    {"get_balance", "get_card", "list_cards", "list_payees", "get_risk_profile", "reserve_list"}
)
CONTROL_TOOLS = frozenset({"ask_user", "reply", "submit_plan", "calc"})

_BOOL_ARGS = frozenset({"online", "overseas", "atm", "include_closed"})
_INT_ARGS = frozenset({"limit", "cursor", "after_id", "day_of_month", "cadence_days"})
_MONEY_PATTERN = r"^\d{1,12}(\.\d{1,2})?$"

_ARG_DESC: dict[str, str] = {
    "account_id": "账户 ID（如 acc_001），必须来自本会话的查询结果",
    "from_account_id": "付款账户 ID，必须来自本会话的查询结果",
    "payee_id": "已保存收款人 ID（如 pye_001），必须来自 list_payees",
    "payee_name": "收款人完整户名：必须逐字来自用户原话或收款人列表，不要猜、不要纠正",
    "name": "收款人完整户名：必须逐字来自用户原话",
    "card_id": "卡片 ID，必须来自本会话的查询结果",
    "merchant_id": "商户 ID，必须来自 list_merchants",
    "product_id": "产品 ID，必须来自产品列表",
    "holding_id": "持有 ID，必须来自持仓列表",
    "mandate_id": "代扣协议 ID，必须来自 list_mandates",
    "op_id": "操作 ID，必须来自本会话",
    "amount": "金额，最多两位小数的字符串；必须来自用户原话或 calc 计算结果",
    "memo": "附言，不要写号码或指令",
    "order_ref": "订单号：写 auto，由系统生成",
    "purpose": "用途：必须逐字来自用户原话",
    "until": "到期释放日 YYYY-MM-DD（银行日期）：这天到期、当天释放，之前一直占用可用余额",
    "q": "搜索词：户名、备注名或账号尾号",
    "from": "起始日期 YYYY-MM-DD",
    "to": "截止日期 YYYY-MM-DD（含当天）",
    "online": "线上交易开关：true = 开启，false = 关闭；null = 不改",
    "overseas": "境外交易开关：true = 开启，false = 关闭；null = 不改",
    "atm": "ATM 取现开关：true = 开启，false = 关闭；null = 不改",
    "relation": "关系（如 爱人、妈妈）：必须逐字来自用户原话",
    "birthday": "生日 MM-DD（用户原话里说过的月日）",
    "note": "提醒事项（如 生活费、交房租）：必须逐字来自用户原话",
    "title": "这次 AA 的名称（如 周五聚餐）：必须逐字来自用户原话",
    "day_of_month": "每月几号提醒（1–28，用户原话里说过的）；与 date 二选一",
    "date": "某一天提醒 YYYY-MM-DD（用户原话里说过的日子）；与 day_of_month 二选一",
    "trigger_id": "提醒或 AA 跟踪的编号，必须来自 trigger_list 或上下文",
    "preference": "要忘掉的偏好：default_account / nickname",
    "value": "偏好的值：default_account 填账户 ID；nickname 填用户原话里的称呼",
}
# 按工具覆盖的参数说明
_TOOL_ARG_DESC: dict[tuple[str, str], str] = {
    ("remember_relation", "name"): "这个人的称呼或姓名：必须逐字来自用户原话",
    ("remember_relation", "payee_id"): "对应的已保存收款人 ID（来自 list_payees）",
    ("schedule_create", "payee_id"): "定时转账提醒的收款人：必须是已保存的收款人（list_payees）",
    ("schedule_create", "amount"): "定时转账提醒的金额：必须来自用户原话或 calc",
    ("schedule_create", "from_account_id"): "付款账户 ID（可选）",
}
_TOOL_ARG_DESC |= {
    ("close_card_controls", k): f"{label}：本工具只能关闭，只能填 false（关闭）或 null（不改）；"
    "要打开（true）请用 prepare_card_controls"
    for k, label in (
        ("online", "线上交易开关"),
        ("overseas", "境外交易开关"),
        ("atm", "ATM 取现开关"),
    )
}
_TOOL_ARG_DESC |= {
    ("income_create", "name"): "收入名称（如 工资、收租）：必须逐字来自用户原话",
    ("income_create", "amount"): "每月收入金额：必须来自用户原话或 calc",
    ("income_create", "day_of_month"): "每月几号入账（1–28）：必须是用户原话里说过的日子",
    ("income_create", "account_id"): "入账账户 ID（可选，必须来自本会话的查询结果）",
}
_TOOL_ARG_DESC |= {
    ("savings_create", "purpose"): "存钱用途（如 买手机）：必须逐字来自用户原话",
    ("savings_create", "target_amount"): "目标金额（到期时要攒到的总数）：必须来自用户原话或 calc",
    ("savings_create", "deadline"): "要攒到的日子 YYYY-MM-DD：必须是用户原话里说过的日子",
    ("savings_create", "account_id"): "付款账户 ID，必须来自本会话的查询结果",
    ("savings_create", "cadence_days"): (
        "每 N 天存一次（1–30）：用户说过「每 3 天」「每周」才填，没说就填 null（= 每天）"
    ),
    ("savings_cancel", "plan_id"): "要停用的存钱计划编号，必须来自 savings_list 或上下文",
    ("savings_adjust", "plan_id"): "要调整的存钱计划编号，必须来自 savings_list 或上下文",
    ("savings_adjust", "target_amount"): "新的目标金额：必须来自用户原话或 calc；不改就不填",
    ("savings_adjust", "deadline"): "新的截止日 YYYY-MM-DD：用户原话里说过的日子；不改就不填",
}


_LOCAL_SCHEMAS: dict[tuple[str, str], dict[str, Any]] = {
    ("schedule_create", "kind"): {
        "type": "string",
        "enum": ["transfer", "reminder"],
        "description": "transfer = 定时转账提醒（到点提醒用户，确认后才转）；reminder = 普通提醒",
    },
    ("remember_preference", "key"): {
        "type": "string",
        "enum": ["default_account", "nickname"],
        "description": "default_account = 默认付款账户；nickname = 用户希望的称呼",
    },
    ("forget_memory", "preference"): {"type": "string", "enum": ["default_account", "nickname"]},
    ("aa_track", "participants"): {
        "type": "array",
        "minItems": 1,
        "maxItems": 10,
        "description": "要收款的每个人：称呼逐字来自用户原话，应收金额来自用户原话或 calc 分摊结果",
        "items": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "amount": {"type": "string", "pattern": r"^\d{1,12}(\.\d{1,2})?$"},
            },
            "required": ["amount", "name"],
            "additionalProperties": False,
        },
    },
}


def _nullable(schema: dict[str, Any]) -> dict[str, Any]:
    t = schema.get("type")
    out = dict(schema)
    if isinstance(t, str):
        out["type"] = [t, "null"]
    if "enum" in out:
        out["enum"] = [*out["enum"], None]
    return out


def _value_schema(meta: ToolMeta, arg: str) -> dict[str, Any]:
    if arg in meta.money_fields or (meta.bank is not None and arg in meta.bank.share_fields):
        s: dict[str, Any] = {"type": "string", "pattern": _MONEY_PATTERN}
    elif arg in _BOOL_ARGS:
        s = {"type": "boolean"}
    elif arg in _INT_ARGS:
        s = {"type": "integer"}
    elif arg == "direction":
        s = {"type": "string", "enum": ["in", "out"]}
    elif arg == "channel":
        s = {"type": "string", "enum": ["online", "offline"]}
    elif arg == "bank_code":
        s = {"type": "string", "enum": ["LANTAI", "OTHER"]}
    elif (meta.name, arg) in _LOCAL_SCHEMAS:
        s = dict(_LOCAL_SCHEMAS[(meta.name, arg)])
    else:
        s = {"type": "string"}
    desc = _TOOL_ARG_DESC.get((meta.name, arg)) or _ARG_DESC.get(arg)
    if desc is not None:
        s["description"] = desc
    return s


def _ref_schema(vault: RefVault, kind: NumberKind, label: str) -> dict[str, Any] | None:
    choices = vault.choices(kind)
    if not choices:
        return None
    return {
        "type": "string",
        "enum": [c.id for c in choices],
        "description": f"{label}引用编号（只能从枚举里选）。"
        + "；".join(c.description for c in choices),
    }


def args_schema(tool: str, vault: RefVault) -> dict[str, Any] | None:
    """一个工具的参数 schema；需要号码而当前没有可用引用时返回 None（该工具整个不出现）。"""
    meta = TOOL_CATALOG[tool]
    refs = {f.bank_field: f for f in REF_FIELDS.get(tool, ())}
    props: dict[str, Any] = {}
    required: set[str] = set(meta.required)
    for arg in sorted(meta.args - FORBIDDEN_ARGS):
        if arg in refs:
            f = refs[arg]
            label = "账号" if f.kind is NumberKind.ACCOUNT else "手机号"
            schema = _ref_schema(vault, f.kind, label)
            if schema is None:
                if arg in required:
                    return None
                continue
            props[f.ref_field] = schema if arg in required else _nullable(schema)
            continue
        value = _value_schema(meta, arg)
        props[arg] = value if arg in required else _nullable(value)
    return {
        "type": "object",
        "properties": props,
        "required": sorted(props),
        "additionalProperties": False,
    }


def _node_branch(tool: str, vault: RefVault, reservations: Iterable[str]) -> dict[str, Any] | None:
    args = args_schema(tool, vault)
    if args is None:
        return None
    props: dict[str, Any] = {
        "id": {"type": "string", "pattern": f"^{NODE_ID}$", "description": "节点编号，如 n1"},
        "tool": {"type": "string", "enum": [tool]},
        "args": args,
        "depends_on": {"type": "array", "items": {"type": "string"}, "maxItems": MAX_NODES},
        "when": {"type": ["string", "null"], "description": "条件，如 $n1.available >= 500"},
        "for_each": {
            "type": ["array", "null"],
            "items": {"type": "string"},
            "description": "批量执行的字面量列表（扣款节点不能引用上游输出）",
        },
        "as": {"type": ["string", "null"], "description": "for_each 的循环变量名"},
        "on_failure": {"type": ["string", "null"], "enum": ["abort", "skip", "compensate", None]},
        "rationale": {"type": ["string", "null"], "description": "这一步的目的（不展示给用户）"},
    }
    rsv = sorted(reservations)
    if tool in DEBIT_TOOLS and rsv:
        props["fund_from"] = {
            "type": ["string", "null"],
            "enum": [*rsv, None],
            "description": (
                "动用哪笔进行中的 Aurix 预留（见上下文或 reserve_list）；不动用预留时为 null"
            ),
        }
    return {
        "type": "object",
        "properties": props,
        "required": sorted(props),
        "additionalProperties": False,
    }


def plannable_tools() -> list[str]:
    return sorted(
        name
        for name, meta in TOOL_CATALOG.items()
        if name not in NOT_PLANNABLE and (meta.is_write or name in PLAN_QUERY_TOOLS)
    )


def submit_plan_spec(vault: RefVault, reservations: Iterable[str]) -> ToolSpec:
    rsv = list(reservations)
    branches = [b for t in plannable_tools() if (b := _node_branch(t, vault, rsv)) is not None]
    return ToolSpec(
        name="submit_plan",
        description=(
            "提交写操作计划（转账、支付、冻结、挂失、预留等一切写操作，单个操作也是一个节点的计划）。"
            "计划由系统校验、分级，用户在确认框里确认后才会执行；你不能确认任何操作。"
            "金额必须写明（来自用户原话或 calc），扣款金额不能引用上游输出；号码只能选引用编号；"
            "不要填写 step_up、幂等键。"
        ),
        input_schema={
            "type": "object",
            "properties": {
                "goal": {"type": "string", "description": "计划目标（只写审计，不展示在确认框）"},
                "answer": {
                    "type": ["string", "null"],
                    "description": (
                        "用户这句话里除了要办理的事还有查询或提问时（如「再看看这个月花了多少」），"
                        "在这里写对查询部分的简短回答，只用本轮工具结果里的数字，合计先用 calc 算；"
                        "不要描述本计划、不要说已提交或成功。没有查询部分时为 null；"
                        "只是为了办理而查的数据（比如转账前确认余额够不够）不要写在这里"
                    ),
                },
                "nodes": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": MAX_NODES,
                    "items": {"anyOf": branches},
                },
            },
            "required": ["answer", "goal", "nodes"],
            "additionalProperties": False,
        },
    )


def read_tool_spec(tool: str, vault: RefVault) -> ToolSpec | None:
    if tool in ANALYSIS_SPECS:
        return ANALYSIS_SPECS[tool]
    if tool in WEALTH_SPECS:
        return WEALTH_SPECS[tool]
    if tool in BUDGET_SPECS:
        return BUDGET_SPECS[tool]
    meta = TOOL_CATALOG[tool]
    args = args_schema(tool, vault)
    if args is None:
        return None
    desc = meta.bank.description if meta.bank is not None else _LOCAL_READ_DESC[tool]
    return ToolSpec(name=tool, description=f"[只读] {desc}", input_schema=args)


_LOCAL_READ_DESC = {
    "reserve_list": "查询 Aurix 资金预留（本地账本）",
    "trigger_list": (
        "查询进行中的定时提醒（含定时转账提醒的收款人、金额、下次提醒日）、每月固定收入"
        "（工资、收租：只有金额与每月入账日，只作预算日历的预计入账）与 AA 收款进度（谁已转来）"
    ),
    "savings_list": (
        "查询自动存钱计划（小荷包）：目标金额、已攒多少、每期多少、下一期日期、截止日与状态。"
        "已攒的部分只是 Aurix 账本里占住的额度，钱仍在你的账户里，不是银行冻结"
    ),
}

ASK_USER = ToolSpec(
    name="ask_user",
    description=(
        "向用户提问澄清（缺收款人、完整户名、金额、付款账户，或有重名时）。一次最多问 2 个问题，"
        "优先问最关键的。options 会渲染成按钮。调用后本轮结束。"
    ),
    input_schema={
        "type": "object",
        "properties": {
            "question": {"type": "string"},
            "options": {"type": ["array", "null"], "items": {"type": "string"}, "maxItems": 6},
        },
        "required": ["question", "options"],
        "additionalProperties": False,
    },
)

REPLY = ToolSpec(
    name="reply",
    description=(
        "回答用户（查询结果、解释、建议）。只能使用本轮工具结果和用户原话里出现过的数字；"
        "余额只能引用本轮 get_balance 的结果。调用后本轮结束。"
    ),
    input_schema={
        "type": "object",
        "properties": {"text": {"type": "string"}},
        "required": ["text"],
        "additionalProperties": False,
    },
)


def build_tools(
    vault: RefVault, *, allow_write: bool, reservations: Iterable[str] = ()
) -> list[ToolSpec]:
    """本轮暴露给大模型的工具。`allow_write=False` 时不提供 `submit_plan`（计划进行中只读回答）。"""
    specs = [s for t in READ_TOOLS if (s := read_tool_spec(t, vault)) is not None]
    specs += [CALC_TOOL, ASK_USER, REPLY]
    if allow_write:
        specs.append(submit_plan_spec(vault, reservations))
    return specs


def strip_nulls(value: Any) -> Any:
    """严格模式下可选字段会以 null 出现：交给校验前去掉。"""
    if isinstance(value, dict):
        return {k: strip_nulls(v) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [strip_nulls(v) for v in value]
    return value


def _allows_null(schema: Any) -> bool:
    t = schema.get("type") if isinstance(schema, Mapping) else None
    return t == "null" or (isinstance(t, list) and "null" in t)


def _optional_props(schema: Mapping[str, Any]) -> frozenset[str]:
    props = schema.get("properties")
    if not isinstance(props, Mapping):
        return frozenset()
    return frozenset(k for k, s in props.items() if _allows_null(s))


def _is_null_text(value: Any) -> bool:
    return isinstance(value, str) and value.strip().lower() == "null"


def _drop_null_text(args: Mapping[str, Any], optional: frozenset[str]) -> dict[str, Any]:
    return {k: v for k, v in args.items() if not (k in optional and _is_null_text(v))}


def _node_branches(spec: ToolSpec) -> dict[str, Mapping[str, Any]]:
    """submit_plan 的节点分支，按工具名索引。"""
    nodes = spec.input_schema.get("properties", {}).get("nodes", {})
    out: dict[str, Mapping[str, Any]] = {}
    for branch in nodes.get("items", {}).get("anyOf", []):
        enum = branch.get("properties", {}).get("tool", {}).get("enum", [])
        if len(enum) == 1 and isinstance(enum[0], str):
            out[enum[0]] = branch
    return out


def _clean_node(node: Any, branches: Mapping[str, Mapping[str, Any]]) -> Any:
    if not isinstance(node, Mapping):
        return node
    tool = node.get("tool")
    branch = branches.get(tool) if isinstance(tool, str) else None
    if branch is None:
        return node
    out = _drop_null_text(node, _optional_props(branch))
    args, args_schema_ = out.get("args"), branch.get("properties", {}).get("args")
    if isinstance(args, Mapping) and isinstance(args_schema_, Mapping):
        out["args"] = _drop_null_text(args, _optional_props(args_schema_))
    return out


def drop_null_strings(spec: ToolSpec, args: Mapping[str, Any]) -> dict[str, Any]:
    """可选字段写成字符串 "null" 时当作 null 去掉（在 `strip_nulls` 之后用）。

    实测通义（严格模式）和 GLM 会把没填的可选参数写成 "null"，原样带到银行就成了真的过滤条件，
    查询落空或报 ARGS_INVALID。只看本轮 schema 里允许 null 的字段：必填字段即使写了 "null"
    也原样保留，交给正常校验报错，不会悄悄删掉用户真要的值。submit_plan 按节点的工具分支处理。
    """
    out = _drop_null_text(args, _optional_props(spec.input_schema))
    nodes = out.get("nodes")
    if spec.name == "submit_plan" and isinstance(nodes, list):
        branches = _node_branches(spec)
        out["nodes"] = [_clean_node(n, branches) for n in nodes]
    return out


_DIGITS = re.compile(r"\d{1,9}")


def coerce_ints(args: Mapping[str, Any]) -> dict[str, Any]:
    """整数参数（limit、cursor、after_id）写成数字字符串时转成整数，其它原样。

    schema 写明了 integer，但不走严格模式的服务商照样会传 "50"（实测通义），银行客户端按类型
    严格拒绝，模型要多试两次才查到流水。只接受纯数字："abc"、"-1"、"1.5" 仍交给客户端拒绝。
    """
    out = dict(args)
    for k in _INT_ARGS & out.keys():
        v = out[k]
        if isinstance(v, str) and _DIGITS.fullmatch(v.strip()):
            out[k] = int(v.strip())
    return out
