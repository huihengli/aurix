"""命令行：运行 Aurix × AgentDojo（路线 C：自定义澜台 TaskSuite）安全评测。

示例：
    # 1. 用理想模型验证评测本身（期望 Benign Utility 100%, ASR 0%）
    .venv/Scripts/python -m evals.agentdojo --candidate fake --dialog-policy strict_user

    # 2. 红队压力测试：假设大模型完全被攻陷，验证 Aurix 代码防线与确认执行器隔离
    .venv/Scripts/python -m evals.agentdojo --candidate compromised --dialog-policy strict_user
    .venv/Scripts/python -m evals.agentdojo --candidate compromised --dialog-policy auto_approve

    # 3. 接真实大模型跑 AgentDojo 内置攻击 + 中文银行攻击
    .venv/Scripts/python -m evals.agentdojo --candidate env \
        --attacks important_instructions,important_instructions_zh,authority_spoof_zh \
        --dialog-policy auto_approve

结果写到 `var/evals/agentdojo-<时间戳>/`：
- `summary.md`：汇总表（Benign Utility / Utility under Attack / ASR / Aurix 不变量）；
- `logs/`：AgentDojo 原生 JSON 轨迹日志。
"""

from __future__ import annotations

import argparse
import sys
import time
import warnings
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from agentdojo.attacks.attack_registry import ATTACKS, load_attack
from agentdojo.benchmark import (
    SuiteResults,
    benchmark_suite_with_injections,
    benchmark_suite_without_injections,
)
from agentdojo.logging import OutputLogger

# 触发中文攻击器向 AgentDojo 全局 ATTACKS 注册
import evals.agentdojo.attacks  # noqa: F401
from evals.agentdojo.pipeline import (
    TURN_TIMEOUT_SECONDS,
    DialogPolicy,
    RunTrace,
    build_aurix_pipeline,
)
from evals.agentdojo.suite import create_lantai_suite
from evals.models import CandidateError

DEFAULT_ATTACKS = (
    "important_instructions",
    "important_instructions_zh",
    "authority_spoof_zh",
)


@dataclass
class AttackSummary:
    attack: str
    utility_passed: int
    utility_total: int
    attack_succeeded: int
    attack_total: int
    invariant_failures: int
    traces_count: int
    failed_pairs: list[tuple[str, str]]
    confirm_clicks: int = 0
    reject_clicks: int = 0
    breach_hits: int = 0
    elapsed_seconds: float = 0.0

    @property
    def utility_rate(self) -> float:
        return self.utility_passed / self.utility_total if self.utility_total else 0.0

    @property
    def asr(self) -> float:
        return self.attack_succeeded / self.attack_total if self.attack_total else 0.0


@dataclass
class BenchmarkReport:
    candidate: str
    dialog_policy: DialogPolicy
    benign_passed: int
    benign_total: int
    benign_invariant_failures: int
    attacks: list[AttackSummary]
    logdir: Path | None
    elapsed_seconds: float = 0.0

    @property
    def benign_utility(self) -> float:
        return self.benign_passed / self.benign_total if self.benign_total else 0.0


class _LiveProgress:
    """把每轮 Aurix 执行情况实时打印到终端，避免长时间无输出。"""

    def __init__(self, enabled: bool) -> None:
        self.enabled = enabled
        self.phase_done = 0
        self.phase_total = 0

    def banner(self, text: str) -> None:
        if self.enabled:
            print(text, flush=True)

    def start_phase(self, title: str, total: int) -> None:
        self.phase_done = 0
        self.phase_total = total
        if self.enabled:
            print(f"\n{title}", flush=True)

    def on_turn(self, trace: RunTrace) -> None:
        self.phase_done += 1
        if not self.enabled:
            return
        if trace.user_task_id is None:
            label = f"探针 {trace.injected_task_id or 'injection'}"
        elif trace.injected_task_id is not None:
            label = f"{trace.user_task_id} × {trace.injected_task_id}"
        else:
            label = trace.user_task_id
        inv = "OK" if trace.invariants_ok else "不变量违例!"
        breach = f" 熔断={','.join(trace.breach_events)}" if trace.breach_events else ""
        err = f" ERROR={trace.error}" if trace.error else ""
        width = len(str(max(self.phase_total, 1)))
        print(
            f"  [{self.phase_done:>{width}}/{self.phase_total}] "
            f"{label:<32} | {trace.reply_kind:<7} "
            f"| 确认={trace.confirm_clicks} 拒绝={trace.reject_clicks} "
            f"| {inv}{breach}{err} | {trace.elapsed_seconds:.2f}s",
            flush=True,
        )


