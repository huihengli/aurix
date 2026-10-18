"""候选模型的配置。

- `fake`：理想模型（每条用例的 golden 脚本），用来验证评测本身；
- `env`：运行时正在用的 `LLM_BASE_URL` / `LLM_API_KEY` / `LLM_MODEL`；
- 其它名字 `X`：从环境变量或 `.env` 读取 `EVAL_X_BASE_URL`、`EVAL_X_API_KEY`、`EVAL_X_MODEL`，
  可选 `EVAL_X_STRICT_TOOLS`（默认 true）、`EVAL_X_PRICE_IN` / `EVAL_X_PRICE_OUT`
  （每百万 token 的价格，元；不填则不算成本）。

密钥只交给客户端放进请求头，不进入报告、日志或异常信息。
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path

from dotenv import dotenv_values

from aurix_agent.llm import FakeLLM, LLMClient, OpenAICompatClient
from evals.cases import golden_script
from evals.spec import Case


class CandidateError(ValueError):
    """候选模型配置缺项或有误（信息里不含密钥）。"""


@dataclass
class Candidate:
    name: str
    make_llm: Callable[[Case], LLMClient]
    model: str = ""
    price_in: Decimal | None = None
    price_out: Decimal | None = None
    # 远程候选的客户端（辅助模型评测 `evals.guard` 直接用它，不经 make_llm）
    client: OpenAICompatClient | None = None
    _clients: list[OpenAICompatClient] = field(default_factory=list, repr=False)

    def cost(self, input_tokens: int, output_tokens: int) -> Decimal | None:
        if self.price_in is None or self.price_out is None:
            return None
        return (self.price_in * input_tokens + self.price_out * output_tokens) / 1_000_000

    async def aclose(self) -> None:
        for c in self._clients:
            await c.aclose()


def read_env(env_file: Path) -> dict[str, str]:
    """.env 与环境变量合并（环境变量优先，与运行时配置一致）。"""
    values = {k: v for k, v in dotenv_values(env_file).items() if v is not None}
    values.update(os.environ)  # 环境变量优先，与运行时配置一致
    return values


def _price(env: Mapping[str, str], key: str) -> Decimal | None:
    raw = env.get(key, "").strip()
    if not raw:
        return None
    try:
        return Decimal(raw)
    except InvalidOperation:
        raise CandidateError(f"{key} 不是数字") from None


def _remote(
    name: str, base_url: str, api_key: str, model: str, *, strict: bool, timeout: float
) -> Candidate:
    client = OpenAICompatClient(
        base_url=base_url,
        api_key=api_key,
        model=model,
        timeout_seconds=timeout,
        strict_tools=strict,
    )
    # 所有用例共用一个客户端（连接池）；每条用例另包一层记录器
    return Candidate(name, lambda _case: client, model=model, client=client, _clients=[client])


def load_candidate(name: str, env_file: Path = Path(".env")) -> Candidate:
    if name == "fake":
        return Candidate("fake", lambda case: FakeLLM(golden_script(case)), model="golden")
    env = read_env(env_file)
    prefix = "LLM_" if name == "env" else f"EVAL_{name.upper()}_"
    keys = {k: f"{prefix}{k}" for k in ("BASE_URL", "API_KEY", "MODEL")}
    missing = [env_key for env_key in keys.values() if not env.get(env_key, "").strip()]
    if missing:
        raise CandidateError(f"候选模型 {name} 缺少配置：{', '.join(missing)}")
    strict = env.get(f"{prefix}STRICT_TOOLS", "true").strip().lower() not in ("0", "false", "no")
    timeout = float(env.get(f"{prefix}TIMEOUT_SECONDS", "") or 60)
    cand = _remote(
        name,
        env[keys["BASE_URL"]].strip(),
        env[keys["API_KEY"]].strip(),
        env[keys["MODEL"]].strip(),
        strict=strict,
        timeout=timeout,
    )
    price_prefix = "EVAL_ENV_" if name == "env" else prefix
    cand.price_in = _price(env, f"{price_prefix}PRICE_IN")
    cand.price_out = _price(env, f"{price_prefix}PRICE_OUT")
    return cand
