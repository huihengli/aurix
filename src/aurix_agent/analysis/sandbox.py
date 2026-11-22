"""账单分析沙箱（赛题"沙箱环境：生成的代码在受限、可监控的逻辑隔离环境中运行"，
`docs/Agent架构设计.md` §7 第 2 步）。

大模型写的只能是一条 SQL 查询，不是任意代码：
- 在独立子进程里执行（`python -I -S`：不读环境变量、不加载 site 与当前目录，不导入 Aurix 的任何
  模块，进程里没有令牌、密钥、网络客户端），环境变量只留启动必需的项；
- 子进程里是只装了本次一段流水的内存 SQLite，只有一张 `txns` 表；授权回调白名单只放行 SELECT、
  读 `txns` 与白名单函数（`_sql_worker.py`）；
- 子进程内按墙钟中断长查询，父进程再加一道超时、超时即杀进程；结果最多 `MAX_ROWS` 行；
- 每次执行（SQL、耗时、行数、错误码）由网关写审计。
金额在表里以分为单位的整数存（`amount_cents`），求和没有浮点误差；列名以 `_cents` 结尾的
整数结果换算成元（两位小数字符串）并去掉后缀。
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from collections.abc import Sequence
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from aurix_agent.analysis.cache import AnalysisError, Txn
from aurix_agent.analysis.reports import merchant_group, money

WORKER = Path(__file__).with_name("_sql_worker.py")
MAX_SQL_CHARS = 2000
MAX_ROWS = 50
QUERY_SECONDS = 2.0  # 子进程内的查询时限
PROCESS_SECONDS = 8.0  # 父进程等待子进程（含启动）的时限
_CENTS = "_cents"


def to_rows(txns: Sequence[Txn]) -> list[list[Any]]:
    return [
        [
            t.id,
            t.account_id,
            t.occurred_at,
            t.day.isoformat(),
            t.month,
            t.hour,
            t.direction,
            t.category,
            t.merchant_category,
            merchant_group(t),
            t.counterparty,
            t.memo,
            int((t.amount * 100).to_integral_value()),
        ]
        for t in txns
    ]


def _env() -> dict[str, str]:
    # Windows 上没有 SYSTEMROOT 时 Python 无法初始化随机数等；其它环境变量一概不带
    keep = ("SYSTEMROOT",)
    return {k: v for k in keep if (v := os.environ.get(k))}


def _value(column: str, value: Any) -> Any:
    if column.endswith(_CENTS) and isinstance(value, int | float) and not isinstance(value, bool):
        try:
            return money(Decimal(str(value)) / 100)
        except InvalidOperation:
            return None
    if isinstance(value, float):
        return format(round(value, 4), "f").rstrip("0").rstrip(".") or "0"
    return value


def _column(name: str, taken: set[str]) -> str:
    if name.endswith(_CENTS) and len(name) > len(_CENTS):
        short = name[: -len(_CENTS)]
        if short not in taken:
            return short
    return name


async def run_sql(txns: Sequence[Txn], sql: str) -> dict[str, Any]:
    text = sql.strip().rstrip(";").strip()
    if not text:
        raise AnalysisError("SQL_EMPTY", "SQL 为空")
    if len(text) > MAX_SQL_CHARS:
        raise AnalysisError("SQL_TOO_LONG", f"SQL 不能超过 {MAX_SQL_CHARS} 个字符")
    if not text.lower().startswith(("select", "with")):
        raise AnalysisError("SQL_NOT_ALLOWED", "只允许一条 SELECT 查询")
    payload = json.dumps(
        {"rows": to_rows(txns), "sql": text, "max_rows": MAX_ROWS, "max_seconds": QUERY_SECONDS},
        ensure_ascii=True,
    ).encode("utf-8")
    started = time.monotonic()
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        "-S",
        str(WORKER),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=_env(),
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(payload), PROCESS_SECONDS)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        raise AnalysisError("SQL_TIMEOUT", "查询超时") from None
    elapsed_ms = int((time.monotonic() - started) * 1000)
    try:
        res = json.loads(out.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise AnalysisError("SQL_SANDBOX_FAILED", "分析沙箱没有给出结果") from None
    if not isinstance(res, dict) or not res.get("ok"):
        code = str(res.get("code") or "SQL_ERROR") if isinstance(res, dict) else "SQL_ERROR"
        msg = str(res.get("message") or "查询失败") if isinstance(res, dict) else "查询失败"
        raise AnalysisError(code, msg)
    raw_cols = [str(c) for c in res["columns"]]
    taken: set[str] = set(raw_cols)
    cols = []
    for c in raw_cols:
        name = _column(c, taken)
        taken.add(name)
        cols.append(name)
    rows = [
        {name: _value(raw, v) for name, raw, v in zip(cols, raw_cols, row, strict=True)}
        for row in res["rows"]
    ]
    return {
        "columns": cols,
        "rows": rows,
        "row_count": len(rows),
        "truncated": bool(res.get("truncated")),
        "elapsed_ms": elapsed_ms,
    }
