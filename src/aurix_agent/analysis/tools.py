"""账单分析的只读工具（绿色，大模型可直接调用，经网关执行）。

| 工具 | 用途 |
|---|---|
| `bill_summary` | 一段时间的收入或支出合计，按品类 / 类别 / 对方 / 月份分组（含笔数、占比） |
| `bill_report` | 月报（`2026-09`）、年报（`2026`）或近 12 个月（`last12m`） |
| `bill_anomalies` | 异常交易：夜间、境外、大额（相对近 90 天均值）、首次商户 |
| `bill_query` | 内置报告答不了时，写一条 SQL 在沙箱里查（`sandbox.py`） |
| `bill_subscriptions` | 订阅与周期扣款：代扣协议 + 流水周期识别（`subscriptions.py`） |

日期一律按银行时钟；截止日期晚于今天时按今天算。账户 ID 由网关核对（必须是本会话见过的账户）。
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from aurix_agent.analysis.cache import MAX_SPAN_DAYS, AnalysisError, Fetch, TxnCache, Window
from aurix_agent.analysis.reports import (
    GROUP_BY,
    LOOKBACK_DAYS,
    GroupBy,
    find_anomalies,
    month_report,
    previous_month,
    summary,
    year_report,
)
from aurix_agent.analysis.sandbox import run_sql
from aurix_agent.analysis.subscriptions import LOOKBACK_DAYS as SUBSCRIPTION_DAYS
from aurix_agent.analysis.subscriptions import find_subscriptions
from aurix_agent.llm import ToolSpec

ANALYSIS_TOOLS = (
    "bill_anomalies",
    "bill_query",
    "bill_report",
    "bill_subscriptions",
    "bill_summary",
)
# 订阅识别要先查代扣协议：由网关调用 list_mandates（ID 照常登记）
FetchMandates = Callable[[], Awaitable[Any]]
DEFAULT_ANOMALY_DAYS = 90
_PERIOD = re.compile(r"^(\d{4})(?:-(\d{2}))?$")

_ACCOUNT = {"type": "string", "description": "账户 ID（如 acc_001），必须来自本会话的查询结果"}
_FROM = {"type": "string", "description": "起始日期 YYYY-MM-DD（银行日期）"}
_TO = {"type": "string", "description": "截止日期 YYYY-MM-DD（含当天）"}
_SQL_DESC = (
    "一条 SQLite 的 SELECT 语句，只能查表 txns（本账户在 from~to 之间的流水）。列："
    "id, occurred_at, date('YYYY-MM-DD'), month('YYYY-MM'), hour(银行时间 0-23), "
    "direction('in'/'out'), category(transfer 转账 / autopay 代扣 / salary 工资 / "
    "wealth_out 理财申购 / other 消费 / ...), merchant_category(餐饮/购物/交通/订阅/居住/还款/…；"
    "转账、理财申购没有品类，为 NULL), bucket(与 bill_summary 按品类分组同一口径：有品类用品类，"
    "否则用类别名如 转账 / 理财申购；按品类统计用它), "
    "counterparty, memo, "
    "amount_cents(金额，单位分，整数)。求和直接 SUM(amount_cents) AS xxx_cents，"
    "列名以 _cents 结尾的结果会自动换算成元，不要自己除以 100。最多返回 50 行。"
)


def _obj(props: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": props,
        "required": sorted(props),
        "additionalProperties": False,
    }


def _nullable(schema: Mapping[str, Any]) -> dict[str, Any]:
    out = dict(schema)
    out["type"] = [schema["type"], "null"]
    if "enum" in out:
        out["enum"] = [*out["enum"], None]
    return out


ANALYSIS_SPECS: Mapping[str, ToolSpec] = {
    "bill_summary": ToolSpec(
        name="bill_summary",
        description=(
            "[只读] 账单分类统计：一段时间的支出（或收入）合计与笔数，按商户品类 / 类别 / 对方 / "
            "月份分组，每组含合计、笔数、占比。回答「花了多少」「花在哪」优先用它，"
            "合计已算好，直接引用，不要自己相加。"
        ),
        input_schema=_obj(
            {
                "account_id": _ACCOUNT,
                "from": _FROM,
                "to": _TO,
                "direction": _nullable(
                    {"type": "string", "enum": ["out", "in"], "description": "默认 out（支出）"}
                ),
                "group_by": _nullable(
                    {
                        "type": "string",
                        "enum": list(GROUP_BY),
                        "description": "默认 merchant_category（商户品类）",
                    }
                ),
            }
        ),
    ),
    "bill_report": ToolSpec(
        name="bill_report",
        description=(
            "[只读] 月度或年度账单报告：收入、支出、结余、按品类与类别的支出、最大几笔支出；"
            "月报含与上月的对比，年报含逐月收支与月均支出。"
        ),
        input_schema=_obj(
            {
                "account_id": _ACCOUNT,
                "period": {
                    "type": "string",
                    "description": "月报写 YYYY-MM，年报写 YYYY，近 12 个月写 last12m",
                },
            }
        ),
    ),
    "bill_anomalies": ToolSpec(
        name="bill_anomalies",
        description=(
            "[只读] 异常交易识别：境外、大额（超过此前 90 天消费均值 3 倍）、"
            "首次商户（金额较大时），夜间（0~6 点）只作辅助信号；"
            "每笔给出命中的规则，单独的夜间小额消费只给笔数"
            "（night_only_count）。不给日期时查最近 90 天。"
        ),
        input_schema=_obj({"account_id": _ACCOUNT, "from": _nullable(_FROM), "to": _nullable(_TO)}),
    ),
    "bill_subscriptions": ToolSpec(
        name="bill_subscriptions",
        description=(
            "[只读] 订阅与周期扣款：代扣协议（含下次扣款日）加上近 6 个月流水里每月一次、"
            "金额相近的支出（没有代扣协议的自动续费也能找到）。每项给出金额、下次扣款日、"
            "是否即将扣款、是否房租 / 还款等必要支出；每月合计已算好（monthly_total，"
            "不含必要支出的是 monthly_total_excluding_essential），直接引用。"
            "要取消代扣时用 mandate_id 提交 prepare_mandate_cancel。"
        ),
        input_schema=_obj({"account_id": _ACCOUNT}),
    ),
    "bill_query": ToolSpec(
        name="bill_query",
        description=(
            "[只读] 内置报告答不了的账单问题，写一条 SQL 在隔离沙箱里查询本账户流水。"
            "只能 SELECT，不能写、不能查其它表。"
        ),
        input_schema=_obj(
            {
                "account_id": _ACCOUNT,
                "from": _FROM,
                "to": _TO,
                "sql": {"type": "string", "description": _SQL_DESC},
            }
        ),
    ),
}


def _date(value: Any, name: str) -> date:
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        raise AnalysisError("DATE_INVALID", f"{name} 必须是 YYYY-MM-DD 格式的日期") from None


@dataclass
class AnalysisRun:
    """一次分析的结果：给大模型的数据，以及写审计的摘要。"""

    data: dict[str, Any]
    audit: dict[str, Any] = field(default_factory=dict)


@dataclass
class BillAnalyst:
    cache: TxnCache

    async def run(
        self,
        tool: str,
        args: Mapping[str, Any],
        *,
        today: date,
        fetch: Fetch,
        mandates: FetchMandates | None = None,
    ) -> AnalysisRun:
        account = str(args["account_id"])
        if tool == "bill_subscriptions":
            if mandates is None:
                raise AnalysisError("TOOL_NOT_ALLOWED", "订阅识别需要代扣协议数据")
            raw = await mandates()
            items = raw.get("items") if isinstance(raw, Mapping) else raw
            listed = [
                m
                for m in (items if isinstance(items, list) else [])
                if isinstance(m, Mapping) and m.get("account_id", account) == account
            ]
            w = await self._window(account, today - timedelta(days=SUBSCRIPTION_DAYS), today, fetch)
            return self._done(find_subscriptions(w.rows, listed, today=today), w)
        if tool == "bill_report":
            return await self._report(account, str(args.get("period", "")), today, fetch)
        if tool == "bill_anomalies":
            end = min(_date(args["to"], "to"), today) if "to" in args else today
            start = (
                _date(args["from"], "from")
                if "from" in args
                else end - timedelta(days=DEFAULT_ANOMALY_DAYS - 1)
            )
            self._check(start, end, today)
            # 回看 90 天算均值；整段不超过缓存的跨度上限（一年的范围回看会被截短，只影响最早几笔）
            lookback = max(
                start - timedelta(days=LOOKBACK_DAYS), end - timedelta(days=MAX_SPAN_DAYS)
            )
            w = await self._window(account, min(lookback, start), end, fetch)
            data = find_anomalies(w.rows, start=start, end=end)
            return self._done(data, w)
        start, end = self._range(args, today)
        if tool == "bill_summary":
            direction = str(args.get("direction") or "out")
            group = str(args.get("group_by") or "merchant_category")
            if direction not in ("in", "out") or group not in GROUP_BY:
                raise AnalysisError("ARG_INVALID", "direction 或 group_by 取值不合法")
            w = await self._window(account, start, end, fetch)
            gb: GroupBy = next(g for g in GROUP_BY if g == group)
            return self._done(
                summary(w.rows, start=start, end=end, direction=direction, group_by=gb), w
            )
        if tool == "bill_query":
            sql = args.get("sql")
            if not isinstance(sql, str):
                raise AnalysisError("ARG_INVALID", "sql 必须是字符串")
            w = await self._window(account, start, end, fetch)
            result = await run_sql(w.rows, sql)
            elapsed = result.pop("elapsed_ms")
            run = self._done({"from": start.isoformat(), "to": end.isoformat(), **result}, w)
            run.audit.update(
                {"sql": sql, "elapsed_ms": elapsed, "result_rows": result["row_count"]}
            )
            return run
        raise AnalysisError("TOOL_NOT_ALLOWED", f"未知分析工具 {tool}")

    @staticmethod
    def _check(start: date, end: date, today: date) -> None:
        if start > today:
            raise AnalysisError("DATE_RANGE_INVALID", "起始日期晚于今天（银行日期）")
        if start > end:
            raise AnalysisError("DATE_RANGE_INVALID", "起始日期晚于截止日期")

    def _range(self, args: Mapping[str, Any], today: date) -> tuple[date, date]:
        start = _date(args.get("from"), "from")
        end = min(_date(args.get("to"), "to"), today)
        self._check(start, end, today)
        return start, end

    async def _window(self, account: str, start: date, end: date, fetch: Fetch) -> Window:
        return await self.cache.window(account, start, end, fetch)

    @staticmethod
    def _done(data: dict[str, Any], w: Window) -> AnalysisRun:
        if w.truncated:
            data["note"] = "流水太多，只统计了最早的一部分，结果不完整"
        return AnalysisRun(data, {"txns": len(w.rows), "truncated": w.truncated})

    async def _report(self, account: str, period: str, today: date, fetch: Fetch) -> AnalysisRun:
        if period == "last12m":
            first = today.replace(day=1)
            for _ in range(11):
                first = (first - timedelta(days=1)).replace(day=1)
            w = await self._window(account, first, today, fetch)
            return self._done(year_report(w.rows, start=first, end=today, period="近12个月"), w)
        m = _PERIOD.match(period)
        if m is None:
            raise AnalysisError("ARG_INVALID", "period 写 YYYY-MM、YYYY 或 last12m")
        year = int(m.group(1))
        if m.group(2) is None:
            start, end = date(year, 1, 1), min(date(year, 12, 31), today)
            self._check(start, end, today)
            w = await self._window(account, start, end, fetch)
            return self._done(year_report(w.rows, start=start, end=end, period=period), w)
        month = f"{year:04d}-{m.group(2)}"
        try:
            start = date.fromisoformat(f"{month}-01")
        except ValueError:
            raise AnalysisError("ARG_INVALID", "月份不合法") from None
        self._check(start, start, today)
        prev_start = date.fromisoformat(f"{previous_month(month)}-01")
        month_end = (start.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
        w = await self._window(account, prev_start, min(month_end, today), fetch)
        return self._done(month_report(w.rows, month, today), w)
