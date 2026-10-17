"""审计校验工具：`python -m aurix_agent.audit verify <审计文件.jsonl> [--head <链头哈希>]`。

通过时退出码 0；发现问题时打印被篡改/缺失的那条记录的序号，退出码 1。
"""

from __future__ import annotations

import argparse
import sys

from aurix_agent.audit.log import verify_file


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m aurix_agent.audit", description="Aurix 审计校验"
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    v = sub.add_parser("verify", help="校验审计哈希链")
    v.add_argument("path")
    v.add_argument("--head", default=None, help="外部抄存的链头哈希（可选）")
    args = parser.parse_args(argv)

    result = verify_file(args.path, expected_head=args.head)
    if result.ok:
        print(f"OK：共 {result.checked} 条，哈希链完整")
        return 0
    print(f"FAILED：第 {result.bad_seq} 条 {result.problem}：{result.message}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
