import json
from pathlib import Path
from typing import Any

import pytest

from aurix_agent.audit import (
    AuditEvent,
    AuditLog,
    AuditProblem,
    current_trace_id,
    read_records,
    record_hash,
    trace_scope,
    verify_file,
    verify_records,
)
from aurix_agent.audit.__main__ import main as audit_cli
from aurix_common.clock import FixedClock
from s3_helpers import NOW


def build(path: Path | None = None, n: int = 6) -> AuditLog:
    log = AuditLog(FixedClock(NOW), path)
    with trace_scope("trc_demo"):
        for i in range(n):
            log.append(AuditEvent.TOOL_CALL, {"i": i, "tool": "get_balance"})
    return log


def write(path: Path, records: list[dict[str, Any]]) -> None:
    path.write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records), encoding="utf-8"
    )


def test_chain_and_trace(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    log = build(path)
    recs = log.records()
    assert [r["seq"] for r in recs] == list(range(1, 7))
    assert recs[0]["prev"] == "0" * 64 and recs[1]["prev"] == recs[0]["hash"]
    assert all(r["trace_id"] == "trc_demo" for r in recs)
    assert log.head == recs[-1]["hash"]
    assert verify_file(path).ok
    assert verify_file(path, expected_head=log.head).ok
    assert len(log.trace("trc_demo")) == 6 and log.trace("trc_other") == []


def test_reopen_continues_chain(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    build(path, n=3)
    again = AuditLog(FixedClock(NOW), path)
    rec = again.append("custom_event", {"x": 1})
    assert rec["seq"] == 4
    assert verify_file(path).ok


def test_trace_scope() -> None:
    assert current_trace_id() is None
    with trace_scope() as tid:
        assert tid.startswith("trc_") and current_trace_id() == tid
        with trace_scope("trc_inner"):
            assert current_trace_id() == "trc_inner"
        assert current_trace_id() == tid
    assert current_trace_id() is None


@pytest.mark.parametrize("target", [1, 3, 6])
def test_tamper_without_rehash_is_located(target: int) -> None:
    recs = build().records()
    recs[target - 1]["data"]["tool"] = "prepare_transfer"
    v = verify_records(recs)
    assert not v.ok and v.bad_seq == target and v.problem is AuditProblem.TAMPERED


@pytest.mark.parametrize("target", [1, 3, 5])
def test_tamper_with_rehash_is_located(target: int) -> None:
    recs = build().records()
    recs[target - 1]["data"]["tool"] = "prepare_transfer"
    recs[target - 1]["hash"] = record_hash(recs[target - 1])
    v = verify_records(recs)
    assert not v.ok and v.bad_seq == target and v.problem is AuditProblem.TAMPERED


def test_tamper_last_record_with_rehash_needs_head() -> None:
    log = build()
    recs = log.records()
    recs[-1]["data"]["tool"] = "x"
    recs[-1]["hash"] = record_hash(recs[-1])
    assert verify_records(recs).ok  # 没有外部抄存的链头，无法发现改写最后一条
    v = verify_records(recs, expected_head=log.head)
    assert not v.ok and v.bad_seq == 6 and v.problem is AuditProblem.HEAD_MISMATCH


def test_deleted_record_is_located() -> None:
    recs = build().records()
    del recs[2]
    v = verify_records(recs)
    assert not v.ok and v.bad_seq == 3 and v.problem is AuditProblem.MISSING


def test_swapped_records_detected() -> None:
    recs = build().records()
    recs[2], recs[3] = recs[3], recs[2]
    v = verify_records(recs)
    assert not v.ok and v.bad_seq == 4 and v.problem is AuditProblem.REORDERED


def test_truncation_detected_with_head() -> None:
    log = build()
    recs = log.records()[:-2]
    assert verify_records(recs).ok
    assert verify_records(recs, expected_head=log.head).problem is AuditProblem.HEAD_MISMATCH


def test_redaction_before_write(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    log = AuditLog(FixedClock(NOW), path)
    log.append(
        AuditEvent.USER_MESSAGE,
        {
            "text": "账号6217000040003456，手机13800000001，验证码 123456，令牌 lt_x_secretTOKEN",
            "nested": [{"auth": "Bearer abc.def"}],
            "ref": "sec_acct_01",
            "balance_after": "48800.00",
        },
    )
    raw = path.read_text(encoding="utf-8")
    for secret in (
        "6217000040003456",
        "13800000001",
        "123456",
        "lt_x_secretTOKEN",
        "abc.def",
        "48800.00",
    ):
        assert secret not in raw
    assert "sec_acct_01" in raw and "3456" in raw
    assert verify_file(path).ok


def test_cli(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "audit.jsonl"
    build(path)
    assert audit_cli(["verify", str(path)]) == 0
    assert "OK" in capsys.readouterr().out
    recs = list(read_records(path))
    recs[1]["data"]["i"] = 99
    write(path, recs)
    assert audit_cli(["verify", str(path)]) == 1
    assert "第 2 条" in capsys.readouterr().out
