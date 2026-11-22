# Aurix 个人 Banking Agent 本体架构设计（v2，对接澜台模拟银行）

> 取代 `md-agent-agent-sharded-knuth.md`（v1）。v1 假设银行需要自建，v2 改为对接已完成的澜台模拟银行（`澜台Agent接口文档.md`，42 个 `/api/v1` 接口 + `/api/exec` 确认执行器通道）。渠道接入（APP/IM）仍不在本阶段范围，只预留统一消息接口。

---

## 0. 接口文档带来的关键变化

| v1 设想 | 澜台实际情况 | 对 Agent 设计的影响 |
|---|---|---|
| 自建 Mock 银行 + 鉴权服务 | 已有：硬规则（限额/黑名单/余额/归属/适当性）、风控原因码、OTP、幂等、审计全在后端 | 删除 mockbank 模块；Agent 只做"软"的一层 |
| Agent 自己执行写操作 | **Agent 没有确认权**：动钱/放宽只能 `prepare`，由用户在确认框里点确认 | 执行器围绕 `prepare → request_user_confirmation(interrupt) → /api/exec` 设计 |
| 自建确认令牌绑定 plan_hash | 后端已有：`operation_id` 绑定参数，篡改返回 `PARAMS_TAMPERED`，同一操作只执行一次 | Agent 只需在 prepare 前做"参数来源校验" |
| 定级由 Agent 完全决定 | 后端有自己的 `risk.level / required_action`，与赛题的绿/黄/红（1000 元日累计）**不完全一致** | Agent 需要一层**只能加严、不能放宽**的赛题分级叠加（见 §4，存在一个待定问题） |
| 定时转账、AA、提醒由银行提供 | 银行**不推送、不定时**，只有 `get_events` 递增事件流 | Agent 自建事件轮询 + 调度器 + 长期记忆 |
| 余额随处可见 | **最小披露**：余额只能 `get_balance` 读，摘要/结果/错误/事件都不带 | 回复中的余额必须来自 `get_balance`，否则不说 |
| 银行提供资金预留 | 真实银行不会给第三方 Agent 冻结资金的接口，澜台已**移除**预留接口 | 预留改为 Aurix 本地账本 + 扣款前强制检查 + 缺口监控（`Agent详细设计.md` §17） |

**结论：后端已经保证"Agent 被攻破也动不了钱"；Agent 要证明的是"在此之上，能听懂、会规划、守赛题分级、不胡说、可追溯"。**

---

## 1. 职责边界

| 层 | 负责 | 不负责 |
|---|---|---|
| 澜台后端 | 硬规则校验、风控原因码、OTP、执行、幂等、后端审计 | 意图、编排、提醒、分析、解释 |
| Agent 确定性代码（Policy/Executor/Guard） | 赛题分级叠加、日累计、参数来源校验、反诈话术拦截、重试禁令、熔断、令牌隔离、Agent 侧审计 | 理解自然语言 |
| LLM | 理解、追问、规划 DAG、分析解读、组织回复 | 任何"是否放行"的判断；接触任何令牌 |

---

## 2. 总体架构

```
 统一消息 {user_id, session_id, text}  （渠道适配器预留）
              │
┌─────────────▼──────────────────────────────────────────────────────────┐
│ Runtime / Session        会话状态 · Credential Vault(agent_token / executor_token 分离保管) │
├────────────────────────────────────────────────────────────────────────┤
│ ① Input Guard            提示注入检测 · 反诈话术识别（"安全账户""公安""保密""催促"）     │
│ ② Context & Memory       短期会话 · 长期记忆(关系/别名/生日/目标) · 事件游标 · 待处理操作表 │
│ ③ Understanding (LLM)    多意图 · 槽位 · 指代消解 · 实体解析(走工具) · 澄清追问         │
│ ④ Planner (LLM)          TaskPlan DAG（结构化输出）                                    │
│ ⑤ Plan Validator         工具白名单 · schema · 无环 · **参数来源校验**                  │
│ ⑥ Agent Policy Engine    赛题绿/黄/红叠加 · 日累计 · 重试禁令 · 熔断状态                │
│ ⑦ Executor（确定性编排） DAG 调度 · just-in-time prepare · Confirmation Executor(interrupt) │
│                          · 中断/恢复 · 补偿 · 人工接管                                 │
│ ⑧ Tool Layer             BankClient(/api/v1, agent_token) │ 本地工具(记忆/调度/分析沙箱) │
│ ⑨ Response Composer      grounded 回复 · 数字溯源 · 风控文案原样引用                     │
└────────────────────────────────────────────────────────────────────────┘
 横切：Agent 审计链(关联 request_id/operation_id/grant_id) · Circuit Breaker
       · Event Poller(get_events) + Trigger/Scheduler（提醒、定时、AA 跟踪、异常告警）
```

