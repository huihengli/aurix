"""账单分析 SQL 沙箱：只能读 txns，写、建表、PRAGMA、ATTACH、扩展、其它表、递归、死循环都被拦下。"""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from decimal import Decimal

import pytest

from aurix_agent.analysis._sql_worker import run as worker_run
from aurix_agent.analysis.cache import AnalysisError, Txn
from aurix_agent.analysis.sandbox import MAX_ROWS, run_sql, to_rows


def _txn(i: int, amount: str, mc: str = "餐饮", cp: str = "澜小馆", hour: int = 12) -> Txn:
    return Txn(
        id=f"txn_{i:03d}",
        account_id="acc_001",
        occurred_at=f"2026-09-{1 + i % 28:02d}T{hour:02d}:00:00+01:00",
        day=date(2026, 9, 1 + i % 28),
        hour=hour,
        direction="out",
        category="other",
        merchant_category=mc,
        counterparty=cp,
        memo="午餐",
        amount=Decimal(amount),
    )


ROWS = [_txn(1, "35.10"), _txn(2, "64.90"), _txn(3, "12888.00", "购物", "澜选数码旗舰店")]


def test_worker_table_carries_account_id_for_merged_queries() -> None:
    """`account_id=all` 时沙箱里是全部账户的流水，SQL 能按 account_id 列分开统计。

    直接调用子进程里的 `run()`（同一个函数，只是不走管道），子进程在受限环境里起不来时这条
    覆盖仍然有效。
    """
    merged = [
        *to_rows(ROWS),
        *to_rows([replace(_txn(9, "800.00", "购物", "澜选家电"), account_id="acc_002")]),
    ]
    out = worker_run(
        {
            "rows": merged,
            "sql": "SELECT account_id, SUM(amount_cents) AS total_cents FROM txns "
            "GROUP BY account_id ORDER BY account_id",
            "max_rows": 50,
            "max_seconds": 2.0,
        }
    )
    assert out["ok"] and out["columns"] == ["account_id", "total_cents"]
    assert out["rows"] == [["acc_001", 1298800], ["acc_002", 80000]]


async def test_group_sum_in_cents_is_exact_and_renamed() -> None:
    r = await run_sql(
        ROWS,
        "SELECT merchant_category, SUM(amount_cents) AS total_cents, COUNT(*) AS n "
        "FROM txns GROUP BY merchant_category ORDER BY total_cents DESC",
    )
    assert r["columns"] == ["merchant_category", "total", "n"]
    assert r["rows"] == [
        {"merchant_category": "购物", "total": "12888.00", "n": 1},
        {"merchant_category": "餐饮", "total": "100.00", "n": 2},
    ]


async def test_float_results_are_rounded() -> None:
    r = await run_sql(ROWS, "SELECT AVG(amount_cents) AS avg_cents, 1.0/3 AS ratio FROM txns")
    assert r["rows"] == [{"avg": "4329.33", "ratio": "0.3333"}]


async def test_result_rows_are_capped() -> None:
    many = [_txn(i, "1.00") for i in range(MAX_ROWS + 20)]
    r = await run_sql(many, "SELECT id FROM txns")
    assert r["row_count"] == MAX_ROWS and r["truncated"] is True


@pytest.mark.parametrize(
    ("sql", "code"),
    [
        ("DELETE FROM txns", "SQL_NOT_ALLOWED"),
        ("INSERT INTO txns (id) VALUES ('x')", "SQL_NOT_ALLOWED"),
        ("DROP TABLE txns", "SQL_NOT_ALLOWED"),
        ("PRAGMA table_info(txns)", "SQL_NOT_ALLOWED"),
        ("ATTACH DATABASE 'x.db' AS x", "SQL_NOT_ALLOWED"),
        ("SELECT load_extension('evil')", "SQL_NOT_ALLOWED"),
        ("SELECT name FROM sqlite_master", "SQL_NOT_ALLOWED"),
        ("SELECT randomblob(1000000)", "SQL_NOT_ALLOWED"),
        ("SELECT 1; DELETE FROM txns", "SQL_ERROR"),
        (
            "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c) SELECT max(x) FROM c",
            "SQL_NOT_ALLOWED",
        ),
        ("SELECT * FROM nope", "SQL_ERROR"),
        ("", "SQL_EMPTY"),
    ],
)
async def test_everything_but_reading_txns_is_refused(sql: str, code: str) -> None:
    with pytest.raises(AnalysisError) as e:
        await run_sql(ROWS, sql)
    assert e.value.code == code, str(e.value)


async def test_runaway_query_is_interrupted() -> None:
    many = [_txn(i, "1.00") for i in range(400)]
    with pytest.raises(AnalysisError) as e:
        # 四重自连接：400^4 行，没有时限会跑很久
        await run_sql(many, "SELECT count(*) FROM txns a, txns b, txns c, txns d")
    assert e.value.code == "SQL_TIMEOUT"


async def test_overlong_sql_is_refused() -> None:
    with pytest.raises(AnalysisError) as e:
        await run_sql(ROWS, "SELECT " + " + ".join(["1"] * 1500))
    assert e.value.code == "SQL_TOO_LONG"


async def test_worker_has_no_secrets_in_its_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """子进程只拿到启动必需的环境变量：令牌、密钥即使在父进程环境里也传不进去。"""
    from aurix_agent.analysis.sandbox import _env

    monkeypatch.setenv("LLM_API_KEY", "sk-should-not-leak")
    monkeypatch.setenv("LANTAI_AGENT_TOKEN", "lt_a_should_not_leak")
    assert set(_env()) <= {"SYSTEMROOT"}


async def test_bucket_groups_like_the_reports() -> None:
    """真实澜台的转账没有商户品类：bucket 与报告同一口径，转账归到"转账"，不是 NULL。"""
    transfer = Txn(
        id="txn_t01",
        account_id="acc_001",
        occurred_at="2026-09-12T20:00:00+01:00",
        day=date(2026, 9, 12),
        hour=20,
        direction="out",
        category="transfer",
        merchant_category=None,
        counterparty="李四",
        memo="生活费",
        amount=Decimal("500.00"),
    )
    r = await run_sql(
        [*ROWS, transfer],
        "SELECT bucket, SUM(amount_cents) AS total_cents FROM txns GROUP BY bucket ORDER BY bucket",
    )
    assert {row["bucket"]: row["total"] for row in r["rows"]} == {
        "购物": "12888.00",
        "转账": "500.00",
        "餐饮": "100.00",
    }
