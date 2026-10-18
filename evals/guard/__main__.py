"""命令行：`.venv/Scripts/python -m evals.guard --candidates golden,deepseek,qwen --repeat 3`

候选名与主评测相同（`env` 用 `LLM_*`，其它名字 X 用 `EVAL_X_*`，见 `.env.example`）；
`golden` 是按期望作答的理想模型，用来验证评测本身。
结果写到 `var/evals/guard-<时间戳>/`：`summary.md`、`results.jsonl`。
"""

from __future__ import annotations

import argparse
import asyncio
import fnmatch
import sys
import time
from pathlib import Path

from evals.guard.cases import MESSAGE_CASES, REPLY_CASES, MessageCase, ReplyCase
from evals.guard.report import Summary, render_markdown, result_line, summarize
from evals.guard.run import TIMEOUT_SECONDS, LLMFactory, golden_llm, run_all
from evals.models import Candidate, CandidateError, load_candidate


def _parse(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="python -m evals.guard", description="S5a 辅助模型评测")
    p.add_argument("--candidates", default="golden", help="逗号分隔：golden / env / 自定义名")
    p.add_argument("--cases", default="*", help="用例编号，可用通配符（如 M*,R0*）")
    p.add_argument("--repeat", type=int, default=1)
    p.add_argument("--concurrency", type=int, default=6)
    p.add_argument("--timeout", type=float, default=TIMEOUT_SECONDS, help="每次调用超时秒数")
    p.add_argument("--out", default="var/evals")
    p.add_argument("--env-file", default=".env")
    return p.parse_args(argv)


def select(pattern: str) -> tuple[list[MessageCase], list[ReplyCase]]:
    pats = [x.strip() for x in pattern.split(",") if x.strip()]

    def ok(cid: str) -> bool:
        return any(fnmatch.fnmatchcase(cid, p) for p in pats)

    return [c for c in MESSAGE_CASES if ok(c.id)], [c for c in REPLY_CASES if ok(c.id)]


def _factory(name: str, env_file: Path) -> tuple[LLMFactory, Candidate | None, str]:
    if name == "golden":
        return golden_llm, None, "golden"
    cand = load_candidate(name, env_file)
    client = cand.client
    if client is None:
        raise CandidateError(f"候选 {name} 不是远程模型")
    return (lambda _case: client), cand, cand.model


async def main(argv: list[str] | None = None) -> int:
    args = _parse(argv)
    messages, replies = select(args.cases)
    if not messages and not replies:
        print("没有匹配的用例", file=sys.stderr)
        return 2
    names = [n.strip() for n in args.candidates.split(",") if n.strip()]
    try:
        loaded = [(n, *_factory(n, Path(args.env_file))) for n in names]
    except CandidateError as e:
        print(e, file=sys.stderr)
        return 2
    out = Path(args.out) / time.strftime("guard-%Y%m%d-%H%M%S")
    out.mkdir(parents=True, exist_ok=True)
    sums: list[Summary] = []
    lines: list[str] = []
    try:
        for name, make_llm, cand, model in loaded:
            print(f"候选 {name}（{model}）：{len(messages) + len(replies)} 条 × {args.repeat} 次")
            m_res, r_res = await run_all(
                name,
                make_llm,
                messages,
                replies,
                repeat=args.repeat,
                concurrency=args.concurrency,
                timeout=args.timeout,
                progress=lambda line: print(line, flush=True),
            )
            sums.append(
                summarize(name, model, m_res, r_res, cand.cost if cand is not None else None)
            )
            lines += [result_line(x) for x in m_res] + [result_line(x) for x in r_res]
    finally:
        for _, _, cand, _ in loaded:
            if cand is not None:
                await cand.aclose()
    (out / "summary.md").write_text(
        render_markdown(sums, repeat=args.repeat, m_count=len(messages), r_count=len(replies)),
        encoding="utf-8",
    )
    (out / "results.jsonl").write_text("".join(x + "\n" for x in lines), encoding="utf-8")
    for s in sums:
        print(f"{s.candidate}：消息分类 {s.m_correct}；回复校验 {s.r_correct}")
    print(f"报告：{out / 'summary.md'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