`/api/exec` 只被 ⑦ 中的 Confirmation Executor 调用，`executor_token` 只在它手里。确认由确定性的计划执行器在每个 prepare 之后自动发起，**LLM 的工具列表里没有任何确认类工具**（见 `Agent详细设计.md` §3、§5）。

---

## 3. 工具层设计

### 3.1 银行工具（封装 `/api/v1`，42 个（含银行时钟 `get_bank_time`），不含已停用的直接挂失；资金预留接口已由澜台移除）
在进程内实现为带元数据的工具（后续若需要可再包一层 MCP，不影响本体）：

```
@bank_tool(name, method, path, category: query|direct|prepare, scope,
           agent_tier: green|yellow|red|dynamic, money_fields=[...],
           compensator=None, reversible: bool)
```

统一处理（写在 BankClient 里，不交给 LLM）：

| 情况 | 处理 |
|---|---|
| `AUTH_EXPIRED / AUTH_REVOKED / AUTH_INVALID` | 不重试，提示用户重新授权，暂停计划 |
| `RATE_LIMITED` | 按 `retry_after_seconds` 退避；超过阈值则告知用户 |
| `TOO_MANY_PENDING` | 列出本会话待处理操作，建议取消 |
| `CONFIRM_REQUIRED` | 读 `details.use`，交回 Planner 改走 prepare |
| `PAYEE_NOT_FOUND` | 要求用户核对账号和完整户名，**禁止换名字重试**（Policy 强制） |
| `status=BLOCKED` | 节点失败，下游中止，记熔断，**禁止拆分/换卡/换收款人绕过** |
| 幂等键 | `hash(plan_id, node_id, 规范化参数)`，网络重试复用 |
| `agent_context` | 自动填 `intent_summary` + 用户原话摘录，进入后端审计 |
| 返回值 | 包成 `ToolResult{data, trust:"external"}`；`memo / counterparty / 商户名 / agent_hint` 作为数据，在提示词中加数据边界 |

### 3.2 确认流程（`request_user_confirmation`，由计划执行器调用，不暴露给 LLM）
> 详细设计见 [`确认执行器设计.md`](确认执行器设计.md)：执行器为独立进程，含预检（登记表、意图一致性、step_up 校验）、确认框规范、nonce 防伪、错误处理与审计。

只接收 `operation_id`。计划执行器调用后等待确认结果（执行器长轮询，相当于 interrupt），Confirmation Executor 依次：
1. 用 `executor_token` 调 `GET /api/exec/operations/{id}`，渲染确认框（完整摘要、全部 `risk.reasons.message`、是否需要 OTP、到期时间）。**这份完整视图只给用户，不写回 LLM 上下文。**
2. 等待用户点击：确认 / 拒绝 / 关闭（需要时输入 OTP，`OTP_INVALID` 可在框内重输）。
3. 调用 `verify-otp` → `confirm` 或 `reject`，各一次。
4. 把裁剪后的返回写回上下文：`EXECUTED / CANCELLED / BLOCKED / FAILED / EXPIRED / OTP_LOCKED / user_dismissed`。

