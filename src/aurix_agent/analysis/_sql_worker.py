"""SQL 沙箱的子进程（由 `sandbox.py` 以 `python -I -S <本文件>` 启动，不导入 Aurix 的任何模块）。

stdin：`{"rows": [[...], ...], "sql": "...", "max_rows": N, "max_seconds": S}`（JSON）
stdout：`{"ok": true, "columns": [...], "rows": [[...]], "truncated": bool}`
        或 `{"ok": false, "code": "...", "message": "..."}`

隔离靠 SQLite 自身的机制，而不是靠检查 SQL 文本：
- 内存库，只有一张 `txns` 表；建表、灌数之后才挂授权回调；
- 授权回调白名单：只允许 SELECT、读 `txns`、白名单内的函数，其它（写、建表、PRAGMA、ATTACH、
  递归 CTE、读其它表）一律拒绝；`query_only`、`ATTACHED=0` 再兜一层；
- 进度回调按墙钟时间中断死循环；结果行数、字符串长度、SQL 长度都有上限；
- 一次只能执行一条语句（`sqlite3` 本身拒绝多语句）。
"""

from __future__ import annotations

import json
import sqlite3
import sys
import time
from typing import Any

SCHEMA = (
    "CREATE TABLE txns ("
    "id TEXT, account_id TEXT, occurred_at TEXT, date TEXT, month TEXT, hour INTEGER, "
    "direction TEXT, category TEXT, merchant_category TEXT, bucket TEXT, counterparty TEXT, "
    "memo TEXT, amount_cents INTEGER)"
)
ALLOWED_FUNCTIONS = frozenset(
    {
        "sum",
        "total",
        "count",
        "avg",
        "min",
        "max",
        "abs",
        "round",
        "coalesce",
        "ifnull",
        "nullif",
        "iif",
        "length",
        "lower",
        "upper",
        "substr",
        "substring",
        "instr",
        "replace",
        "trim",
        "ltrim",
        "rtrim",
        "like",
        "date",
        "time",
        "datetime",
        "strftime",
        "julianday",
        "group_concat",
    }
)


def _authorizer(
    action: int, arg1: str | None, arg2: str | None, _db: str | None, _trigger: str | None
) -> int:
    if action == sqlite3.SQLITE_SELECT:
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_READ:
        return sqlite3.SQLITE_OK if arg1 == "txns" else sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_FUNCTION:
        name = (arg2 or "").lower()
        return sqlite3.SQLITE_OK if name in ALLOWED_FUNCTIONS else sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_DENY


def run(req: dict[str, Any]) -> dict[str, Any]:
    conn = sqlite3.connect(":memory:")
    conn.execute(SCHEMA)
    conn.executemany("INSERT INTO txns VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", req["rows"])
    conn.commit()
    conn.execute("PRAGMA query_only = ON")
    conn.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)
    conn.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH, 4000)
    conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 100000)
    conn.setlimit(sqlite3.SQLITE_LIMIT_COMPOUND_SELECT, 8)
    conn.setlimit(sqlite3.SQLITE_LIMIT_EXPR_DEPTH, 100)
    conn.set_authorizer(_authorizer)
    deadline = time.monotonic() + float(req["max_seconds"])
    conn.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 10000)
    max_rows = int(req["max_rows"])
    try:
        cur = conn.execute(req["sql"])
        columns = [d[0] for d in cur.description or ()]
        rows = cur.fetchmany(max_rows + 1)
    except sqlite3.DatabaseError as e:
        text = str(e)
        if "interrupted" in text:
            return {"ok": False, "code": "SQL_TIMEOUT", "message": "查询超时"}
        if "not authorized" in text or "prohibited" in text or "readonly" in text:
            return {"ok": False, "code": "SQL_NOT_ALLOWED", "message": "只允许查询 txns 表"}
        return {"ok": False, "code": "SQL_ERROR", "message": text[:200]}
    except (sqlite3.Warning, sqlite3.ProgrammingError) as e:
        return {"ok": False, "code": "SQL_ERROR", "message": str(e)[:200]}
    if not columns:
        return {"ok": False, "code": "SQL_NOT_ALLOWED", "message": "只允许查询语句"}
    out: list[list[Any]] = []
    for row in rows[:max_rows]:
        out.append([v if isinstance(v, int | float | str) or v is None else str(v) for v in row])
    return {"ok": True, "columns": columns, "rows": out, "truncated": len(rows) > max_rows}


def main() -> None:
    req = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    sys.stdout.write(json.dumps(run(req), ensure_ascii=True))


if __name__ == "__main__":
    main()
