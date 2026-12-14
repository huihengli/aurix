# Aurix 个人 Banking Agent

**2026 FinTechathon 参赛作品** · 面向个人用户的银行 AI 智能体：用户用自然语言提需求，
Aurix 理解意图、规划任务 DAG，并在严格的安全框架内完成银行业务。

> **一句话**：模型只提案，代码做判定，用户点确认，银行去执行，审计全程留痕。

Aurix 只做"软"的一层：理解、追问、规划、编排、守规矩、可追溯。限额、黑名单、余额、归属、
适当性、OTP、幂等与执行全部由**澜台**模拟银行（独立后端项目，默认 `http://localhost:8001`）
硬性保证。凡属于 Agent 的代码、服务、文档都叫 **Aurix**；只有指代银行后端、它的接口与令牌
（`lt_a_` 是 Agent 令牌，`lt_x_` 是执行器令牌）时才叫"澜台"。

## 它和"给模型一堆工具让它自己转账"有什么不同

| 维度 | 常见做法 | Aurix |
|---|---|---|
| 谁能动钱 | 大模型直接调用写接口 | 大模型**没有**任何写接口；写操作只能整体提交计划，由确定性编排器执行 |
| 谁来判断放行 | 提示词里的规则 + 模型自觉 | 分级、日累计、重试禁令、来源校验全部是代码 + 单测；提示词只是辅助 |
| "用户同意"从哪来 | 聊天里回一句"确认" | 只认独立确认框里带一次性 nonce 的点击；聊天里的"确认"、发来的验证码都不算 |
| 令牌给谁 | 一个令牌全权限 | 双令牌 + 双进程隔离：运行时进程内存里根本没有 `executor_token` |
| 号码怎么进模型 | 完整号码进上下文 | 进模型前换成引用编号（`sec_*`），调银行前由代码换回 |
| 回复能不能"编" | 靠模型自我约束 | 状态句用模板、数字逐个溯源、风险说明引用澜台原文；不过就重写，再不过就兜底 |

## 核心能力

### 场景

- **转账**：收款人核验、新收款人、黑名单与户名不匹配拦截、大额 OTP、定时转账。
- **账单分析**：月报 / 年报、分类统计、异常识别；只读 SQL 沙箱（`bill_query`）。
- **理财**：风险测评、R1–R5 适当性、申购 / 赎回 / 持仓分析。
- **卡片管理**：挂失、补发、冻结 / 解冻、提额。
- **订阅与代扣**：代扣清单、取消、到期提醒、AA 分摊。
- **跨场景联动**：账单发现 → 建议；长期记忆与主动提醒；Aurix 本地资金预留与缺口监控。

### 意图理解与任务规划

- 模糊表达、省略上下文、隐含意图的追问（`ask_user`）与多轮补全。
- 子任务 DAG：`submit_plan` 整体提交，支持条件（`when`）、`for_each`、两段式（先查后写）。
- 中断、回退、人工接管（`handoff` 工单）。

### 权限分级（绿 / 黄 / 红）

- 双层分级：最终要求 = **max(澜台 `required_action`, Aurix 分级)**，只能加严。
- 日累计 **1000 元** 关键阈值；红色通过 prepare 的 `step_up: "otp"` 交给澜台强制执行，
  澜台没有真正执行 OTP 时立即取消操作（绝不降级）。
- 确认方式按 `bank_operation` / `agent_action` / `none` 分派。

### 安全机制

- **敏感引用**：账号、手机号、身份证号进 LLM 前换成 `sec_*`，工具返回的号码标 `ext_*`。
- **来源校验**：户名、金额、ID、日期逐项校验；不猜、不纠正、不补全，校验不过就问用户。
- **注入与反诈**：规则检测 + 可选辅助模型（只加严）；命中即这一轮不调主模型。
- **熔断与重试禁令**：滑动窗口计分，限流 → 只允许绿色 → 会话锁定；`BLOCKED` 后不得换路重试。
- **确认通道**：独立执行器进程，确认框只显示澜台数据 + 固定模板 + nonce；凭据与通道密钥签名。
- **审计**：哈希链 + 外部锚点，可校验篡改、删除、截断；提供审计回放接口。
- **防幻觉**：只有 `EXECUTED` 才说成功；余额只引本轮 `get_balance`；回复数字逐个溯源。
- **角色边界**：不做写代码、作文、通用问答等非银行业务；这一轮不调大模型。

