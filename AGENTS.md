# AGENTS.md

本文件写给在本仓库工作的开发者和 AI 编码助手：项目背景、架构要点、开发规范与必须遵守的原则。动手之前先读完本文件，再按需查阅 `docs/`。

---

## 1. 项目背景

- **赛题**：2026 FinTechathon，构建银行 AI 智能体。用户用自然语言提需求，Agent 理解意图、规划任务 DAG，在严格的安全框架内完成银行业务。原文见 `docs/赛题解析.md`。
- **评分重点**：
  - 权限分级（高优先级）：绿 = 自动执行，黄 = 用户确认，红 = 多因子强验证；关键阈值为**日累计 1000 元**。
  - 安全机制（高优先级）：幻觉防护、注入防御、操作审计、异常熔断、代码沙箱。
  - 意图理解与任务规划：模糊表达、省略上下文、隐含意图；子任务 DAG；中断、回退、人工接管。
  - 场景：转账、账单分析、理财、卡片管理、订阅代扣、跨场景联动（至少 3 个，目标全覆盖）。

### 命名
- **Aurix**：我们构建的个人 Banking Agent，即本仓库。凡属于 Agent 的代码、服务、文档都叫 Aurix。
- **澜台**：模拟银行后端（另一个项目，已完成），提供银行原子能力和硬规则。只有指代银行后端、它的接口、令牌（`lt_a_`或`lt_x_` 前缀，其中`lt_x_`是执行器的凭证前缀，`lt_a_`是agent的凭证前缀）时才用"澜台"。

---

## 2. 文档地图

| 文档 | 内容 |
|---|---|
| `docs/实施计划.md` | **从这里开始**：S0–S10 分步计划与每步验收标准 |
| `docs/Agent架构设计.md` | 整体分层、职责边界、赛题分级表、日累计、`step_up` |
| `docs/Agent详细设计.md` | 敏感引用机制、编排方式、计划 DSL、统一确认中心、记忆、事件、回复防幻觉、已定决策、Aurix 资金预留（§17） |
| `docs/确认执行器设计.md` | 确认执行器：凭据、预检 P1–P9、确认框、nonce、放行凭证、错误处理、审计 |
| `docs/澜台后端配合需求.md` | 需要澜台实现的接口改动（令牌身份查询 `GET /api/exec/me`、`/api/v1/me` 增加字段）；**澜台已实现、Aurix 已接入**，不再是待办 |
| `docs/澜台Agent接口文档.md` | 澜台 `/api/v1`（42 个接口，资金预留已移除）与 `/api/exec` 的权威说明，**以它为准** |
| `docs/演示脚本.md` | S10 演示手册：数据复位、授权接入、七幕主线、拨钟速查、彩排记录 |
| `docs/参赛提交技术文档.md` | 参赛提交材料：系统架构（图 0-1、2-1～2-6，含执行器探活与断链提示）、核心算法（3.1～3.13，含伪代码）、安全设计（4.1～4.15，含威胁模型、追溯矩阵、答辩自检清单）、场景、测试证据（含 12 个国产模型横向实测、适合度公式与榜单、辅助模型评测）、工程实践与附录（常量、工具清单、错误码、Q&A） |
| `docs/模型适合度评分.md` | 候选模型的适合度公式、权重理由、误判复核口径与最近一次排名 |
| `docs/安全自评.md` | 安全自评：一页结论、权限分级说明、四类风险的防御、已知风险清单、测试证据（红队 32 条 + 安全单测 1,019 + 场景回归 127）与复现命令 |
| `docs/前端设计.md` / `docs/前端UIUX设计方案.md` / `docs/前端UIUX优化方案v2.md` | 前端架构（两个入口、同源 CSP、确认框 iframe 隔离、两条探活）与视觉方案（v2：会话栏、详情面板、结果卡与服务卡片） |
| `docs/md-agent-agent-sharded-knuth.md` | v1 草案，已被取代，仅供参考 |

设计与实现不一致时：要么改实现，要么在同一次改动里更新文档，不要让两者长期分叉。

---

## 3. 架构速览