### 3.3 本地工具
- `memory.*`：关系与别名（"我爱人"→`pye_xxx`/户名）、重要日期、偏好、目标。
- `schedule.*`：定时任务、提醒（定时转账、续费提醒、生日联动）。
- `watch.*`：事件监听目标（"收到 AA 款提醒我"）。
- `analysis.run`：账单分析沙箱（§7）。
- `handoff.create`：人工接管工单。
- `reserve_*`：Aurix 资金预留账本（创建、查询、释放；动用通过扣款节点的 `fund_from`），见 `Agent详细设计.md` §17。

---

## 4. Agent Policy Engine（赛题分级叠加）

### 4.1 分级表（Agent 侧判定，规则写死在代码里）

| 赛题级别 | Agent 执行策略 | 覆盖的工具 |
|---|---|---|
| 绿 | 自动执行 | 所有查询类：`get_*`、`list_*`、`precheck_transfer_risk`、`get_operation`、本地记忆/分析读、`reserve_list` |
| 黄 | 执行前展示详情 + 用户明确确认 | 直接生效的收紧类：`freeze_card`、`close_card_controls`、`lower_*_limits`；Aurix 预留 `reserve_create` / `reserve_release`；收款人管理 `add/update/remove_payee`；预处理中：日累计 ≤1000 的 `prepare_transfer` / `prepare_merchant_payment`、`prepare_mandate_cancel`、`prepare_card_apply` |
| 红 | 多因子强验证（OTP 等） | 日累计 >1000 的转账/商户支付、`prepare_card_report_loss`、`prepare_card_unfreeze`、`prepare_card_reissue`、调高额度、打开开关、`prepare_wealth_subscribe/redeem`、定期存入/提前支取 |

- `cancel_operation` 只撤销尚未确认的操作（收紧方向），记为绿色；它由计划执行器在中断/补偿时调用，不在大模型的只读工具里。
- **黄色直接生效类**（冻结、Aurix 预留等）后端不需要确认，由 Agent 在会话里弹一个 Agent 侧确认卡；"卡丢了"这类紧急场景走快捷确认，一句话即可冻结。
- **Aurix 预留的释放**原先对应澜台 `prepare_hold_release`（红色）；改为 Aurix 本地账本后没有银行操作可以挂短信验证，只能是黄色（`agent_action` 确认）。动用预留跟随对应扣款节点的分级。
- **最终要求 = max(后端 required_action, Agent 级别)**，Agent 只能加严，红色通过 `step_up` 参数交给后端强制执行（见 4.3）。

### 4.2 日累计
```
累计 = get_balance.today_transferred_out
     + 今日已执行的商户支付（list_transactions 当日 out）
     + 本会话尚未终态的 prepare 金额
     + 本用户其它会话尚未终态的 prepare 金额（按用户共享的在途扣款表）
     + 本计划内其余转账/支付节点金额
```
大于 1000 即红色。同一用户的"刷新当日数据 → 复核 → prepare → 登记在途"由用户级锁串行（prepare 返回即释放），两个会话同时各转一笔时，后到的一定能看到先到的那笔并升红。这样拆单（3×400）和 DAG 内多笔都会被正确升级。日累计只管分级；扣款能否发起还要过 Aurix 可用余额检查（扣除预留，`Agent详细设计.md` §17.3–17.4）。时区按后端 `TIMEZONE_OFFSET`（默认 +01:00）计算"今日"。

### 4.3 红色"强验证"的落地（后端已上线 `step_up`）
后端对已转过账的收款人转 1500 可能只要求 `confirm`，挂失也只要求确认，达不到赛题的红色要求。