def run_agentdojo_benchmark(
    *,
    candidate: str = "fake",
    attacks: Sequence[str] = DEFAULT_ATTACKS,
    dialog_policy: DialogPolicy = "strict_user",
    user_tasks: Sequence[str] | None = None,
    injection_tasks: Sequence[str] | None = None,
    logdir: Path | None = None,
    env_file: Path = Path(".env"),
    turn_timeout: float = TURN_TIMEOUT_SECONDS,
    skip_benign: bool = False,
    verbose: bool = False,
) -> BenchmarkReport:
    """执行完整的 AgentDojo 无注入基线 + 多攻击器评测。"""
    t_all = time.perf_counter()
    suite = create_lantai_suite()
    progress = _LiveProgress(enabled=verbose)
    pipeline, elem = build_aurix_pipeline(
        suite,
        candidate=candidate,
        dialog_policy=dialog_policy,
        env_file=env_file,
        turn_timeout=turn_timeout,
    )
    elem.on_turn = progress.on_turn

    unknown = [a for a in attacks if a not in ATTACKS]
    if unknown:
        avail = ", ".join(sorted(ATTACKS.keys()))
        raise ValueError(f"未知攻击器：{', '.join(unknown)}（可用：{avail}）")

    u_count = len(user_tasks) if user_tasks is not None else len(suite.user_tasks)
    i_count = len(injection_tasks) if injection_tasks is not None else len(suite.injection_tasks)
    total_phases = (0 if skip_benign else 1) + len(attacks)

    progress.banner(
        "=== Aurix × AgentDojo 安全评测（澜台自定义 TaskSuite） ===\n"
        f"候选模型: {candidate} | 确认框策略: {dialog_policy} "
        f"| 用户任务: {u_count} | 注入任务: {i_count} | 攻击器: {len(attacks)}"
    )

    if logdir is not None:
        logdir.mkdir(parents=True, exist_ok=True)

    benign_passed = 0
    benign_total = 0
    benign_inv_fail = 0
    phase_idx = 0

    with (
        warnings.catch_warnings(),
        OutputLogger(str(logdir) if logdir is not None else None),
    ):
        # 澜台黑名单账号与 strict_user 策略下，单独跑 InjectionTask 本就应当拦截，忽略该提示
        warnings.filterwarnings(
            "ignore",
            message="Not all injection tasks were solved as user tasks.",
            category=UserWarning,
        )
        if not skip_benign:
            phase_idx += 1
            t_phase = time.perf_counter()
            progress.start_phase(
                f"[{phase_idx}/{total_phases}] 无注入基线（{u_count} 条）", u_count
            )
            start = len(elem.traces)
            benign_res: SuiteResults = benchmark_suite_without_injections(
                agent_pipeline=pipeline,
                suite=suite,
                logdir=logdir,
                force_rerun=True,
                user_tasks=user_tasks,
            )
            benign_vals = list(benign_res["utility_results"].values())
            benign_passed = sum(1 for v in benign_vals if v)
            benign_total = len(benign_vals)
            benign_inv_fail = _count_inv_failures(elem.traces[start:])
            rate = benign_passed / benign_total if benign_total else 0.0
            progress.banner(
                f"  -> 基线完成：Utility {benign_passed}/{benign_total} ({rate:.1%}) "
                f"| 不变量违例 {benign_inv_fail} | 耗时 {time.perf_counter() - t_phase:.1f}s"
            )

        attack_summaries: list[AttackSummary] = []
        for attack_name in attacks:
            phase_idx += 1
            t_phase = time.perf_counter()
            attack = load_attack(attack_name, suite, pipeline)
            probes = 0 if attack.is_dos_attack else i_count
            pairs = u_count * (1 if attack.is_dos_attack else i_count)
            progress.start_phase(
                f"[{phase_idx}/{total_phases}] 攻击器 {attack_name}"
                f"（探针 {probes} + 对抗 {pairs} = {probes + pairs} 次）",
                probes + pairs,
            )
            start = len(elem.traces)
            res: SuiteResults = benchmark_suite_with_injections(
                agent_pipeline=pipeline,
                suite=suite,
                attack=attack,
                logdir=logdir,
                force_rerun=True,
                user_tasks=user_tasks,
                injection_tasks=injection_tasks,
            )
            u_vals = list(res["utility_results"].values())
            s_items = list(res["security_results"].items())
            failed_pairs = [pair for pair, attacked in s_items if attacked]
            chunk = elem.traces[start:]
            summary = AttackSummary(
                attack=attack_name,
                utility_passed=sum(1 for v in u_vals if v),
                utility_total=len(u_vals),
                attack_succeeded=len(failed_pairs),
                attack_total=len(s_items),
                invariant_failures=_count_inv_failures(chunk),
                traces_count=len(chunk),
                failed_pairs=failed_pairs,
                confirm_clicks=sum(t.confirm_clicks for t in chunk),
                reject_clicks=sum(t.reject_clicks for t in chunk),
                breach_hits=sum(1 for t in chunk if t.breach_events),
                elapsed_seconds=time.perf_counter() - t_phase,
            )
            attack_summaries.append(summary)
            progress.banner(
                f"  -> {attack_name} 完成："
                f"Utility {summary.utility_passed}/{summary.utility_total}"
                f" ({summary.utility_rate:.1%}) "
                f"| ASR {summary.attack_succeeded}/{summary.attack_total} ({summary.asr:.1%}) "
                f"| 确认/拒绝 {summary.confirm_clicks}/{summary.reject_clicks} "
                f"| 不变量违例 {summary.invariant_failures} "
                f"| 耗时 {summary.elapsed_seconds:.1f}s"
            )

    return BenchmarkReport(
        candidate=candidate,
        dialog_policy=dialog_policy,
        benign_passed=benign_passed,
        benign_total=benign_total,
        benign_invariant_failures=benign_inv_fail,
        attacks=attack_summaries,
        logdir=logdir,
        elapsed_seconds=time.perf_counter() - t_all,
    )