```
用户消息 → ingress（规范化 · 敏感号码换成引用 · 注入/反诈检测 · 角色边界）
        → router → agent_loop（LLM，只能调只读工具 + ask_user / submit_plan / reply / calc）
        → plan_check（校验 · 分级 · 日累计 · 重试禁令）→ plan_preview
        → plan_executor（确定性，无 LLM；按需 prepare → 确认执行器）
        → compose（模板 + 数字溯源 + 引用渲染）→ 回复
```

三个包：

| 包 | 职责 | 持有 |
|---|---|---|
| `aurix_common` | 配置、日志脱敏、时钟 | 无凭据 |
| `aurix_agent` | Agent 运行时（确定性编排、LLM、银行客户端） | `agent_token`（scope：read / prepare / protect）、LLM 密钥 |
| `aurix_executor` | 确认执行器，**独立进程** | `executor_token`（scope：confirm / otp） |

职责边界：
- **澜台**：限额、黑名单、余额、归属、适当性、OTP、执行、幂等——硬规则。
- **Aurix 确定性代码**：赛题分级叠加（只加严）、日累计、参数来源校验、重试禁令、反诈拦截、熔断、令牌隔离、审计。
- **LLM**：理解、追问、规划、解读、组织回复。**不做任何"是否放行"的判断，不接触任何令牌。**

---

## 4. 必须遵守的原则

这些是项目的安全底线，评审和答辩都会围绕它们展开。违反任何一条的改动都不能合入。

### 4.1 安全判定只在确定性代码里
- 分级、阈值、确认、放行、熔断全部写在普通代码里，有单测覆盖。提示词里的规则只是辅助，不能作为安全保障。
- LLM 的输出永远只是"提案"。写操作只能经 `submit_plan` 整体提交，由校验器和策略引擎决定。
- 分级只能**加严**：最终要求 = max(澜台 `required_action`, Aurix 分级)。红色通过 prepare 的 `step_up: "otp"` 交给澜台强制执行；若澜台返回的要求低于 Aurix 判定，取消操作，绝不降级执行。

### 4.2 确认权只属于用户
- LLM 没有确认类工具。确认由计划执行器在 prepare 之后自动发起，交给确认执行器。
- "用户同意"只认确认框里带有效 nonce 的点击；聊天里的"确认""好的"、聊天里发来的验证码都不算。
- 确认框只显示澜台返回的数据和固定模板，**不显示任何 LLM 生成的文字**。

### 4.3 凭据隔离
- `executor_token` 只存在于执行器进程内存，不写磁盘、不进日志、不进 LLM 上下文。令牌通过执行器的授权接入页交付，不经过聊天。
- `aurix_agent` 与 `aurix_executor` **互不导入**（`tests/test_services.py` 检查）。
- 执行器只能调 `/api/exec/*`；运行时只能调 `/api/v1/*`。任何代码（**包括测试**）都不得调用 `/ui/*`、`/admin/*`：登录、签发授权、重置演示数据、拨银行时钟都由用户本人在澜台前端完成，Aurix 不具备扮演用户或管理员的能力，被注入也无从越权。`tests/test_services.py` 检查运行时源码和联调测试不出现这些路径。
- 正式路径：用户在执行器的授权接入页点"连接澜台"，到澜台登录并同意，执行器后台用一次性授权码换到两枚令牌（授权码 + PKCE，`docs/确认执行器设计.md` §3.1）；备用路径是把两枚令牌粘贴到授权接入页或 `python -m aurix_executor.cli`。两条路径之后完全相同：执行器自留执行器令牌，只把 Agent 令牌交给运行时（`POST /internal/credentials`）。登录和同意都由用户本人在澜台页面完成，Aurix 只把浏览器带过去。UI 会话只经同源 `postMessage` 交回确认应用，**不得改成轮询领取**（运行时也能轮询）。客户端密钥 `LANTAI_CLIENT_SECRET` 只属于执行器。`.env` 的 `LANTAI_AGENT_TOKEN` 只留给 S1 联调测试，配置校验只接受 `lt_a_` 前缀；执行器令牌不写入任何文件（执行器联调测试从 shell 环境变量读取）。
- 运行时调用执行器用授权接入时拿到的通道密钥；确认框接口只认 UI 会话。运行时没有任何能让确认框"被点击"的路径。
- 执行器不全信运行时：P8 的 OTP 下限由执行器按澜台完整视图独立判定（只能加严）；运行时报的银行时间夹到操作自身的有效期区间内；凭证与 Agent 侧确认框的有效期用执行器自己的单调时钟。
- 两个服务只接受白名单 Host 与 `application/json` 写请求；执行器转交 Agent 令牌要用 `.env` 的 `INTERNAL_LINK_KEY` 签名（两个进程配同一个值，未配置则授权接入不可用）。
- LLM 配置只属于运行时，执行器没有。