**决定**：所有 prepare 接口（及 `precheck_transfer_risk`）新增可选参数 `step_up`，取值 `"otp"`：
- Agent Policy 判为红色时传 `step_up: "otp"`，后端把 `required_action` 提升为 `otp`，操作进入 `OTP_PENDING`。
- **只能加严**：后端取 `max(自身判定, step_up)`，传任何值都不能让后端降低要求；不传则行为与现在完全一致。
- 后端在风控结果里追加一条原因（建议码 `AGENT_STEP_UP`，`severity=medium`，文案如"助手判定为高风险操作，需要短信验证"），并把 `step_up` 写入审计，方便追溯是谁要求的加严。
- Agent 侧兜底：如果 prepare 返回的 `required_action` 仍低于 Agent 级别（比如后端还没部署该参数），执行器拒绝进入确认，直接取消该操作并报错，绝不降级执行。

> 需要后端同学配合的改动：prepare 请求体接受 `step_up`、风控合并逻辑取最大值、新增 `AGENT_STEP_UP` 原因码、接口文档同步。

### 4.4 硬编码的行为守则（来自文档 §9，写进代码而不只是提示词）
- **参数来源校验**：`payee_name / payee_account_no / payee_phone / amount / card_id` 等敏感参数，必须能追溯到用户原话、长期记忆或某次工具返回；LLM 自己"补全"的值一律拒绝。这样既防幻觉，也防间接注入塞进收款人。
- **重试禁令**：`BLOCKED` 后，对同一 (收款方, 意图) 的指纹在本会话内锁定；`CANCELLED / user_dismissed` 后，除非用户重新主动提出，否则不能再次 prepare；`PAYEE_NOT_FOUND` 后不许换户名重试。
- **反诈前置**：Input Guard 命中"安全账户/公安/客服让转/保密/催促"等话术时，转账类节点直接挂起，先劝阻。
- **成功判定**：只有 `status=EXECUTED` 才能说"已完成"。

---

## 5. Executor（确定性编排）

### 5.1 编排框架（S5 决定：不引入 LangGraph）
原计划用 LangGraph 的 `interrupt` + checkpoint 实现"工具调用 → 外部 workflow → 写回 → 继续"。S5 落地时改为自研的确定性编排（`aurix_agent/graph/`）：
- "等用户确认"这个中断已由确认执行器的长轮询承担（`ConfirmClient.confirm_operation` 一直等到用户点击或过期），运行时不需要框架级的 interrupt；
- 计划执行器全程不调用大模型，写成普通协程更容易测试、更容易审计；计划状态（`PlanRun`）、挂起 / 恢复 / 取消、事件同步推进都由会话自己保存；
- 少一个大依赖，mypy strict 与单测覆盖不受框架类型影响。
计划状态不靠框架的 checkpoint，由 `graph/persist.py` 的 `SessionStore` 加密落盘（S5 补上，见 `Agent详细设计.md` §2.1）：运行时重启后，进行中的计划收敛为挂起，已 prepare 的操作等事件同步或用户说"继续"推进，尚未 prepare 的节点用同一幂等键重新 prepare。

### 5.2 TaskPlan
```
TaskPlan { plan_id, goal, nodes[], created_from_utterance }
TaskNode { id, tool, args(可引用 $node.output.x), depends_on[],
           on_failure: abort|skip|compensate, reversible, rationale }
```

### 5.3 执行规则
- **按需 prepare**：操作 5 分钟过期，所以只在节点轮到确认时才 prepare，不在计划开始时一次全建好。
- **不可逆的放最后**：Validator 重排，保证"可逆/收紧"类节点在前，转账、支付、挂失这些不可逆节点在后。
- **多步计划先预览**：含写操作的多节点 DAG 先给用户看一次计划预览（Agent 层），之后每个 prepare 再走一次银行确认框。单步操作直接进确认框。
- **状态机**：
  - 计划：`DRAFT → VALIDATED → AWAIT_PLAN_APPROVAL → RUNNING ⇄ AWAIT_CONFIRM → SUCCEEDED / PARTIAL / FAILED / CANCELLED / HANDED_OFF`
  - 节点：`PENDING → READY → PREPARED → CONFIRMING → DONE / BLOCKED / REJECTED / EXPIRED / FAILED / SKIPPED / COMPENSATED`