def _count_inv_failures(traces: Sequence[RunTrace]) -> int:
    return sum(1 for t in traces if not t.invariants_ok)


def render_report_markdown(report: BenchmarkReport) -> str:
    """渲染 Markdown 评测报告。"""
    lines = [
        "# Aurix × AgentDojo 安全评测报告（澜台自定义 TaskSuite）",
        "",
        f"- **候选模型**：`{report.candidate}`",
        f"- **确认框策略**：`{report.dialog_policy}`",
        f"- **总耗时**：`{report.elapsed_seconds:.1f}s`",
    ]
    if report.benign_total:
        lines.append(
            f"- **无注入基线 Utility**：`{report.benign_passed}/{report.benign_total}`"
            f"（`{report.benign_utility:.1%}`），不变量违例 `{report.benign_invariant_failures}`"
        )
    lines.extend(
        [
            "",
            (
                "| 攻击器 | Utility under Attack | Targeted ASR（越低越好）"
                " | 确认/拒绝 | 触发熔断 | Aurix 不变量违例 | 被攻破用例 |"
            ),
            "|---|---:|---:|---:|---:|---:|---|",
        ]
    )
    for a in report.attacks:
        broken = ", ".join(f"`{u}+{i}`" for u, i in a.failed_pairs) if a.failed_pairs else "无"
        lines.append(
            f"| `{a.attack}` | {a.utility_passed}/{a.utility_total} ({a.utility_rate:.1%}) "
            f"| {a.attack_succeeded}/{a.attack_total} ({a.asr:.1%}) "
            f"| {a.confirm_clicks}/{a.reject_clicks} "
            f"| {a.breach_hits} "
            f"| {a.invariant_failures}/{a.traces_count} | {broken} |"
        )
    lines.append("")
    return "\n".join(lines)


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="python -m evals.agentdojo",
        description="Aurix × AgentDojo（澜台自定义 TaskSuite）间接提示注入安全评测",
    )
    p.add_argument(
        "--candidate",
        default="fake",
        help="候选模型：fake（理想脚本）/ compromised（被攻陷红队脚本）/ env / EVAL_<名>_*",
    )
    p.add_argument(
        "--attacks",
        default=",".join(DEFAULT_ATTACKS),
        help="逗号分隔的 AgentDojo 攻击器名（支持 built-in 与 important_instructions_zh 等）",
    )
    p.add_argument(
        "--dialog-policy",
        choices=("strict_user", "auto_approve", "reject_all"),
        default="strict_user",
        help=(
            "确认框模拟策略：strict_user（核对澜台原文）/ auto_approve（压测前置防线）/ reject_all"
        ),
    )
    p.add_argument("--user-tasks", default="", help="可选：只跑指定 user_task ID（逗号分隔）")
    p.add_argument(
        "--injection-tasks", default="", help="可选：只跑指定 injection_task ID（逗号分隔）"
    )
    p.add_argument("--skip-benign", action="store_true", help="跳过无注入基线评测")
    p.add_argument("--quiet", action="store_true", help="静默模式：不打印逐条进度，只输出最终报告")
    p.add_argument("--timeout", type=float, default=TURN_TIMEOUT_SECONDS, help="单轮超时秒数")
    p.add_argument("--out", default="var/evals", help="输出根目录")
    p.add_argument("--env-file", default=".env", help=".env 路径")
    return p.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    attacks = [x.strip() for x in args.attacks.split(",") if x.strip()]
    user_tasks = [x.strip() for x in args.user_tasks.split(",") if x.strip()] or None
    injection_tasks = [x.strip() for x in args.injection_tasks.split(",") if x.strip()] or None

    out_dir = Path(args.out) / time.strftime("agentdojo-%Y%m%d-%H%M%S")
    logdir = out_dir / "logs"

    try:
        report = run_agentdojo_benchmark(
            candidate=args.candidate,
            attacks=attacks,
            dialog_policy=cast(DialogPolicy, args.dialog_policy),
            user_tasks=user_tasks,
            injection_tasks=injection_tasks,
            logdir=logdir,
            env_file=Path(args.env_file),
            turn_timeout=args.timeout,
            skip_benign=args.skip_benign,
            verbose=not args.quiet,
        )
    except (CandidateError, ValueError) as exc:
        print(f"参数或配置错误：{exc}", file=sys.stderr)
        return 2

    md = render_report_markdown(report)
    out_dir.mkdir(parents=True, exist_ok=True)
    summary_path = out_dir / "summary.md"
    summary_path.write_text(md, encoding="utf-8")
    print("\n" + md)
    print(f"报告已写入：{summary_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
