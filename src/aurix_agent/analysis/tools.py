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
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from aurix_agent.analysis.cache import MAX_SPAN_DAYS, AnalysisError, Fetch, TxnCache, Window
from aurix_agent.analysis.reports import (
    GROUP_BY,
    LOOKBACK_DAYS,
    GroupBy,
    by_account,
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
# account_id 写 all：一次统计本会话的全部账户（合并后的合计、占比、各账户小计都由代码算好）。
# 用户有活期与储蓄两个账户时，问"上个月花了多少"本来就要合并——之前只能由模型跨账户相加
ALL_ACCOUNTS = "all"
_PERIOD = re.compile(r"^(\d{4})(?:-(\d{2}))?$")

_ACCOUNT = {
    "type": "string",
    "description": (
        f'账户 ID（如 acc_001），必须来自本会话的查询结果；写 "{ALL_ACCOUNTS}" 表示本会话全部'
        "账户（合并统计，另给 by_account 分账户小计）"
    ),
}
_FROM = {"type": "string", "description": "起始日期 YYYY-MM-DD（银行日期）"}
_TO = {"type": "string", "description": "截止日期 YYYY-MM-DD（含当天）"}
_SQL_DESC = (
    "一条 SQLite 的 SELECT 语句，只能查表 txns（from~to 之间的流水；account_id 为 all 时是全部"
    "账户，按 account_id 列区分）。列："
    "id, account_id, occurred_at, date('YYYY-MM-DD'), month('YYYY-MM'), hour(银行时间 0-23), "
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
        accounts: Sequence[str] = (),
    ) -> AnalysisRun:
        """`accounts`：本会话的全部账户，`account_id` 写 all 时按它们合并统计。"""
        asked = str(args["account_id"])
        targets = self._targets(asked, accounts)
        if tool == "bill_subscriptions":
            if mandates is None:
                raise AnalysisError("TOOL_NOT_ALLOWED", "订阅识别需要代扣协议数据")
            raw = await mandates()
            items = raw.get("items") if isinstance(raw, Mapping) else raw
            listed = [
                m
                for m in (items if isinstance(items, list) else [])
                if isinstance(m, Mapping)
                and (asked == ALL_ACCOUNTS or m.get("account_id", asked) == asked)
            ]
            start = today - timedelta(days=SUBSCRIPTION_DAYS)
            w = await self._window(targets, start, today, fetch)
            return self._done(
                find_subscriptions(w.rows, listed, today=today), w, targets, start, today
            )
        if tool == "bill_report":
            return await self._report(targets, str(args.get("period", "")), today, fetch)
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
            w = await self._window(targets, min(lookback, start), end, fetch)
            data = find_anomalies(w.rows, start=start, end=end)
            return self._done(data, w, targets, start, end)
        start, end = self._range(args, today)
        if tool == "bill_summary":
            direction = str(args.get("direction") or "out")
            group = str(args.get("group_by") or "merchant_category")
            if direction not in ("in", "out") or group not in GROUP_BY:
                raise AnalysisError("ARG_INVALID", "direction 或 group_by 取值不合法")
            w = await self._window(targets, start, end, fetch)
            gb: GroupBy = next(g for g in GROUP_BY if g == group)
            return self._done(
                summary(w.rows, start=start, end=end, direction=direction, group_by=gb),
                w,
                targets,
                start,
                end,
            )
        if tool == "bill_query":
            sql = args.get("sql")
            if not isinstance(sql, str):
                raise AnalysisError("ARG_INVALID", "sql 必须是字符串")
            w = await self._window(targets, start, end, fetch)
            result = await run_sql(w.rows, sql)
            elapsed = result.pop("elapsed_ms")
            run = self._done(
                {"from": start.isoformat(), "to": end.isoformat(), **result}, w, targets, start, end
            )
            run.audit.update(
                {"sql": sql, "elapsed_ms": elapsed, "result_rows": result["row_count"]}
            )
            return run
        raise AnalysisError("TOOL_NOT_ALLOWED", f"未知分析工具 {tool}")

    @staticmethod
    def _targets(asked: str, accounts: Sequence[str]) -> list[str]:
        if asked != ALL_ACCOUNTS:
            return [asked]
        if not accounts:
            raise AnalysisError("ACCOUNT_REQUIRED", "先查询账户列表，再按全部账户统计")
        return list(accounts)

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

    async def _window(self, targets: Sequence[str], start: date, end: date, fetch: Fetch) -> Window:
        """一个账户直接取缓存；`all` 时逐账户取再合并（截断按任一账户截断算，如实说明不完整）。"""
        if len(targets) == 1:
            return await self.cache.window(targets[0], start, end, fetch)
        windows = [await self.cache.window(a, start, end, fetch) for a in targets]
        rows = sorted((t for w in windows for t in w.rows), key=lambda t: t.occurred_at)
        return Window(rows, truncated=any(w.truncated for w in windows))

    @staticmethod
    def _done(
        data: dict[str, Any],
        w: Window,
        targets: Sequence[str],
        start: date,
        end: date,
    ) -> AnalysisRun:
        if w.truncated:
            data["note"] = "流水太多，只统计了最早的一部分，结果不完整"
        if len(targets) > 1:
            # 多账户合并：口径写清楚，并给出每个账户的小计（模型不必自己跨账户加减）
            data["accounts"] = list(targets)
            data["by_account"] = by_account(w.rows, start=start, end=end)
            _tag_accounts(data, w.rows)
        return AnalysisRun(data, {"txns": len(w.rows), "truncated": w.truncated})

    async def _report(
        self, targets: Sequence[str], period: str, today: date, fetch: Fetch
    ) -> AnalysisRun:
        if period == "last12m":
            first = today.replace(day=1)
            for _ in range(11):
                first = (first - timedelta(days=1)).replace(day=1)
            w = await self._window(targets, first, today, fetch)
            return self._done(
                year_report(w.rows, start=first, end=today, period="近12个月"),
                w,
                targets,
                first,
                today,
            )
        m = _PERIOD.match(period)
        if m is None:
            raise AnalysisError("ARG_INVALID", "period 写 YYYY-MM、YYYY 或 last12m")
        year = int(m.group(1))
        if m.group(2) is None:
            start, end = date(year, 1, 1), min(date(year, 12, 31), today)
            self._check(start, end, today)
            w = await self._window(targets, start, end, fetch)
            return self._done(
                year_report(w.rows, start=start, end=end, period=period), w, targets, start, end
            )
        month = f"{year:04d}-{m.group(2)}"
        try:
            start = date.fromisoformat(f"{month}-01")
        except ValueError:
            raise AnalysisError("ARG_INVALID", "月份不合法") from None
        self._check(start, start, today)
        prev_start = date.fromisoformat(f"{previous_month(month)}-01")
        month_end = (start.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
        end = min(month_end, today)
        w = await self._window(targets, prev_start, end, fetch)
        return self._done(month_report(w.rows, month, today), w, targets, start, end)


def _tag_accounts(data: dict[str, Any], rows: Sequence[Any]) -> None:
    """合并统计时给逐笔数据标上属于哪个账户（月报的 top_expenses、异常的 items）。

    单账户时什么都不加：一个账户的报告里每条都写 account_id 只是噪音。
    """
    owner = {t.id: t.account_id for t in rows if t.id and t.account_id}
    for key in ("top_expenses", "items"):
        items = data.get(key)
        if not isinstance(items, list):
            continue
        for item in items:
            if isinstance(item, dict) and isinstance(item.get("id"), str):
                account = owner.get(item["id"])
                if account:
                    item["account_id"] = account