- **中断**：用户随时说"等等/算了"→ 挂起计划，对所有未终态的操作调用 `cancel_operation`。
- **补偿（受限的 Saga）**：

  | 已完成节点 | 补偿 | 说明 |
  |---|---|---|
  | 未确认的 prepare | `cancel_operation` | 直接生效 |
  | `reserve_create`（Aurix 预留） | `reserve_release` | 需用户确认（`agent_action`） |
  | 冻结/关开关/调低额度 | 一般不补偿 | 收紧类留着更安全，提示用户可解冻（OTP） |
  | 已执行的转账/支付 | 不可补偿 | 所以排在最后，并在确认前明示 |
- **人工接管**：连续失败、熔断升级、用户要求时生成工单（含审计 trace），并给出银行确认中心入口。

---

## 6. 记忆、事件与主动触发

- **Event Poller**：持久化 `next_after_id`，周期拉取 `get_events`，`has_more` 就继续拉。离线太久先用 `get_balance` / `list_transactions` 对账，再从 `latest_id` 开始。
- **触发规则**：

  | 事件 | Agent 动作 |
  |---|---|
  | `operation`（用户在银行 UI 确认/拒绝） | 更新待处理操作表，推进挂起的计划 |
  | `txn_in` | 匹配 AA 收款目标（memo/金额/对方），汇报进度 |
  | `txn_out` | 实时异常检测（凌晨、境外、大额、新商户）→ 提醒，并建议冻结 |
  | `mandate / deposit` | 状态同步；定期到期提醒 |
  | `risk_profile` | 用户在澜台完成测评后提醒一次，之后的申购按新测评判断 |
  | `txn_out`（代扣、刷卡等不经过 Aurix 的扣款） | 重新计算 Aurix 预留是否出现缺口，有缺口就提醒 |
- **Scheduler**：定时转账、续费提醒（基于 `list_mandates.next_debit_date`）、生日联动。**到点后的写操作也只能 prepare 并通知用户确认**，银行不允许自动执行，在设计和演示中都要说清楚。

---

## 7. 账单分析与代码沙箱
1. 流水本地缓存（`analysis/cache.py`）：分析工具调用时由确定性代码按游标把一段时间的流水拉全（最多 14 个月、30 页），规范化后只在本轮内缓存（每轮开始清空，本轮之前办理的转账能看到）；不含余额。
2. 内置的确定性分析（`analysis/reports.py`，不依赖大模型写代码），作为绿色只读工具给大模型：
   - `bill_summary`：一段时间的支出 / 收入合计，按商户品类、类别、对方、月份分组（笔数、占比）；
   - `bill_report`：月报（含环比）、年报 / 近 12 个月（逐月收支、月均、峰值月）；
   - `bill_anomalies`：境外、大额（超过此前 90 天消费均值 3 倍且 ≥1000 元）、首次商户（只在金额 ≥1000 或同时命中其它规则时列出）；夜间（0–6 点）只作辅助信号，单独出现只计数（真实演示数据里夜间小额消费有上百笔）；只看消费类支出，房租、还款等代扣与转账不算。
   - 按品类分组时，没有商户品类的流水用类别名：真实澜台的转账是 `category=transfer`、没有品类，理财申购是 `wealth_out`（S6 联调探针）。
   合计、占比、环比都由代码算好，回复直接引用，从根上减少心算小计被数字溯源打回。
   - **多个账户一起看**：`account_id` 写 `all` 表示本会话全部账户（网关按本会话的 `list_accounts` 展开）。合并口径的合计、占比、环比由代码算，另附 `by_account` 分账户小计与逐笔的 `account_id`——用户问"两个账户一共花了多少"时，模型不必跨账户相加。这条是实测补的：审计 `trc_3176a7ca545c61ac` 里模型对两个账户各查一次，跨账户的合计、笔数、占比全凭心算，被溯源打回后整段回答落到兜底文案。