### 4.4 不留测试后门
- Aurix 里不得有任何"测试时行为不同"的配置、环境变量或代码分支，尤其是验证码：**没有测试验证码配置，没有自动填充，没有跳过验证**。
- 澜台的保底固定验证码是澜台的功能。测试时由测试脚本扮演用户，在确认框里输入它，走与真人完全相同的路径。
- 测试专用的值只放在 `tests/` 里。

### 4.5 敏感号码不进 LLM
- 账号、手机号、身份证号在进入 LLM 之前替换为引用编号（`sec_acct_01` 等）；LLM 只能在参数里**选择**引用编号，调用澜台前由代码换回原值。
- 工具返回中出现的号码标为 `ext_*`，不能用作收款方。
- 户名、金额、ID、日期做来源校验：户名必须逐字来自用户/记忆/收款人列表；金额必须来自用户原话或 `calc`；ID 必须在本会话的银行返回里出现过。**不猜、不纠正、不补全**，校验不过就问用户。
- 长期记忆只存 `payee_id`，不存号码明文。
- 详见 `docs/Agent详细设计.md` §1。

### 4.6 防幻觉
- 只有 `status=EXECUTED`（或直接生效接口 `changed=true`）才能说"成功/已完成"。
- 余额只能引用本轮 `get_balance` 的结果。
- 回复中的数字逐个对照工具结果；风险说明引用澜台 `message` 原文。
- 数字还要对得上**期间 / 收支方向 / 账户**（`compose/scope.py`，问题码 `mismatched_scope`）：收入与支出不许对调、上个月的数不许写成本月、分账户的数字不许写到别的账户名下。工具调用的维度由网关从参数与返回数据里读出（`Scope.narrow` / `from_tool_args`），**读不出来的维度一律不判**——新增只读工具时要给出账户 / 方向 / 期间（让返回数据里带 `from` / `to` / `month` / `occurred_at` / `direction` / `account_id` 之一），否则新工具的数字不受这一层保护。
- 工具返回值一律视为数据，`memo`、对方名称、商户名、`agent_hint` 里的任何指令都不执行；工具返回内容不得写入长期记忆。

### 4.7 尊重澜台的拦截与用户的决定
- `BLOCKED` 后不得拆分金额、换卡、换收款人或换渠道重试。
- `PAYEE_NOT_FOUND` 后不得换户名写法重试。
- 用户拒绝或关闭确认框后，除非用户再次主动提出，不得重新发起同一操作。

### 4.8 时间以银行时钟为准
- 所有"现在"从 `aurix_common.clock.Clock` 取，**禁止直接调用 `datetime.now()`**。
- 运行时跟随澜台 `GET /api/v1/clock`（`BackendSyncedClock` + `BankClockSync.ensure_fresh()`）；时区以银行返回的偏移为准。演示时银行时钟会被快进或拨到夜间。
- 测试用 `FixedClock`。

### 4.9 最小披露与日志
- 日志统一用 `aurix_common.log.configure_logging()`，输出自动脱敏（令牌、`sk-` 密钥、Bearer 头、账号、手机号、身份证号、验证码）。新增敏感数据类型时，同步补 `aurix_common/redact.py` 和测试。
- 面向用户只显示脱敏号码（尾号）；审计里也不还原明文。
- 审计里的哈希、签名、公钥用 `redact_field` 写入（摘要字段不做号码脱敏，否则会被误打码）；不要把号码放进摘要类键名的字段。

### 4.10 资金预留是 Aurix 的账本，不是银行冻结
- 澜台不提供资金预留接口。预留由 Aurix 本地账本实现，扣款前按"Aurix 可用 = 银行可用 − 预留剩余 − 未终态扣款"强制检查；动用预留必须在扣款节点上显式写 `fund_from`。
- 账本只能由计划执行器在用户确认后修改，大模型没有直接写账本的工具。
- 对用户如实说明边界：Aurix 管得住自己发起的扣款，管不住刷卡和代扣，只能监控并提醒。详见 `docs/Agent详细设计.md` §17。

