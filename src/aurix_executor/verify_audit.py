"""执行器审计校验。

    python -m aurix_executor.verify_audit <执行器审计.jsonl> [--runtime <运行时审计.jsonl>]
        [--key-id <记下的公钥指纹>]... [--checkpoint <记下的检查点哈希>]...

校验哈希链、每个检查点的 Ed25519 签名、以及（给了运行时审计时）每条见证。
`--key-id` / `--checkpoint` 是外部锚定：用户在授权接入页、计划结果或审计回放页记下的值，
可以发现整段替换与截尾。通过退出码 0，否则 1。
运行时审计链本身请另用 `python -m aurix_agent.audit verify` 校验。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from aurix_executor.audit import read_records, verify_audit


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m aurix_executor.verify_audit")
    parser.add_argument("path")
    parser.add_argument("--runtime", default=None, help="运行时审计文件，用来核对见证")
    parser.add_argument("--key-id", action="append", default=[], help="记下的公钥指纹（可多次）")
    parser.add_argument(
        "--checkpoint", action="append", default=[], help="记下的检查点哈希（可多次）"
    )
    args = parser.parse_args(argv)
    records = list(read_records(Path(args.path)))
    runtime = list(read_records(Path(args.runtime))) if args.runtime else None
    r = verify_audit(
        records, runtime, expected_key_ids=args.key_id, expected_checkpoints=args.checkpoint
    )
    print(
        f"共 {r.total} 条；签名覆盖到第 {r.last_signed_seq} 条（未签名的尾部 {r.unsigned_tail} 条）"
    )
    print(f"公钥指纹（按段）：{', '.join(r.key_ids) or '无'}")
    if runtime is not None:
        print(f"见证 {r.witnesses} 次；运行时审计已核对到第 {r.runtime_verified_upto} 条")
    if r.chain_bad_seq is not None:
        print(f"FAILED：哈希链在第 {r.chain_bad_seq} 条断开")
    for p in r.problems:
        print(f"FAILED：{p}")
    if r.ok:
        print("OK")
    return 0 if r.ok else 1


if __name__ == "__main__":
    sys.exit(main())