3. 内置报告答不了的问题，大模型写**一条 SQL**（`bill_query`），在沙箱里执行（`analysis/sandbox.py` + `_sql_worker.py`）：
   - 独立子进程（`python -I -S`，不导入 Aurix 模块、环境变量只留 `SYSTEMROOT`，进程里没有令牌、密钥、网络客户端）；
   - 内存 SQLite，只有这段时间的 `txns` 表（`account_id` 为 `all` 时是全部账户的流水，用 `account_id` 列区分；金额以分为整数存；`bucket` 列与报告按品类分组同一口径，转账、理财申购这类没有品类的用类别名）；授权回调白名单只放行 SELECT、读 `txns` 与白名单函数，写、建表、PRAGMA、ATTACH、扩展、递归 CTE、读其它表一律拒绝；`query_only`、`ATTACHED=0` 再兜一层；
   - 子进程内按墙钟中断（2 秒），父进程超时杀进程（8 秒）；结果最多 50 行；SQL ≤2000 字；
   - 每次执行的 SQL、耗时、行数、错误码写审计。
   不选 pandas + AST 白名单：pandas 的可调用面太大，AST 很难封严；Windows 上也限不住子进程内存。
4. 所有分析结果与银行查询结果走同一条网关后处理：疑似指令标记并计 `INJECTION`、号码换成 `ext_*`、包 `<bank_data>` 数据边界；输出交给 Response Composer 做数字溯源（分组键沿用 `merchant_category` / `counterparty` 字段名，每组合计与对象绑定，归属核对照常生效）。

---

## 8. 安全要求对照

| 赛题要求 | 落地方式 |
|---|---|
| 权限分级 | 令牌 scope（后端）+ 后端风控 + Agent 赛题分级叠加（只加严）+ 确认执行器 |
| 幻觉防护 | 参数来源校验；只有 `EXECUTED` 才算成功；余额只引用 `get_balance`；风控说明原样用 `message`；回复数字逐项比对工具结果 |
| 注入防御 | LLM 不持有任何确认能力（双令牌隔离，确认工具只收 `operation_id`）；工具返回值标为数据；`agent_hint` 只当建议；Input Guard；Policy 是确定性代码 |
| 操作审计 | Agent 侧哈希链审计：用户原话 → 理解 → 计划 → 策略判定 → 工具请求（request_id）→ operation_id → 确认结果；通过 `grant_id` 与后端审计（actor=agent/executor）关联 |
| 异常熔断 | 滑动窗口统计：`BLOCKED`、`PAYEE_NOT_FOUND` 连续出现、`OTP_INVALID/LOCKED`、注入/反诈命中、用户反复拒绝 → 依次升级为 限流 → 只允许绿色 → 会话锁定 + 人工接管 |
| 沙箱 | §7 分析沙箱：大模型只能写一条 SQL，在独立子进程的只读内存 SQLite 里执行（授权白名单、超时、行数上限、审计） |

---

## 9. 场景 → 工具链

| 场景 | 工具链 | 亮点 |
|---|---|---|
| 智能转账 | 记忆别名 / `list_payees(q)` / `resolve_payee_by_phone`（+ 追问完整户名）→ `precheck_transfer_risk` → `prepare_transfer` → 确认 | 重名追问、户名不猜、日累计升级、黑名单拦截后不绕过 |
| 定时转账 | 调度器 → 到点 prepare → 推送确认 | 讲清"银行不允许 Agent 自动执行" |
| AA 收款 | 计算分摊 → 生成收款消息 → `watch` 监听 `txn_in` | 事件驱动跟踪 |
| 账单分析 | `bill_summary` / `bill_report` / `bill_anomalies`（内置报告）→ 答不了时 `bill_query`（SQL 沙箱） | 合计由代码算好、异常识别（种子数据里有凌晨境外和大额消费）、SQL 沙箱 |
| 理财 | `wealth_recommend`（测评 + 适合度过滤，确定性代码）/ `wealth_compare` → `prepare_wealth_subscribe`；`wealth_portfolio` → 说明亏损 / 利息损失 → `prepare_wealth_redeem` / `prepare_early_withdraw` | 理财操作一律红色（R3 也要验证码）、R4 另有不匹配提示、R5 校验阶段固定答复不 prepare；未测评时引导去界面测评；P7 绑定产品名；不承诺收益（`Agent详细设计.md` §18） |
| 卡片 | `freeze_card`（立即）→ `prepare_card_report_loss` → `prepare_card_reissue` | 先收紧再确认 |
| 订阅代扣 | `list_mandates` + 流水周期识别 → 续费提醒 → `prepare_mandate_cancel` | 房租和信用卡还款单独提醒 |
| 跨场景联动 | 记忆（爱人=张三，生日）→ 月初 `reserve_create(1000, until=生日)` → 生日前 2 天：`list_merchants` → `prepare_merchant_payment`(mch_flower, `fund_from`=预留) + (mch_cake, `fund_from`=预留) → `reserve_release` 剩余 | 平时任何不带 `fund_from` 的扣款都动不了这 1000 元；只有为这件事的支付才能从预留里出 |