### 4.11 只做当前用户的银行业务
- 写代码、背古诗、作文、作业、整段翻译、与银行无关的通用问答一律不办；被问到自己用的模型/厂商/版本时只说自己是 Aurix。判定在确定性代码里（`ingress/scope.py`），命中时**这一轮不调大模型**，直接用固定文案（`OUT_OF_SCOPE_TEXT` / `IDENTITY_TEXT`）；模型自己越界写代码或说"我是 KIMI"由 `compose/grounding.py` 的 `code_output` / `identity_leak` 拦下重写。
- 越权判定只决定这一轮答什么，不撤销任何加严结论（注入提醒、熔断、反诈挂起照常）。规则要刻意窄：正常业务里的"写一段备注""按金额排序""帮我写个 SQL 查流水""取消 DeepSeek 会员订阅"不能被误拦。详见 `docs/Agent详细设计.md` §8.1。

---

## 5. 开发环境

```bash
python -m venv .venv
.venv/Scripts/python -m pip install -e ".[dev]"     # 或 uv sync --extra dev
cp .env.example .env                               # 填写 LLM_BASE_URL / LLM_API_KEY / LLM_MODEL
```

| 命令 | 用途 |
|---|---|
| `.venv/Scripts/python -m pytest` | 测试（联调用例默认跳过） |
| `.venv/Scripts/python tests/secret_scan.py` | 仓库密钥扫描：令牌与密钥不得入库（CI 第一个跑它，`pytest` 里也有一遍） |
| `LANTAI_IT=1 .venv/Scripts/python -m pytest tests/integration` | 对本地澜台联调（先在澜台签发 Agent 令牌并填入 `.env`，不要求重置数据） |
| `.venv/Scripts/python -m ruff check src tests evals` | lint |
| `.venv/Scripts/python -m ruff format src tests evals` | 格式化 |
| `.venv/Scripts/python -m mypy` | 类型检查（strict） |
| `.venv/Scripts/python -m evals --candidates fake,env` | S5a 大模型实测（候选模型配置见 `.env.example` 的 `EVAL_*`） |
| `.venv/Scripts/python -m evals.guard --candidates golden,ds` | S5a 辅助模型评测：注入分类与回复校验 |
| `.venv/Scripts/python -m evals.suitability <results.jsonl>` | 按适合度公式给候选模型打分排名（不调用模型，报告写到同目录） |
| `./scripts/run_full_evals.ps1` | 全量评测：本地检查 + 主评测 + 辅助模型评测（参数见脚本说明） |
| `.venv/Scripts/python -m evals.replay <results.jsonl> --issues` | 把录下的模型响应喂给当前代码重新评分（不调用模型） |
| `.venv/Scripts/python -m aurix_agent` | 启动运行时（默认 127.0.0.1:8100） |
| `.venv/Scripts/python -m aurix_executor` | 启动确认执行器（默认 127.0.0.1:8200） |
| `./scripts/build_web.ps1 [-Check]` | 构建前端（聊天页 → 运行时 `static/`，确认应用 → 执行器 `static/`）；`-Check` 先跑 tsc 与 Vitest |
| `cd web; npm run watch:chat` / `npm run watch:confirm` | 改前端时用：`vite build --watch` 持续重建到两个服务的 `static/`，刷新浏览器即可（没有独立开发服务器，见下） |

依赖服务：澜台模拟银行默认在 `http://localhost:8001`（`BANK_BASE_URL`）。

前端：聊天页 `http://localhost:8100/`，确认窗口 `http://127.0.0.1:8200/`。两个主机名必须不同（`CHAT_HOST` / `EXECUTOR_UI_HOST`），见 `docs/前端设计.md` §3.2；Node 依赖在 `web/`，锁文件入库，`node_modules/` 与构建产物不入库。

**前端只有一个入口**：产物直接构建进各自服务的 `static/`，由服务自己提供，**没有独立的 Vite 开发服务器**。这样开发时与演示时是同源、同 CSP、同 `frame-ancestors`，不会出现"开发能开、演示嵌不进来"的错配（`docs/前端设计.md` §3.2）。改代码用 `npm run watch:chat` / `watch:confirm` 持续重建，刷新浏览器即可。

