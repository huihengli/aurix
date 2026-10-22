"""重放评测：把一次评测录下的大模型响应，原样喂给**当前代码**的编排与校验，重新评分。

用途：改了数字溯源、校验器、提示词之外的确定性代码后，不花钱、不受模型随机性影响，就能看出
同一批响应在新代码下的结果（S6 里每一处溯源误判都是这样定位与验证的）。限制：
- 重放的是录下的响应，新代码让对话走向不同分支时（例如首稿现在能通过、原来要重写），后面
  多出来或少掉的调用对不上——只适合看"同一批响应在新规则下会怎样"，不能代替真实重跑；
- 录到调用失败（超时、响应无法解析）的运行无法重放，计为跳过。
- 评测数据（`evals/bank.py`）改过之后，工具返回的数与录制时不同，录下的回复自然对不上：
  只在评测数据没变的前提下比较（S6 把转账类别对齐真实澜台后，旧录制里的"转账 2,700.00"
  在新数据里就成了 2,700.04）。

    python -m evals.replay var/evals/<时间戳>/results.jsonl [--issues]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections import Counter
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from aurix_agent.llm import LLMResponse, ToolCall
from aurix_agent.llm.fake import FakeLLM
from evals.cases import CASES
from evals.runner import run_case
from evals.scoring import CaseScore, score_case

BY_ID = {c.id: c for c in CASES}


def responses(turns: Iterable[Mapping[str, Any]]) -> list[LLMResponse]:
    out: list[LLMResponse] = []
    for t in turns:
        for r in t["llm"]:
            calls = [
                ToolCall(id=f"r{len(out)}_{j}", name=c["name"], arguments=c["arguments"])
                for j, c in enumerate(r["calls"])
            ]
            stop = "tool_use" if calls else "end_turn"
            out.append(LLMResponse(content=r["text"] or "", tool_calls=calls, stop_reason=stop))
    return out


def replayable(line: Mapping[str, Any]) -> bool:
    return line["case"] in BY_ID and not any(
        r.get("error") for t in line["turns"] for r in t["llm"]
    )


async def replay_line(line: Mapping[str, Any]) -> CaseScore:
    script = responses(line["turns"])
    run = await run_case(BY_ID[line["case"]], "replay", lambda _c: FakeLLM(script), turn_timeout=30)
    return score_case(run)


def grounding_issues(score: CaseScore) -> list[str]:
    out: list[str] = []
    for t in score.run.turns:
        for rec in t.audit:
            data = rec.get("data") or {}
            for key in ("grounding", "answer_grounding"):
                out += [str(x) for x in data.get(key, [])]
    return out


async def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m evals.replay", description=__doc__)
    p.add_argument("results", help="评测输出目录里的 results.jsonl")
    p.add_argument("--issues", action="store_true", help="逐条列出首稿没过溯源的数字")
    args = p.parse_args(argv)
    path = Path(args.results)
    if not path.is_file():
        print(f"找不到 {path}", file=sys.stderr)
        return 2
    lines = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]
    total: Counter[str] = Counter()
    passed: Counter[str] = Counter()
    skipped: Counter[str] = Counter()
    first_draft: Counter[str] = Counter()
    fallbacks: Counter[str] = Counter()
    was: Counter[str] = Counter()
    for line in lines:
        cand = str(line["candidate"])
        if not replayable(line):
            skipped[cand] += 1
            continue
        score = await replay_line(line)
        total[cand] += 1
        was[cand] += bool(line["passed"])
        passed[cand] += score.passed
        first_draft[cand] += sum(t.grounding_issues > 0 for t in score.turns)
        fallbacks[cand] += sum(t.fallback for t in score.turns)
        issues = grounding_issues(score)
        if not score.passed:
            fails = [f for t in score.turns for f in t.failures]
            print(f"未通过 {cand} {line['case']} 第 {line['repeat'] + 1} 次：{'；'.join(fails)}")
        if args.issues and issues:
            print(f"  溯源 {cand} {line['case']} 第 {line['repeat'] + 1} 次：{' / '.join(issues)}")
    print()
    for cand in sorted(set(total) | set(skipped)):
        print(
            f"{cand}：重放通过 {passed[cand]}/{total[cand]}（录制时 {was[cand]}/{total[cand]}），"
            f"首稿没过溯源 {first_draft[cand]} 轮，兜底 {fallbacks[cand]} 轮，"
            f"有调用失败无法重放 {skipped[cand]} 次"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