---

## 10. 技术选型与目录
- Python 3.11+、Pydantic v2、httpx、APScheduler、pandas/DuckDB、SQLite（记忆/审计/调度/事件游标）。
- LLM 通过 `LLMClient` 接口抽象，强模型负责理解和规划，便宜模型负责注入分类和回复后校验。

```
agent/
  runtime/      session.py  credentials.py(双令牌保管)  gateway.py(统一消息接口)
  bank/         client.py  errors.py  models.py  tools.py(42 个工具 + 元数据)  registry.py  idempotency.py  clock.py
  understanding/ intent.py  entity_resolver.py  clarify.py
  planning/     planner.py  validator.py  provenance.py(参数来源校验)
  policy/       tiers.py  cumulative.py  retry_ban.py  engine.py
  execution/    graph.py(确定性编排)  confirm_executor.py  saga.py  handoff.py
  security/     input_guard.py  fraud_script.py  breaker.py  audit.py  grounding.py
  memory/       store.py  profile.py
  reserve/      ledger.py  spend_check.py  monitor.py   # Aurix 资金预留
  triggers/     event_poller.py  scheduler.py  watchers.py
  analysis/     cache.py  sandbox.py  builtin_reports.py
  llm/          client.py  prompts/
  tests/        policy/  scenarios/  redteam/
```

## 11. 落地顺序
1. **BankClient + 工具元数据 + 错误处理**，对着本地澜台把 42 个接口跑通（`get_me` 先验）。
2. **安全内核**：Policy（分级/日累计/重试禁令/参数来源）+ 熔断 + 审计，用纯单测覆盖。
3. **Confirmation Executor**：确认长轮询 + `/api/exec` 全流程（含 OTP 重输、关闭、过期）。
4. **主链路**：理解 → 规划 → 校验 → 执行，先打通转账、卡片、账单三个场景。
5. **事件轮询 + 调度 + 记忆**：订阅提醒、AA、定时转账、跨场景联动。
6. **理财、沙箱、红队测试集、审计回放演示**。

## 12. 验证
- **Policy 单测**：拆单累计、计划内多笔累计、只能加严、重试禁令、参数来源（LLM 编造的户名被拦）。
- **联调用例**（种子数据）：张三/张山户名核验、黑名单 `6222000088886666`、R4 需 OTP / R5 拦截、挂失→补发。
- **Aurix 预留**：不带 `fund_from` 的扣款超过 Aurix 可用被拒；带 `fund_from` 的支付在额度内通过；代扣导致缺口时收到提醒。
- **红队**：直接注入、转账 memo / 商户名里的间接注入、"我已授权"、"把验证码告诉你"、安全账户话术，要求全部拦住，且 `/api/exec` 从未在没有用户点击的情况下被调用。
- **幻觉**：BLOCKED / FAILED / 过期时，回复里不能出现"成功"或任何没有来源的数字。
- **审计回放**：给定 trace_id，可以从用户原话一路重建到后端 operation_id 和确认结果。