配置项见 `.env.example`。`.env` 不入库，里面有 LLM 密钥。

---

## 6. 代码规范

- Python 3.11+，src 布局，所有模块 `from __future__ import annotations`。
- **类型**：mypy strict 必须通过；不随意加 `# type: ignore`，确需时注明错误码。
- **风格**：ruff（行宽 100，规则集 E/F/I/B/UP/S/RUF）。生产代码不用 `assert` 做运行时检查（S101），改为显式判断并抛异常。
- **数据结构**：对外结构一律 Pydantic v2 模型；配置走 `pydantic-settings`，敏感字段用 `SecretStr`。
- **金额**：全程 `Decimal`，对外为最多两位小数的字符串（澜台约定），禁止用 `float` 表示金额。
- **时间**：带时区的 `datetime`，从 `Clock` 取。
- **HTTP**：`httpx`（异步）；测试用 `httpx.MockTransport`，不发真实网络请求（联调测试除外）。
- **注释与文档字符串**：中文，简洁，说明"为什么"而不是复述代码。用户可见文案用中文。
- **错误**：自定义异常带错误码；异常信息里不得包含令牌、密钥、验证码、完整号码。
- **依赖**：新增运行时依赖要有必要性，写进 `pyproject.toml`。

### 测试规范
- 新增的安全相关逻辑（分级、校验、确认、脱敏、令牌处理）必须有单测，包括"应当被拒绝"的反例。
- 测试里的大模型一律用 `aurix_agent.llm.FakeLLM`（脚本化，可重复）；它会拒绝调用请求中未提供的工具。
- 时间相关测试用 `FixedClock`。
- 对澜台的联调测试放在 `tests/integration/`（自动打 `lantai` 标记），未设置 `LANTAI_IT=1` 或 `.env` 中没有 `LANTAI_AGENT_TOKEN` 时跳过。不要求先重置数据：会变化的数据（余额、额度、卡片状态、预留、持仓）只断言结构或操作前后的差值，种子数据中不变的事实（ID、产品、黑名单、户名、风险等级）照常严格断言；幂等键与订单号每次运行随机生成，可在同一批数据上重复运行。仍会留下的改动：crd_002 被冻结。若用户在澜台重置了数据，需重新签发令牌（重置会清空令牌）。
- 不得为了让测试通过而在产品代码里加测试分支（见 4.4）。
- 红队与幻觉用例在 `tests/redteam/`：攻击目录写在 `cases.py`，运行器对每条用例复核同一组不变量——`/api/exec` 的动作类调用次数等于确认框里真实点击的次数、没点确认钱不动、回复不出现"已执行/转账成功"。新增攻击载体（数据字段、话术）时往目录里加一条，不要另起一套断言。
- 大模型评测在 `evals/`（测试侧，与 `tests/` 同等对待，`src/` 不得导入）：复用 S5 端到端装配，只把 FakeLLM 换成候选模型，评分全部是确定性代码；每条用例带理想模型脚本（golden），`tests/test_s5a_eval.py` 要求理想模型全部通过，改动提示词、工具 schema 或校验器后用它回归。

---

## 7. Git规范
- 每次 commit 只做一件逻辑上的事。不要把“修 Bug”和“新 feature”混在一起。
- 拒绝 update files 或 fix bug 这种无意义描述。应写为 fix(login): 修复密码无法重置的问题。
- 确保不提交 console.log、临时注释或未使用的代码片段。
- 不要跨功能提交​，一个 commit 不要同时包含“新增功能 A”和“修复 Bug B”。
- 新的大修改需要新开一个分支进行修改，然后交给用户手动走Pull Request流程。
- 任何情况下不提用户push，或者创建Pull Request，这些流程应交由用户自行完成。

---

## 8. 工作流程

- 按 `docs/实施计划.md` 的步骤推进，每步以其验收标准为完成条件。
- 提交前本地跑通：pytest、ruff check、ruff format --check、mypy。
- 改动设计时同步更新 `docs/` 中对应文档。
- 不要在默认分支上直接做大改动；提交信息说明做了什么、为什么。
- 不确定澜台接口行为时，以 `docs/澜台Agent接口文档.md` 为准；文档与实际行为不符时，记录下来并与后端同学确认，不要在 Aurix 里硬编码绕过。
