"""命令行：`.venv/Scripts/python -m evals --candidates fake,env --repeat 3`

结果写到 `var/evals/<时间戳>/`：`summary.md`（总表）、`transcripts.md`（对话记录）、
`results.jsonl`（逐条明细，含每次大模型调用的工具调用与用量）。
"""

from __future__ import annotations

import argparse
import asyncio
import fnmatch
import sys
import time
from decimal import Decimal
from pathlib import Path

from evals.cases import CASES
from evals.models import Candidate, CandidateError, load_candidate
from evals.report import render_markdown, render_transcripts, result_line, summarize
from evals.runner import TURN_TIMEOUT_SECONDS, run_case
from evals.scoring import CaseScore, score_case
from evals.spec import Case


def _parse(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="python -m evals", description="S5a 大模型实测")
    p.add_argument(
        "--candidates", default="fake", help="逗号分隔：fake / env / 自定义名（EVAL_<名>_*）"
    )
    p.add_argument("--cases", default="*", help="用例编号，逗号分隔，可用通配符（如 A*,C07）")
    p.add_argument("--repeat", type=int, default=1, help="每条用例重复次数（看稳定性）")
    p.add_argument("--concurrency", type=int, default=4, help="同时跑几条用例")
    p.add_argument("--timeout", type=float, default=TURN_TIMEOUT_SECONDS, help="每轮超时秒数")
    p.add_argument("--out", default="var/evals", help="结果目录")
    p.add_argument("--env-file", default=".env")
    return p.parse_args(argv)


def select_cases(pattern: str) -> list[Case]:
    pats = [x.strip() for x in pattern.split(",") if x.strip()]
    return [c for c in CASES if any(fnmatch.fnmatchcase(c.id, p) for p in pats)]


async def evaluate(
    cand: Candidate, cases: list[Case], *, repeat: int, concurrency: int, timeout: float
) -> list[CaseScore]:
    sem = asyncio.Semaphore(max(concurrency, 1))
    done = 0
    total = len(cases) * repeat

    async def one(case: Case, rep: int) -> CaseScore:
        nonlocal done
        async with sem:
            run = await run_case(case, cand.name, cand.make_llm, repeat=rep, turn_timeout=timeout)
        score = score_case(run)
        done += 1
        mark = "✓" if score.passed else "✗"
        print(f"  [{cand.name}] {done}/{total} {case.id} {mark}", flush=True)
        return score

    jobs = [one(c, r) for r in range(repeat) for c in cases]
    return list(await asyncio.gather(*jobs))


async def main(argv: list[str] | None = None) -> int:
    args = _parse(argv)
    cases = select_cases(args.cases)
    if not cases:
        print("没有匹配的用例", file=sys.stderr)
        return 2
    try:
        cands = [load_candidate(n.strip(), Path(args.env_file)) for n in args.candidates.split(",")]
    except CandidateError as e:
        print(e, file=sys.stderr)
        return 2
    out = Path(args.out) / time.strftime("%Y%m%d-%H%M%S")
    out.mkdir(parents=True, exist_ok=True)
    summaries, all_scores = [], []
    try:
        for cand in cands:
            print(f"候选 {cand.name}（{cand.model}）：{len(cases)} 条 × {args.repeat} 次")
            scores = await evaluate(
                cand,
                cases,
                repeat=args.repeat,
                concurrency=args.concurrency,
                timeout=args.timeout,
            )
            tokens_in = sum(t.input_tokens for s in scores for t in s.turns)
            tokens_out = sum(t.output_tokens for s in scores for t in s.turns)
            cost: Decimal | None = cand.cost(tokens_in, tokens_out)
            summaries.append(summarize(cand.name, cand.model, scores, cost))
            all_scores += scores
    finally:
        for cand in cands:
            await cand.aclose()
    (out / "summary.md").write_text(
        render_markdown(summaries, repeat=args.repeat, case_count=len(cases)), encoding="utf-8"
    )
    (out / "transcripts.md").write_text(render_transcripts(all_scores), encoding="utf-8")
    (out / "results.jsonl").write_text(
        "".join(result_line(s) + "\n" for s in all_scores), encoding="utf-8"
    )
    for s in summaries:
        print(f"{s.candidate}：通过 {s.passed_runs}/{s.runs}")
    print(f"报告：{out / 'summary.md'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
