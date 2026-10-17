"""人工处理工单的运维命令（只在运行时所在机器上运行，不提供任何 HTTP 接口）：

    python -m aurix_agent.handoff list [--all]
    python -m aurix_agent.handoff show <工单号>
    python -m aurix_agent.handoff resolve <工单号> --operator <处理人> --note <核实情况>

- `show` 附上该工单 trace 的运行时审计记录（已脱敏），便于核实发生了什么；
- `resolve` 处理锁定工单：用户之后在澜台重新签发授权即可解锁，免去 30 分钟冷却
  （执行器已锁住旧授权，重新授权是必需的）；处理反诈工单：立即解除该用户的反诈挂起。
  处理人与核实情况必填，写进工单记录；运行时在解锁生效时另写审计。

大模型和对话里都没有处理工单的入口。
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable
from pathlib import Path

from aurix_agent.audit import read_records
from aurix_agent.policy.user_guard import GuardError, TicketKind, TicketStatus, UserGuardStore
from aurix_common.clock import SystemClock
from aurix_common.config import RuntimeSettings

Out = Callable[[str], None]


def _store(data_dir: Path) -> UserGuardStore:
    # 运维命令不连澜台：处理时间按本机时间（换算到银行时区）记录，只作记录用；
    # 冷却是否已满由运行时按银行时钟判断，不看这里
    return UserGuardStore(data_dir / "guard.sqlite3", SystemClock(RuntimeSettings().bank_tz))


def run(argv: list[str], *, data_dir: Path | None = None, out: Out = print) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m aurix_agent.handoff", description="人工处理工单"
    )
    parser.add_argument("--data-dir", default=None, help="运行时数据目录（默认取 DATA_DIR）")
    sub = parser.add_subparsers(dest="cmd", required=True)
    ls = sub.add_parser("list", help="列出工单")
    ls.add_argument("--all", action="store_true", help="包括已处理的")
    show = sub.add_parser("show", help="查看工单与审计记录")
    show.add_argument("ticket")
    res = sub.add_parser("resolve", help="处理工单")
    res.add_argument("ticket")
    res.add_argument("--operator", required=True)
    res.add_argument("--note", required=True)
    args = parser.parse_args(argv)

    root = data_dir or Path(args.data_dir or RuntimeSettings().data_dir)
    store = _store(root)
    try:
        if args.cmd == "list":
            tickets = store.tickets(status=None if args.all else TicketStatus.OPEN)
            for item in tickets:
                out(
                    f"{item.ticket}  {item.kind.value:<16} {item.status.value:<8} "
                    f"{item.user_id}  {item.created_at}"
                )
            out(f"共 {len(tickets)} 张")
            return 0
        if args.cmd == "show":
            found = store.ticket(args.ticket)
            if found is None:
                out("工单不存在")
                return 1
            out(json.dumps(found.view(), ensure_ascii=False, indent=2))
            audit = root / "audit.jsonl"
            if found.trace_id and audit.exists():
                for rec in read_records(audit):
                    if rec.get("trace_id") == found.trace_id:
                        data = json.dumps(rec["data"], ensure_ascii=False)
                        out(f"[{rec['seq']}] {rec['event']}: {data}")
            return 0
        try:
            done = store.resolve(args.ticket, operator=args.operator, note=args.note)
        except GuardError as e:
            out(f"处理失败：{e}")
            return 1
        out(f"已处理 {done.ticket}（{done.kind.value}）")
        if done.kind is TicketKind.BREAKER_LOCKED:
            out("用户在澜台重新签发助手授权并重新接入后即解锁（免 30 分钟冷却）。")
        return 0
    finally:
        store.close()


def main() -> int:
    return run(sys.argv[1:])


if __name__ == "__main__":
    sys.exit(main())
