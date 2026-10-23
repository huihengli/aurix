"""计划 DSL（`docs/Agent详细设计.md` §4）：数据结构、`$` 引用、`for_each` 展开。

表达能力刻意很小：
- 引用上游输出：参数值整串写成 `$n1.items[0].id`，按 JSONPath 子集（字典键、列表下标）取值；
  不做字符串拼接，不能访问属性或调用任何东西。`for_each` 节点里还可以用循环变量 `$p.name`。
- 条件 `when`：见 `plan.expr`。
- 循环 `for_each`：字面量列表或指向上游输出列表的 `$` 引用，配合 `as` 给出循环变量名。
- 失败策略 `on_failure`：abort（默认）/ skip / compensate。
- 自动值：`order_ref: "auto"` 由计划执行器生成；幂等键、`step_up` 不由大模型填写。
- 动用预留：扣款节点上的 `fund_from: "rsv_…"`。

上限：节点 ≤ 12，写节点 ≤ 5，`for_each` 展开后写节点 ≤ 10。
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

MAX_NODES = 12
MAX_WRITE_NODES = 5
MAX_EXPANDED_WRITES = 10
MAX_FOR_EACH = 10
AUTO = "auto"

NODE_ID = r"[a-z][a-z0-9_]{0,15}"
_NODE_ID_RE = re.compile(rf"^{NODE_ID}$")
_SEG = r"(?:\.[A-Za-z_][A-Za-z0-9_]{0,40}|\[\d{1,3}\])"
REF_PATTERN = rf"\$({NODE_ID})({_SEG}{{0,8}})"
_REF_RE = re.compile(rf"^{REF_PATTERN}$")
_SEG_RE = re.compile(r"\.([A-Za-z_][A-Za-z0-9_]*)|\[(\d+)\]")


class OnFailure(StrEnum):
    ABORT = "abort"
    SKIP = "skip"
    COMPENSATE = "compensate"


class PlanNode(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True, frozen=True)

    id: str = Field(pattern=rf"^{NODE_ID}$")
    tool: str = Field(min_length=1, max_length=64)
    args: dict[str, Any] = Field(default_factory=dict)
    depends_on: list[str] = Field(default_factory=list, max_length=MAX_NODES)
    when: str | None = Field(None, max_length=200)
    for_each: str | list[Any] | None = None
    as_: str | None = Field(None, alias="as", pattern=rf"^{NODE_ID}$")
    on_failure: OnFailure = OnFailure.ABORT
    fund_from: str | None = Field(None, max_length=48)
    rationale: str | None = Field(None, max_length=200)

    @model_validator(mode="before")
    @classmethod
    def _empty_for_each_means_no_loop(cls, raw: Any) -> Any:
        """严格模式下模型常把不用的 for_each 填成 []：没写循环变量的空列表就是不批量执行
        （实测 KIMI 在 S7 评测里因此被退回重写 10 次）。写了 as 的空列表仍交给校验器判断。"""
        if isinstance(raw, Mapping) and raw.get("for_each") == [] and raw.get("as") is None:
            return {**raw, "for_each": None}
        return raw


class Plan(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    plan_id: str = Field(min_length=1, max_length=64)
    goal: str = Field("", max_length=200)
    nodes: list[PlanNode] = Field(min_length=1)
    created_from_turn: int | None = None

    def node(self, node_id: str) -> PlanNode | None:
        return next((n for n in self.nodes if n.id == node_id), None)


class PlanSchemaError(Exception):
    code = "PLAN_SCHEMA"

    def __init__(self, errors: list[str]) -> None:
        self.errors = errors
        super().__init__("; ".join(errors))


def parse_plan(raw: Mapping[str, Any], *, plan_id: str, turn: int | None = None) -> Plan:
    """`submit_plan` 的参数 → Plan。plan_id 由运行时分配，大模型不能指定。"""
    data = {k: v for k, v in raw.items() if k not in ("plan_id", "created_from_turn")}
    try:
        return Plan.model_validate({**data, "plan_id": plan_id, "created_from_turn": turn})
    except ValidationError as e:
        raise PlanSchemaError(
            [f"{'.'.join(str(p) for p in err['loc'])}: {err['msg']}" for err in e.errors()]
        ) from e


# ---- `$` 引用 ----


@dataclass(frozen=True)
class RefPath:
    root: str  # 上游节点 id 或循环变量名
    path: tuple[str | int, ...]

    def __str__(self) -> str:
        out = "$" + self.root
        for seg in self.path:
            out += f"[{seg}]" if isinstance(seg, int) else f".{seg}"
        return out


class RefError(Exception):
    code = "REF_INVALID"


def parse_ref(text: str) -> RefPath | None:
    """整串是 `$` 引用时返回 RefPath；不是引用返回 None；像引用但不合法时报错。"""
    if not isinstance(text, str) or not text.startswith("$"):
        return None
    m = _REF_RE.match(text)
    if m is None:
        raise RefError(f"引用写法不合法：{text[:40]}")
    path: list[str | int] = []
    for key, idx in _SEG_RE.findall(m.group(2)):
        if key:
            if key.startswith("__"):
                raise RefError("引用不能访问内部属性")
            path.append(key)
        else:
            path.append(int(idx))
    return RefPath(m.group(1), tuple(path))


def resolve_path(data: Any, path: Sequence[str | int]) -> Any:
    """只做字典取键、列表取下标，绝不 getattr。"""
    cur = data
    for seg in path:
        if isinstance(seg, int):
            if not isinstance(cur, list) or not -len(cur) <= seg < len(cur):
                raise RefError("引用的下标不存在")
            cur = cur[seg]
        else:
            if not isinstance(cur, Mapping) or seg not in cur:
                raise RefError(f"引用的字段 {seg} 不存在")
            cur = cur[seg]
    return cur


def iter_refs(value: Any) -> list[tuple[str, RefPath]]:
    """参数里出现的全部 `$` 引用（键路径, 引用）。嵌套的字典/列表也会检查。"""
    found: list[tuple[str, RefPath]] = []

    def walk(v: Any, where: str) -> None:
        if isinstance(v, str):
            ref = parse_ref(v)
            if ref is not None:
                found.append((where, ref))
        elif isinstance(v, Mapping):
            for k, sub in v.items():
                walk(sub, f"{where}.{k}" if where else str(k))
        elif isinstance(v, list):
            for i, sub in enumerate(v):
                walk(sub, f"{where}[{i}]")

    walk(value, "")
    return found


def bind_args(args: Mapping[str, Any], lookup: Callable[[RefPath], Any]) -> dict[str, Any]:
    """把参数里的 `$` 引用换成上游输出中的值（执行时调用）。"""

    def sub(v: Any) -> Any:
        if isinstance(v, str):
            ref = parse_ref(v)
            return lookup(ref) if ref is not None else v
        if isinstance(v, Mapping):
            return {k: sub(x) for k, x in v.items()}
        if isinstance(v, list):
            return [sub(x) for x in v]
        return v

    return {k: sub(v) for k, v in args.items()}


def output_lookup(
    outputs: Mapping[str, Any], loop: Mapping[str, Any] | None = None
) -> Callable[[RefPath], Any]:
    """按"上游节点输出 + 循环变量"取值的 lookup。"""

    def lookup(ref: RefPath) -> Any:
        if loop is not None and ref.root in loop:
            return resolve_path(loop[ref.root], ref.path)
        if ref.root not in outputs:
            raise RefError(f"上游节点 {ref.root} 还没有输出")
        return resolve_path(outputs[ref.root], ref.path)

    return lookup


@dataclass(frozen=True)
class ExpandedNode:
    """for_each 展开后的一次执行；普通节点展开为它自己（index=None）。"""

    node: PlanNode
    index: int | None
    args: dict[str, Any]  # 已绑定 `$` 引用

    @property
    def key(self) -> str:
        return self.node.id if self.index is None else f"{self.node.id}#{self.index}"


def expand(
    node: PlanNode, outputs: Mapping[str, Any], *, limit: int = MAX_FOR_EACH
) -> list[ExpandedNode]:
    """执行时展开节点：绑定引用；for_each 逐项展开，超过上限直接拒绝（不截断）。"""
    if node.for_each is None:
        return [ExpandedNode(node, None, bind_args(node.args, output_lookup(outputs)))]
    if node.as_ is None:
        raise RefError("for_each 需要用 as 指定循环变量名")
    if isinstance(node.for_each, list):
        items = node.for_each
    else:
        ref = parse_ref(node.for_each)
        if ref is None:
            raise RefError("for_each 只能是列表或 $ 引用")
        items = output_lookup(outputs)(ref)
    if not isinstance(items, list):
        raise RefError("for_each 引用的不是列表")
    if len(items) > limit:
        raise RefError(f"for_each 展开 {len(items)} 项，超过上限 {limit}")
    return [
        ExpandedNode(node, i, bind_args(node.args, output_lookup(outputs, {node.as_: item})))
        for i, item in enumerate(items)
    ]


def is_node_id(text: str) -> bool:
    return bool(_NODE_ID_RE.match(text))