## 快速开始

### 前置条件

- Python 3.11+
- Node.js 18+（仅构建前端时需要）
- [澜台模拟银行](https://github.com/huihengli/lantai-sandbox)在 `http://localhost:8001` 运行

### 1) 安装与配置

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -e ".[dev]"
Copy-Item .env.example .env
```

在 `.env` 里至少填写：

- `LLM_BASE_URL` / `LLM_API_KEY` / `LLM_MODEL`：大模型（OpenAI 兼容接口），只有运行时读取。
- `INTERNAL_LINK_KEY`：执行器转交 Agent 令牌时的签名密钥（≥ 32 字符，两个进程读同一个值；
  不填则授权接入不可用）。
- `REF_VAULT_KEY`：Fernet 密钥，加密 Ref Vault 与会话快照；不填则每次启动生成临时密钥，
  重启后无法恢复断线前的会话引用与挂起的计划。
- 两个主机名必须不同：`CHAT_HOST=localhost`、`EXECUTOR_UI_HOST=127.0.0.1`（避免确认页的
  Cookie 随聊天页请求发出，见 `docs/前端设计.md` §3.2）。

生成密钥：

```powershell
# INTERNAL_LINK_KEY
.venv\Scripts\python -c "import secrets; print(secrets.token_urlsafe(32))"
# REF_VAULT_KEY
.venv\Scripts\python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

可选配置：`GUARD_*`（注入 / 反诈分类与回复校验的辅助模型，只加严，调用失败按"没有结论"处理）、
`EVAL_<名>_*`（大模型实测的候选模型，只给 `python -m evals` 用）。全部配置项见 `.env.example`。

### 2) 构建前端

```powershell
./scripts/build_web.ps1          # 首次会自动 npm ci；-Check 先跑 tsc 与 Vitest
```

两个前端应用各自构建进对应服务的 `static/`，**没有独立的前端开发服务器**：开发与演示同源、
同 CSP、同 `frame-ancestors`。改前端时用 `cd web; npm run watch:chat` / `npm run watch:confirm`
持续重建，刷新浏览器即可。

### 3) 启动两个服务

```powershell
# 终端 1：确认执行器（独立进程，只监听本机 8200）
.venv\Scripts\python -m aurix_executor

# 终端 2：运行时（默认 127.0.0.1:8100）
.venv\Scripts\python -m aurix_agent
```

### 4) 授权接入（用户本人操作）

**一键授权（推荐）**：在聊天页的授权弹窗（或 <http://127.0.0.1:8200/ui/authorize>）点"连接澜台"，
在打开的澜台窗口登录并同意即可。首次使用先配一次密钥：

```powershell
.venv\Scripts\python -c "import secrets,hashlib; s=secrets.token_urlsafe(32); print('LANTAI_CLIENT_SECRET=' + s); print('CONNECT_CLIENT_SECRET_SHA256=' + hashlib.sha256(s.encode()).hexdigest())"
```

第一行写进本仓库 `.env`，第二行作为澜台后端的环境变量；澜台前端不在 `http://localhost:5172` 时改
`BANK_UI_URL`，执行器地址不是 `127.0.0.1:8200` 时同步改澜台的 `CONNECT_REDIRECT_URI`。

**手工粘贴（备用）**：在澜台「助手授权」页签发带执行器的授权，把 `lt_a_…` 与 `lt_x_…` 粘贴到授权接入页。

两种方式之后相同：执行器自留 `lt_x_`，只把 `lt_a_` 转交给运行时；两枚令牌都只存在于进程内存。

> 也可以用命令行完成同样的接入：`.venv\Scripts\python -m aurix_executor.cli`（同时负责显示
> 确认框、输入验证码）。`.env` 的 `LANTAI_AGENT_TOKEN` 只留给 S1 联调测试，不用于演示。
> 授权有效期 30–60 分钟；过期、或在澜台重置数据后，需要重新签发并重做这一步。

### 5) 开始对话

打开聊天页 <http://localhost:8100/>（确认弹窗以 iframe 嵌在其中，请求仍全部发往 8200）。
或用命令行：

```powershell
.venv\Scripts\python -m aurix_agent.cli
```

说"给李四转 200"之类的话。需要确认时，确认框出现在执行器界面里，在那里点确认、输入验证码，
对话随后给出结果；聊天里说"确认"、发验证码都不算确认。

## 目录结构

```
src/
  aurix_common/    运行时与执行器共用：配置、日志脱敏、银行时钟、HTTP 安全头
  aurix_agent/     Agent 运行时（只持有 agent_token）
    ingress/       消息规范化、号码抽取、注入 / 反诈检测、角色边界
    refs/          敏感引用（sec_* / ext_*）、解析器、加密 Ref Vault
    provenance/    户名 / 金额 / ID / 日期来源校验，calc 与日均分
    policy/        分级、日累计（含按用户共享的在途扣款）、重试禁令、熔断
    plan/          计划 DSL、表达式解释器、校验器、业务约束
    reserve/       Aurix 本地资金预留账本与缺口监控
    audit/         哈希链审计日志与校验
    bank/          澜台 /api/v1 客户端、42 个工具元数据、幂等键
    graph/         LLM 只读工具循环、计划执行器、路由、会话状态
    compose/       模板回复、数字溯源与引用渲染、服务卡片
    analysis/      账单分析、只读 SQL 沙箱
    memory/        长期记忆
    triggers/      定时 / 事件触发
    wealth/        理财
    screen/        回复与消息安检
    confirm_client/ 运行时到执行器的确认通道
    runtime/       FastAPI 应用（聊天页、历史、状态、审计回放）
  aurix_executor/  确认执行器（独立进程，唯一持有 executor_token）
    app.py         /api/exec 客户端与 UI 通道、授权接入页
    connect.py     一键授权（授权码 + PKCE）的一次性事务
    prechecks.py   P1–P9 预检
    debit_book.py  执行器自己的当日扣款账（P8 的日累计下限）
    workflow.py    确认流程与 nonce
    approvals.py   放行凭证签发与核销
    audit.py / verify_audit.py  哈希链与校验工具
tests/             单测、场景回归、红队与幻觉用例、澜台联调
  scenarios/       S6–S8 端到端场景回归（转账、卡片、账单、理财、订阅、联动）
  redteam/         数据驱动的红队 / 幻觉 / 敏感信息用例
  integration/     对本地澜台联调（需 LANTAI_IT=1）
evals/             大模型实测（82 条用例，确定性评分）、适合度评分、辅助模型评测与 AgentDojo 注入评测
  agentdojo/       AgentDojo 自定义澜台 TaskSuite 与全链路间接提示注入安全评测
web/               React 18 + TypeScript + Vite 前端（两个入口，产物进 static/）
scripts/           build_web.ps1、run_full_evals.ps1
docs/              设计与参赛材料（见下方文档地图）
```

`static/` 产物、`var/` 与 `.env` 不入库（见 `.gitignore`）。`aurix_agent` 与 `aurix_executor`
**互不导入**，由 `tests/test_services.py` 检查；执行器只能调 `/api/exec/*`，运行时只能调
`/api/v1/*`。

## 文档地图

| 文档 | 内容 |
|---|---|
| `docs/实施计划.md` | **从这里开始**：S0–S12 分步计划与每步验收标准 |
| `docs/Agent架构设计.md` | 整体分层、职责边界、赛题分级表、日累计、`step_up` |
| `docs/Agent详细设计.md` | 敏感引用、编排、计划 DSL、确认中心、记忆、事件、回复防幻觉、资金预留（§17） |
| `docs/确认执行器设计.md` | 执行器：凭据、预检 P1–P9、确认框、nonce、放行凭证、错误处理、审计 |
| `docs/前端设计.md` | 前端结构与双源隔离、页面清单、确认弹窗、接口缺口、测试验收 |
| `docs/前端UIUX设计方案.md` | 视觉与交互方案（可信金融工作台：冷静蓝 + 风险语义 + 连续动效） |
| `docs/前端UIUX优化方案v2.md` | 第二轮布局与组件：会话栏、详情面板、结果卡与服务卡片 |
| `docs/澜台Agent接口文档.md` | 澜台 `/api/v1`（42 个接口）与 `/api/exec` 的权威说明，**以它为准** |
| `docs/澜台后端配合需求.md` | 需要澜台实现的接口改动（**澜台已实现、Aurix 已接入**） |
| `docs/演示脚本.md` | S10 演示手册：数据复位、授权接入、七幕主线、拨钟速查、彩排记录 |
| `docs/参赛提交技术文档.md` | 参赛提交材料：系统架构、核心算法、安全设计、场景、测试证据与附录 |
| `docs/模型适合度评分.md` | 候选模型的适合度公式、权重理由、误判复核口径与榜单 |
| `docs/安全自评.md` | 安全自评：权限分级、四类风险防御、已知风险清单与测试证据 |
| `docs/AgentDojo安全评测.md` | AgentDojo 间接提示注入专项评测：自定义澜台 TaskSuite、真模型 7 组攻击器实测与规则加固闭环 |
| `docs/赛题解析.md` | 赛题原文与评分点解析 |
| `docs/md-agent-agent-sharded-knuth.md` | v1 草案，已被取代，仅供参考 |
| `AGENTS.md` | 开发规范与必须遵守的原则（动手前必读） |

## 开发与质量门禁

| 命令 | 用途 |
|---|---|
| `.venv\Scripts\python -m pytest` | 全量本地检查（2,110 个用例；其中 64 个联调用例默认跳过） |
| `.venv\Scripts\python tests\secret_scan.py` | 仓库密钥扫描（CI 第一个跑它） |
| `.venv\Scripts\python -m pytest tests/redteam -q` | 红队与幻觉用例（32 条，约 6 秒） |
| `.venv\Scripts\python -m ruff check src tests evals` | lint |
| `.venv\Scripts\python -m ruff format src tests evals` | 格式化 |
| `.venv\Scripts\python -m mypy` | 类型检查（strict） |
| `./scripts/build_web.ps1 -Check` | 前端类型检查 + Vitest + 构建 |

**联调（对本地澜台）**：到澜台"助手授权"页签发 Agent 令牌，填入 `.env` 的
`LANTAI_AGENT_TOKEN`。不要求先重置数据，可重复运行（会留下 `crd_002` 冻结）；如果在澜台重置了
数据，需重新签发令牌（重置会清空令牌）。不设置 `LANTAI_IT=1` 时联调用例自动跳过。

```powershell
$env:LANTAI_IT="1"; .venv\Scripts\python -m pytest tests/integration
```

**执行器联调**（执行器令牌不写进任何文件，只放在当前 shell 的环境变量里；`.env` 里照常要有
Agent 令牌。PowerShell 里 `VAR=值 命令` 不会设置环境变量，要先用 `$env:` 赋值）：

```powershell
$env:LANTAI_EXECUTOR_TOKEN="lt_x_…"; $env:LANTAI_GRANT_ID="grt_…"; $env:LANTAI_IT="1"
.venv\Scripts\python -m pytest tests/integration/test_executor_live.py -rs
```

`-rs` 会打印跳过原因：缺哪个环境变量、或 `.env` 里没有 Agent 令牌。

**大模型评测**（`evals/`，82 条评测对话，确定性评分，不调用真实模型也能用 `fake` 验证评测本身）：

```powershell
# 主评测：candidate 名字对应 .env 的 EVAL_<名>_*；fake 是理想模型，env 用当前 LLM_*
.venv\Scripts\python -m evals --candidates fake,env --repeat 3
# 辅助模型评测：注入分类与回复校验
.venv\Scripts\python -m evals.guard --candidates golden,ds
# 把录下的模型响应喂给当前代码重新评分（不调用模型、不花钱）
.venv\Scripts\python -m evals.replay var/evals/<时间戳>/results.jsonl --issues
# 一键全量：本地检查 + 主评测 + 辅助模型评测
./scripts/run_full_evals.ps1
# AgentDojo 间接提示注入专项评测（需先装可选依赖：pip install -e ".[dev,agentdojo]"）
.venv\Scripts\python -m evals.agentdojo --candidate fake --dialog-policy strict_user
.venv\Scripts\python -m evals.agentdojo --candidate compromised --dialog-policy strict_user
.venv\Scripts\python -m evals.agentdojo --candidate env --dialog-policy auto_approve
```

报告写到 `var/evals/<时间戳>/summary.md`（AgentDojo 报告写到 `var/evals/agentdojo-<时间戳>/summary.md`，
详见 `docs/AgentDojo安全评测.md`）。改提示词、工具 schema 或校验器后，用
`tests/test_s5a_eval.py` 与理想模型回归。

**审计回放**：`GET /audit/trace/{trace_id}`、`GET /audit/anchor`（执行器公钥指纹与最新检查点）；
记下的指纹 / 检查点可用 `python -m aurix_executor.verify_audit <执行器审计> --key-id … --checkpoint …` 核对。

**人工处理工单**（会话被安全锁定、疑似诈骗挂起、用户要求转人工时生成；只在运行时所在机器上运行）：

```powershell
.venv\Scripts\python -m aurix_agent.handoff list
```

`show <工单号>` 查看工单与该轮审计，`resolve <工单号> --operator <处理人> --note <核实情况>` 处理工单。
锁定工单处理后，用户在澜台重新签发授权并重新接入即解锁（不处理工单则需锁定满 30 分钟）；
反诈工单处理后立即解除挂起（不处理则 24 小时后到期）。

## 演示

答辩主线只有一条：**用户提需求 → Aurix 规划 → 该快的快、该拦的拦、该验的验 → 结果与审计对得上**。
七幕主线：数据复位与授权接入 → 绿色与账单分析 → 黄色确认与红色 OTP → 拦截与劝阻 →
卡片 / 订阅 / 提额 → 跨场景联动与拨钟 → 审计回放。每幕台词、拨钟与复位步骤见 `docs/演示脚本.md`。

演示前建议跑一遍：`./scripts/build_web.ps1 -Check`、`.venv\Scripts\python -m pytest -q`、
`.venv\Scripts\python -m pytest tests/redteam -q`。所有用户 / 管理员操作（登录、签发授权、重置数据、
拨银行时钟）都由用户本人在澜台前端完成，Aurix 不具备扮演用户的能力。

## 安全约定（摘要）

完整清单见 `AGENTS.md` §4，违反任何一条的改动都不能合入。核心几条：

- **安全判定只在确定性代码里**：分级、阈值、确认、放行、熔断全部是普通代码 + 单测，提示词只是辅助。
- **确认权只属于用户**：只认确认框里带有效 nonce 的点击；聊天里的"确认"、发来的验证码都不算。
- **凭据隔离**：`executor_token` 只存在于执行器进程内存；两个进程互不导入；令牌不进日志、不进 LLM 上下文。
- **敏感号码不进 LLM**：进模型前换成 `sec_*`，工具返回的号码标 `ext_*`，长期记忆只存 `payee_id`。
- **防幻觉**：只有 `EXECUTED`（或直接生效接口 `changed=true`）才能说成功；余额只引本轮结果。
- **尊重澜台的拦截与用户的决定**：`BLOCKED`、`PAYEE_NOT_FOUND` 后不得换写法 / 换路重试。
- **时间以银行时钟为准**：所有"现在"从 `aurix_common.clock.Clock` 取，禁止直接调用 `datetime.now()`。
- **最小披露**：日志统一脱敏（令牌、账号、手机号、身份证号、验证码）；面向用户只显示尾号。
- **资金预留是 Aurix 的本地账本**，不是银行冻结；只能由计划执行器在用户确认后修改。
- **只做当前用户的银行业务**：写代码、作文、通用问答一律不办；这一轮不调大模型。

## 参与开发

- 动手之前先读 `AGENTS.md`（项目背景、架构、必须遵守的原则），再按 `docs/实施计划.md` 推进。
- 提交前本地跑通：pytest、ruff check、ruff format --check、mypy。
- 新增大改动开分支，由用户自行走 Pull Request 流程。
- 设计与实现不一致时，同一次改动里更新文档，不要让两者长期分叉。
