# Aurix 个人 Banking Agent

Aurix 是面向个人用户的 AI Banking Agent；银行原子能力由澜台模拟银行（后端）提供。

设计文档见 `docs/`（从 `docs/实施计划.md` 开始看）。

## 结构

```
src/
  aurix_common/    运行时与执行器共用：配置、日志脱敏、时钟
  aurix_agent/     Agent 运行时（LLM 编排，只持有 agent_token）
  aurix_executor/  确认执行器（独立进程，唯一持有 executor_token）
tests/
```

`aurix_agent` 与 `aurix_executor` 互不导入，由 `tests/test_services.py` 检查。

## 开发

```bash
python -m venv .venv
.venv/Scripts/python -m pip install -e ".[dev]"   # 或 uv sync --extra dev
cp .env.example .env
```

`.env` 里除大模型配置外，还要填 `INTERNAL_LINK_KEY`（执行器把 Agent 令牌转交给运行时时的签名密钥，两个进程读同一个值；不填则授权接入不可用）：

```bash
.venv/Scripts/python -c "import secrets; print(secrets.token_urlsafe(32))"
```

```bash
.venv/Scripts/python -m pytest
.venv/Scripts/python -m ruff check src tests evals
.venv/Scripts/python -m mypy
```

S5a 大模型实测（`evals/`，40 条评测对话，确定性评分）：候选模型按 `.env.example` 末尾的
`EVAL_<名>_*` 配好后运行，报告写到 `var/evals/<时间戳>/summary.md`。`fake` 是理想模型，
用来确认评测本身没问题；`env` 是运行时当前的 `LLM_*` 配置。

```bash
.venv/Scripts/python -m evals --candidates fake,env --repeat 3
```

对本地澜台联调：到澜台"助手授权"页签发 Agent 令牌，填入 `.env` 的 `LANTAI_AGENT_TOKEN`。
不要求先重置数据，可重复运行（会留下 crd_002 冻结）；如果在澜台重置了数据，
需重新签发令牌。不设置 `LANTAI_IT=1` 时联调用例自动跳过。

```bash
LANTAI_IT=1 .venv/Scripts/python -m pytest tests/integration
```

启动服务：

```bash
.venv/Scripts/python -m aurix_agent      # 运行时，默认 127.0.0.1:8100
.venv/Scripts/python -m aurix_executor   # 执行器，默认 127.0.0.1:8200
```

授权接入：在澜台"助手授权"页签发授权（带执行器令牌），然后打开 `http://127.0.0.1:8200/ui/authorize`
粘贴授权编号和两枚令牌；或用命令行确认框（同时负责显示确认框、输入验证码）：

```bash
.venv/Scripts/python -m aurix_executor.cli
```

对话（S5 编排）：先在 `.env` 里配好大模型（`LLM_BASE_URL` / `LLM_API_KEY` / `LLM_MODEL`），
启动运行时与执行器、完成授权接入后，另开一个终端：

```bash
.venv/Scripts/python -m aurix_agent.cli
```

说"给李四转 200"之类的话；需要确认时，确认框出现在执行器的确认 UI（上面的 `aurix_executor.cli`）里，
在那里点确认、输入验证码，对话随后给出结果。聊天里说"确认"、发验证码都不算确认。
审计回放接口：`GET /audit/trace/{trace_id}`、`GET /audit/anchor`（执行器公钥指纹与最新检查点）；
记下的指纹 / 检查点可以用 `python -m aurix_executor.verify_audit <执行器审计> --key-id … --checkpoint …` 核对。

人工处理工单（会话被安全锁定、疑似诈骗挂起、用户要求转人工时生成；只在运行时所在机器上运行）：

```bash
.venv/Scripts/python -m aurix_agent.handoff list
```

`show <工单号>` 查看工单与该轮审计，`resolve <工单号> --operator <处理人> --note <核实情况>` 处理工单。
锁定工单处理后，用户在澜台重新签发授权并重新接入即解锁（不处理工单则需锁定满 30 分钟）；
反诈工单处理后立即解除挂起（不处理则 24 小时后到期）。

执行器联调（执行器令牌不写进任何文件，只放在当前 shell 的环境变量里；`.env` 里照常要有 Agent 令牌）。
PowerShell 里 `VAR=值 命令` 的写法不会设置环境变量，要先用 `$env:` 赋值：

```powershell
$env:LANTAI_EXECUTOR_TOKEN="lt_x_…"; $env:LANTAI_GRANT_ID="grt_…"; $env:LANTAI_IT="1"
```

```powershell
.venv/Scripts/python -m pytest tests/integration/test_executor_live.py -rs
```

`-rs` 会打印跳过原因：缺哪个环境变量、或 `.env` 里没有 Agent 令牌。

## 约定

- 所有"现在"从 `aurix_common.clock.Clock` 取，不直接调用 `datetime.now()`；运行时跟随澜台银行时钟（`GET /api/v1/clock`）。
- 大模型地址、密钥、模型名从 `.env` 的 `LLM_BASE_URL` / `LLM_API_KEY` / `LLM_MODEL` 读取（OpenAI 兼容接口），只有运行时读取。
- 日志统一用 `configure_logging()`，输出会自动脱敏令牌、账号、手机号、验证码。
- Aurix 不保存、不读取、不自动填充任何验证码。联调时澜台提供的保底固定验证码，由测试脚本扮演用户在确认框中输入，Aurix 代码里没有它的配置项。
- 测试里的大模型一律用 `aurix_agent.llm.FakeLLM`。
