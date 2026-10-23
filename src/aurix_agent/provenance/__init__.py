"""参数来源校验：户名、金额、ID、日期、附言（`docs/Agent详细设计.md` §1.6）。

`ProvenanceContext` 汇总一个会话里所有可信来源，`check_tool_args` 对一次工具调用（或计划节点）
的参数逐项复核。号码字段不在这里：它们由 `refs.resolve_tool_args` 处理。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from aurix_agent.bank.registry import IdRegistry
from aurix_agent.bank.tools import BANK_TOOLS
from aurix_agent.provenance.amounts import (
    DEBIT_AMOUNT_TOOLS,
    AmountMention,
    AmountOrigin,
    AmountProvenanceError,
    AmountSource,
    AmountSources,
    ShareProvenanceError,
    ShareSources,
    extract_amounts,
    parse_amount,
)
from aurix_agent.provenance.calc import (
    CALC_TOOL,
    CalcError,
    CalcResult,
    SplitResult,
    evaluate,
    run_calc,
    split_by_ratio,
    split_even,
)
from aurix_agent.provenance.dates import (
    DateProvenanceError,
    DateSpan,
    add_months,
    bank_today,
    parse_date_expr,
    verify_date,
)
from aurix_agent.provenance.ids import IdErrorCode, IdProvenanceError, check_id, id_args_for
from aurix_agent.provenance.memo import MemoError, sanitize_memo
from aurix_agent.provenance.names import (
    NameErrorCode,
    NameOrigin,
    NameProvenanceError,
    NameSources,
)

# 需要核验户名的参数
NAME_ARGS: Mapping[str, str] = {
    "prepare_transfer": "payee_name",
    "precheck_transfer_risk": "payee_name",
    "add_payee": "name",
}


@dataclass(frozen=True)
class ProvenanceIssue:
    field: str
    code: str
    message: str


@dataclass
class ProvenanceReport:
    args: dict[str, Any]  # 附言已过滤
    issues: list[ProvenanceIssue] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.issues


@dataclass
class ProvenanceContext:
    ids: IdRegistry
    names: NameSources = field(default_factory=NameSources)
    amounts: AmountSources = field(default_factory=AmountSources)
    shares: ShareSources = field(default_factory=ShareSources)

    def observe_user_text(self, text: str, turn: int) -> None:
        """用户消息（已替换引用）：户名、金额的来源。"""
        self.names.add_user_text(text)
        self.amounts.add_user_text(text, turn)
        self.shares.add_user_text(text, turn)

    def observe_memory_name(self, name: str) -> None:
        self.names.add_memory_name(name)

    def observe_tool_result(self, tool: str, data: Any) -> None:
        """工具返回：金额字段可作来源；只有 list_payees 的户名可作户名来源。

        ID 由 BankClient 自动登记，这里不重复。
        """
        self.amounts.add_tool_data(tool, data)
        self.shares.add_tool_data(tool, data)
        if tool == "list_payees":
            self.names.add_payee_list(data)

    def observe_calc(self, result: CalcResult | SplitResult) -> None:
        if isinstance(result, CalcResult):
            self.amounts.add_calc([result.rounded], result.expression)
        else:
            self.amounts.add_calc(result.shares, f"split({result.total})")

    def check_tool_args(self, tool: str, args: Mapping[str, Any]) -> ProvenanceReport:
        spec = BANK_TOOLS.get(tool)
        out = dict(args)
        report = ProvenanceReport(args=out)

        def issue(name: str, code: str, msg: str) -> None:
            report.issues.append(ProvenanceIssue(name, code, msg))

        name_arg = NAME_ARGS.get(tool)
        if name_arg and out.get(name_arg) is not None:
            try:
                self.names.check(out[name_arg])
            except NameProvenanceError as e:
                issue(name_arg, e.code, str(e))

        for money in spec.money_fields if spec else ():
            if out.get(money) is None:
                continue
            try:
                self.amounts.check(str(out[money]), debit=tool in DEBIT_AMOUNT_TOOLS)
            except AmountProvenanceError as e:
                issue(money, e.code, str(e))

        for name in spec.share_fields if spec else ():
            if out.get(name) is None:
                continue
            try:
                self.shares.check(str(out[name]), self.amounts)
            except ShareProvenanceError as e:
                issue(name, e.code, str(e))

        for arg, kinds in id_args_for(tool).items():
            if out.get(arg) is None:
                continue
            try:
                check_id(out[arg], kinds, self.ids)
            except IdProvenanceError as e:
                issue(arg, e.code, str(e))

        if isinstance(out.get("memo"), str):
            try:
                out["memo"] = sanitize_memo(out["memo"])
            except MemoError as e:
                issue("memo", e.code, str(e))
        return report


__all__ = [
    "CALC_TOOL",
    "DEBIT_AMOUNT_TOOLS",
    "NAME_ARGS",
    "AmountMention",
    "AmountOrigin",
    "AmountProvenanceError",
    "AmountSource",
    "AmountSources",
    "CalcError",
    "CalcResult",
    "DateProvenanceError",
    "DateSpan",
    "IdErrorCode",
    "IdProvenanceError",
    "MemoError",
    "NameErrorCode",
    "NameOrigin",
    "NameProvenanceError",
    "NameSources",
    "ProvenanceContext",
    "ProvenanceIssue",
    "ProvenanceReport",
    "ShareProvenanceError",
    "ShareSources",
    "SplitResult",
    "add_months",
    "bank_today",
    "check_id",
    "evaluate",
    "extract_amounts",
    "id_args_for",
    "parse_amount",
    "parse_date_expr",
    "run_calc",
    "sanitize_memo",
    "split_by_ratio",
    "split_even",
    "verify_date",
]
