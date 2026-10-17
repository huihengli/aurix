"""审计三层防护的前两层：执行器 Ed25519 签名检查点、执行器见证运行时审计链头。"""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
from typing import Any

from aurix_agent.audit import AuditLog as RuntimeAuditLog
from aurix_agent.audit import record_hash, verify_records
from aurix_agent.audit.witness import AuditWitness
from aurix_common.clock import FixedClock
from aurix_executor.audit import (
    GENESIS,
    AuditLog,
    CheckpointSigner,
    _digest,
    read_records,
    verify_audit,
)
from aurix_executor.verify_audit import main as verify_main
from executor_harness import T0, harness


def _log(path: Path | None = None, every: int = 5) -> AuditLog:
    return AuditLog(FixedClock(T0), path, signer=CheckpointSigner(), checkpoint_every=every)


def _rechain(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """攻击者没有私钥，但会把改过的记录之后的哈希链全部重算。"""
    out, prev = [], GENESIS
    for rec in records:
        body = {k: rec[k] for k in ("seq", "ts", "event", "fields")}
        body["prev"] = prev
        rec = {**body, "hash": _digest(prev, body)}
        out.append(rec)
        prev = rec["hash"]
    return out


# ---------------- 第一层：签名检查点 ----------------


def test_periodic_and_on_demand_checkpoints_verify() -> None:
    log = _log(every=5)
    for i in range(12):
        log.append("exec_call", n=i)
    log.checkpoint("shutdown")
    assert log.records[0]["event"] == "audit_key"
    cps = log.events("checkpoint")
    assert [c["fields"]["reason"] for c in cps] == ["periodic", "periodic", "shutdown"]
    report = verify_audit(log.records)
    assert report.ok, report.problems
    assert report.unsigned_tail == 1  # 只剩最后那条检查点本身
    assert report.key_ids == [log.key_id]
    assert log.checkpoint("again") is None  # 没有新记录不重复签


def test_rewrite_with_recomputed_hashes_is_caught_by_signature() -> None:
    log = _log(every=5)
    for i in range(10):
        log.append("outcome", status="CANCELLED", n=i)
    log.checkpoint("shutdown")
    forged = copy.deepcopy(log.records)
    forged[3]["fields"]["status"] = "EXECUTED"  # 把"用户拒绝"改成"已执行"
    forged = _rechain(forged)
    report = verify_audit(forged)
    assert report.chain_bad_seq is None  # 光看哈希链发现不了
    assert not report.ok and any("对不上" in p for p in report.problems)
    # 再把检查点的 upto_hash 也改成新值：签名就不对了
    for rec in forged:
        if rec["event"] == "checkpoint":
            rec["fields"]["upto_hash"] = forged[rec["fields"]["upto_seq"] - 1]["hash"]
    report = verify_audit(_rechain(forged))
    assert any("签名无效" in p for p in report.problems)


def test_checkpoint_signed_by_other_key_rejected() -> None:
    log = _log(every=3)
    for i in range(3):
        log.append("x", n=i)
    forged = copy.deepcopy(log.records)
    other = CheckpointSigner()
    cp = next(r for r in forged if r["event"] == "checkpoint")
    cp["fields"]["key_id"] = other.key_id
    cp["fields"]["sig"] = other.sign(cp["fields"]["upto_seq"], cp["fields"]["upto_hash"])
    report = verify_audit(_rechain(forged))
    assert any("不是本段的公钥" in p for p in report.problems)


def test_whole_file_replacement_needs_external_anchor() -> None:
    """边界：整段换成攻击者自己的密钥重造，文件内部自洽——只有核对公钥指纹才能发现（第三层）。"""
    real = _log(every=100)
    real.append("outcome", status="CANCELLED")
    real.checkpoint("shutdown")
    fake = _log(every=100)
    fake.append("outcome", status="EXECUTED")
    fake.checkpoint("shutdown")
    report = verify_audit(fake.records)
    assert report.ok
    assert report.key_ids != [real.key_id]  # 与用户授权时记下的指纹不同


def test_restart_starts_new_signed_segment(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    first = _log(path, every=100)
    first.append("outcome", status="EXECUTED")
    first.checkpoint("shutdown")
    second = _log(path, every=100)  # 重启：私钥丢失，换新密钥开新的一段
    second.append("outcome", status="CANCELLED")
    second.checkpoint("shutdown")
    report = verify_audit(list(read_records(path)))
    assert report.ok, report.problems
    assert report.key_ids == [first.key_id, second.key_id]
    assert report.last_signed_seq == report.total - 1


def test_digest_fields_survive_redaction() -> None:
    log = _log()
    tricky = "ab13800000001cd" + "e" * 49  # 十六进制里恰好有一段像手机号
    log.append("dialog_shown", content_hash=tricky, payload_hash=tricky, phone="13800000001")
    rec = log.records[-1]["fields"]
    assert rec["content_hash"] == tricky and rec["payload_hash"] == tricky
    assert rec["phone"] != "13800000001"
    assert verify_audit(log.records).ok


def test_verify_cli(tmp_path: Path) -> None:
    path = tmp_path / "a.jsonl"
    log = _log(path, every=2)
    for i in range(4):
        log.append("x", n=i)
    log.checkpoint("shutdown")
    assert verify_main([str(path)]) == 0
    lines = path.read_text(encoding="utf-8").splitlines()
    rec = json.loads(lines[2])
    rec["fields"]["n"] = 99
    lines[2] = json.dumps(rec, ensure_ascii=False)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert verify_main([str(path)]) == 1


# ---------------- 第二层：见证运行时审计 ----------------


def _runtime_rechain(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out, prev = [], "0" * 64
    for rec in records:
        rec = {k: v for k, v in rec.items() if k != "hash"}
        rec["prev"] = prev
        rec["hash"] = record_hash(rec)
        out.append(rec)
        prev = rec["hash"]
    return out


async def test_witnessed_runtime_history_cannot_be_rewritten() -> None:
    async with harness() as h:
        rt = RuntimeAuditLog(h.clock)
        witness = AuditWitness(rt, h.confirm, every=3)
        for i in range(2):
            rt.append("tool_call", {"tool": "get_balance", "n": i})
        assert not await witness.maybe_witness()  # 不到 3 条不报
        rt.append("confirmation", {"status": "CANCELLED"})
        assert await witness.maybe_witness() and witness.last_witnessed == 3
        rt.append("reply", {"text": "已取消"})
        assert await witness.witness_now() and witness.last_witnessed == 4

        exe = h.executor.audit.records
        w = [r for r in exe if r["event"] == "witness"]
        assert [r["fields"]["seq"] for r in w] == [3, 4]
        assert w[0]["fields"]["grant_id"] == "grt_test01"
        report = verify_audit(exe, rt.records())
        assert report.ok, report.problems
        assert report.runtime_verified_upto == 4

        # 运行时被攻破：把"用户拒绝"改成"已执行"，并重算整条链——运行时自己的校验发现不了
        forged = rt.records()
        forged[2]["data"]["status"] = "EXECUTED"
        forged = _runtime_rechain(forged)
        assert verify_records(forged).ok
        report = verify_audit(exe, forged)
        assert any("见证之后被改写" in p for p in report.problems)

        # 截掉已被见证的尾部
        report = verify_audit(exe, rt.records()[:2])
        assert any("被截断或删除" in p for p in report.problems)


async def test_witness_requires_runtime_key_and_valid_head() -> None:
    async with harness() as h:
        body = {"source": "runtime", "seq": 1, "head": hashlib.sha256(b"x").hexdigest()}
        assert (await h.executor_http.post("/audit/witness", json=body)).status_code == 401
        cred = h.credentials.current()
        assert cred is not None
        auth = {"Authorization": f"Bearer {cred.executor_key.get_secret_value()}"}
        bad = {**body, "head": "not-a-hash"}
        r = await h.executor_http.post("/audit/witness", json=bad, headers=auth)
        assert r.status_code == 422
        r = await h.executor_http.post("/audit/witness", json=body, headers=auth)
        assert r.status_code == 200 and r.json()["key_id"] == h.executor.audit.key_id


async def test_authorize_reports_audit_key_fingerprint() -> None:
    async with harness(authorize=False) as h:
        body = await h.authorize()
        first = h.executor.audit.records[0]
        assert first["event"] == "audit_key"
        assert body["audit_key_id"] == first["fields"]["key_id"] == h.executor.audit.key_id


# ---------------- 第三层：外部锚定 ----------------


async def test_witness_receipt_carries_external_anchor() -> None:
    """见证回执带回公钥指纹与检查点哈希，运行时保存下来展示给用户记下。"""
    async with harness() as h:
        rt = RuntimeAuditLog(h.clock)
        witness = AuditWitness(rt, h.confirm, every=1)
        rt.append("reply", {"text": "好的"})
        assert await witness.witness_now()
        anchor = witness.anchor()
        assert anchor["executor_key_id"] == h.executor.audit.key_id
        cps = h.executor.audit.events("checkpoint")
        assert anchor["checkpoint_hash"] == cps[-1]["hash"]
        assert anchor["checkpoint_seq"] == cps[-1]["seq"]
        report = verify_audit(
            h.executor.audit.records,
            expected_key_ids=[str(anchor["executor_key_id"])],
            expected_checkpoints=[str(anchor["checkpoint_hash"])],
        )
        assert report.ok, report.problems


def test_whole_audit_replaced_with_new_key_is_caught_by_fingerprint() -> None:
    """攻击者用自己的新密钥把执行器审计整段重造：签名都对，但和用户记下的指纹对不上。"""
    real = _log(every=3)
    for i in range(4):
        real.append("exec_call", n=i)
    real.checkpoint("witness")
    noted_key = str(real.key_id)

    forged = _log(every=3)  # 新的密钥对
    for i in range(4):
        forged.append("exec_call", n=i, forged=True)
    forged.checkpoint("witness")
    assert verify_audit(forged.records).ok  # 不对照外部锚点时完全看不出来
    report = verify_audit(forged.records, expected_key_ids=[noted_key])
    assert not report.ok and any("整段替换" in p for p in report.problems)


def test_truncated_audit_is_caught_by_noted_checkpoint(tmp_path: Path) -> None:
    """截掉最后一个检查点：剩下的部分自洽，但记下的检查点哈希在文件里找不到。"""
    log = _log(tmp_path / "exec.jsonl", every=100)
    for i in range(3):
        log.append("exec_call", n=i)
    first = log.checkpoint("witness")
    log.append("exec_call", n=3)
    last = log.checkpoint("witness")
    assert first is not None and last is not None
    records = list(read_records(tmp_path / "exec.jsonl"))
    truncated = [r for r in records if r["seq"] < last["seq"]]
    assert verify_audit(truncated).ok
    report = verify_audit(truncated, expected_checkpoints=[last["hash"]])
    assert not report.ok and any("截断" in p for p in report.problems)
    assert verify_audit(truncated, expected_checkpoints=[first["hash"]]).ok

    path = tmp_path / "truncated.jsonl"
    path.write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in truncated), encoding="utf-8"
    )
    assert verify_main([str(path), "--checkpoint", last["hash"]]) == 1
    assert verify_main([str(path), "--key-id", str(log.key_id)]) == 0
