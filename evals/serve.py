"""用某个候选模型启动运行时：`.venv/Scripts/python -m evals.serve KIMI`

S5 对真实澜台的端到端测试要轮流换模型。这里把 `.env` 里的 `EVAL_<名>_*` 映射成运行时读取的
`LLM_*` 环境变量，再按 `python -m aurix_agent` 的方式启动，不用改 `.env`，密钥也不必出现在终端里。
运行时代码不变：它照常从环境变量 / `.env` 读取 `LLM_*`（环境变量优先）。
"""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping
from pathlib import Path

from evals.models import CandidateError, read_env

# EVAL_<名>_<键> → LLM_<键>；前三个必填，其余可选
REQUIRED = ("BASE_URL", "API_KEY", "MODEL")
OPTIONAL = ("STRICT_TOOLS", "TIMEOUT_SECONDS")


def llm_env(name: str, env: Mapping[str, str]) -> dict[str, str]:
    """候选模型 `name` 对应的 `LLM_*` 环境变量。缺必填项时报出缺哪个（不含任何值）。"""
    prefix = f"EVAL_{name.upper()}_"
    missing = [prefix + k for k in REQUIRED if not env.get(prefix + k, "").strip()]
    if missing:
        raise CandidateError(f"候选模型 {name} 缺少配置：{', '.join(missing)}")
    out = {f"LLM_{k}": env[prefix + k].strip() for k in REQUIRED}
    # 没写的可选项也要覆盖掉 .env 里的 LLM_*，否则会混用上一个模型的设置
    out["LLM_STRICT_TOOLS"] = env.get(prefix + "STRICT_TOOLS", "").strip() or "true"
    out["LLM_TIMEOUT_SECONDS"] = env.get(prefix + "TIMEOUT_SECONDS", "").strip() or "60"
    return out


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1 or args[0].startswith("-"):
        print(
            "用法：python -m evals.serve <候选模型名>（对应 .env 里的 EVAL_<名>_*）",
            file=sys.stderr,
        )
        return 2
    try:
        mapped = llm_env(args[0], read_env(Path(".env")))
    except CandidateError as e:
        print(e, file=sys.stderr)
        return 2
    os.environ.update(mapped)
    print(
        f"用 {args[0].upper()} 启动运行时：模型 {mapped['LLM_MODEL']}，"
        f"严格模式 {mapped['LLM_STRICT_TOOLS']}，超时 {mapped['LLM_TIMEOUT_SECONDS']} 秒",
        flush=True,
    )
    from aurix_agent.__main__ import main as run_runtime

    run_runtime()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
