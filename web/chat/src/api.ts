// 聊天页的全部网络请求：只连运行时（同源）。没有令牌、验证码、UI 会话，也不连执行器。
// 每个响应先过 zod：结构变了立即报错，不静默显示错的内容。
import { z } from "zod";

const Tier = z.enum(["green", "yellow", "red"]);

export const PlanViewSchema = z.object({
  plan_id: z.string(),
  status: z.string(),
  max_tier: Tier,
  needs_plan_approval: z.boolean(),
  order: z.array(z.string()),
  nodes: z.array(
    z.object({
      id: z.string(),
      tool: z.string(),
      depends_on: z.array(z.string()),
      fund_from: z.string().nullable(),
      for_each: z.boolean(),
      tier: Tier.nullable(),
      required: z.string().nullable(),
      step_up: z.string().nullable(),
      confirm: z.string().nullable(),
      irreversible: z.boolean(),
      runs: z.array(
        z.object({
          key: z.string(),
          status: z.string(),
          display: z.record(z.string(), z.string()),
          // 写操作办成后才有（运行时 graph/state.py run_view）：executed = 澜台 EXECUTED，
          // changed / unchanged = 直接生效接口的 changed。结果字段是白名单，不含余额
          effect: z.enum(["executed", "changed", "unchanged"]).optional(),
          result: z.record(z.string(), z.string()).optional(),
        }),
      ),
    }),
  ),
  cumulative: z
    .object({
      before: z.string(),
      plan: z.string(),
      after: z.string(),
      threshold: z.string(),
      red: z.boolean(),
    })
    .nullable(),
});
export type PlanView = z.infer<typeof PlanViewSchema>;
export type PlanNodeView = PlanView["nodes"][number];

export const AnchorSchema = z
  .object({
    runtime_seq: z.number().nullable().optional(),
    executor_key_id: z.string().nullable().optional(),
    checkpoint_seq: z.number().nullable().optional(),
    checkpoint_hash: z.string().nullable().optional(),
    runtime_head: z.string().optional(),
    runtime_size: z.number().optional(),
  })
  .passthrough();
export type Anchor = z.infer<typeof AnchorSchema>;

export const ReplyKind = z.enum([
  "reply",
  "ask",
  "plan",
  "final",
  "locked",
  "auth",
  "handoff",
  "error",
  // 确定性角色边界（ingress/scope.py）：这一轮不调大模型
  "off_scope",
  "identity",
]);
export type ReplyKind = z.infer<typeof ReplyKind>;

// 服务卡片（运行时 compose/cards.py）：数字直接取自本轮工具结果，不经大模型。
// 逐张校验：认不出的卡片丢掉，不让整条回复因为一张卡片失败
const Money = z.string().regex(/^-?\d{1,12}(\.\d{1,2})?$/);
const Percent = z.string().regex(/^-?\d{1,5}(\.\d)?%$/);

export const BalanceCardSchema = z.object({
  type: z.literal("balance"),
  account_tail: z.string().regex(/^\d{4}$/).optional(),
  account_name: z.string().max(12).optional(),
  balance: Money.optional(),
  available: Money.optional(),
  today_transferred_out: Money.optional(),
  daily_remaining: Money.optional(),
  daily_limit: Money.optional(),
});

export const BillCardSchema = z.object({
  type: z.literal("bill"),
  account_tail: z.string().regex(/^\d{4}$/).optional(),
  account_name: z.string().max(12).optional(),
  period: z.string(),
  from: z.string().optional(),
  to: z.string().optional(),
  income: Money,
  expense: Money,
  net: Money.optional(),
  categories: z.array(z.object({ label: z.string(), total: Money, share: Percent.optional() })),
  months: z.array(z.object({ month: z.string(), income: Money, expense: Money })).optional(),
  previous: z
    .object({ period: z.string(), expense: Money, change_pct: Percent.optional() })
    .optional(),
  partial: z.boolean().optional(),
});

/** 自动存钱计划卡（docs/自动存钱设计.md §7）：目标、已攒、每期、下一期与截止日 */
export const SavingsCardSchema = z.object({
  type: z.literal("savings"),
  account_tail: z.string().regex(/^\d{4}$/).optional(),
  account_name: z.string().max(12).optional(),
  purpose: z.string().max(12).optional(),
  target: Money,
  saved: Money,
  per_amount: Money.optional(),
  installments: z.number().int().min(1).max(366).optional(),
  cadence_days: z.number().int().min(1).max(30).optional(),
  next_date: z.string().optional(),
  deadline: z.string().optional(),
  status: z.enum(["active", "at_risk", "completed", "expired", "cancelled"]).optional(),
});

export const ServiceCardSchema = z.discriminatedUnion("type", [
  BalanceCardSchema,
  BillCardSchema,
  SavingsCardSchema,
]);
export type ServiceCard = z.infer<typeof ServiceCardSchema>;

/** 逐张解析：不认识或不合格的卡片丢掉 */
const Cards = z
  .array(z.unknown())
  .optional()
  .transform((xs) =>
    (xs ?? []).flatMap((x) => {
      const r = ServiceCardSchema.safeParse(x);
      return r.success ? [r.data] : [];
    }),
  );

export const ChatSchema = z.object({
  session_id: z.string(),
  trace_id: z.string(),
  // 未知 kind 不整包失败：catch 成 reply，避免「结构不符」盖住正文
  kind: ReplyKind.catch("reply"),
  reply: z.string(),
  options: z.array(z.string()),
  notices: z.array(z.string()),
  plan_view: PlanViewSchema.nullable().optional(),
  anchor: AnchorSchema.nullable().optional(),
  cards: Cards,
  // 这一轮没答上来（固定兜底文案）：画成提示框；retryable 时带「重试」
  fallback: z.boolean().default(false),
  retryable: z.boolean().default(false),
});
export type ChatReply = z.infer<typeof ChatSchema>;

const ErrorSchema = z.object({ code: z.string(), message: z.string() });

const StatusSchema = z.object({
  bank_time: z.string(),
  authorized: z.boolean(),
  grant_id: z.string().nullable(),
  expires_at: z.string().nullable(),
  // 授权探活（运行时每三十秒用 Agent 令牌向澜台核对一次"这枚令牌还认不认"）：用户在澜台撤销
  // 授权后内存里的令牌不会消失，只看 authorized 会一直显示"已授权"。下面这三个值都表示澜台已判定失效。
  auth_state: z.enum(["ok", "unknown", "expired", "revoked", "invalid"]).default("unknown"),
  auth_error: z.string().nullable().default(null),
  auth_checked_at: z.string().nullable().default(null),
  // 确认执行器探活（运行时每几秒探一次）：进程在不在、它还认不认这次授权接入。
  // 缺省按"在"处理（旧运行时没有这两个字段）：顶栏不该因为拿不到字段就说执行器挂了
  executor_online: z.boolean().default(true),
  executor_linked: z.boolean().default(true),
  // 本次启动用的是临时加密密钥（没有 REF_VAULT_KEY）：重启后历史与断点都读不出来
  vault_key_ephemeral: z.boolean().default(false),
});
export type Status = z.infer<typeof StatusSchema>;
export type AuthState = Status["auth_state"];

/** 澜台已经判定这次授权失效（撤销 / 过期 / 无效）：只能重新接入，不能靠"再试一次"。 */
export function authLost(status: Pick<Status, "auth_state"> | null | undefined): boolean {
  const s = status?.auth_state;
  return s === "revoked" || s === "expired" || s === "invalid";
}

const UserOutboxSchema = z.object({
  messages: z.array(
    z.object({ kind: z.string(), text: z.string(), options: z.array(z.string()).default([]) }),
  ),
});
const SessionOutboxSchema = z.object({ messages: z.array(z.string()) });
// 只有"是否在等确认"与类型，不含金额、对方、nonce
export const ProgressStepSchema = z.object({
  seq: z.number().nullable().optional(),
  event: z.string(),
  detail: z.string(),
});
export type ProgressStep = z.infer<typeof ProgressStepSchema>;

const SessionStateSchema = z.object({
  awaiting_confirmation: z.boolean(),
  kind: z.enum(["bank", "agent"]).nullable(),
  // 这一轮是否还在处理：刷新/切走时那个页面拿不到回复，只能靠它接着等（旧运行时缺省为否）
  turn_in_progress: z.boolean().default(false),
  // 当前/最近一轮的审计步骤摘要（harness 式步骤条），可缺省兼容旧运行时
  progress: z.array(ProgressStepSchema).optional().default([]),
});

// 对话历史（只读回看）：后端返回的都是用户当时看到的文字，已脱敏、已渲染成尾号
export const ConversationSchema = z.object({
  session_id: z.string(),
  created_at: z.string(), // 银行时区
  updated_at: z.string(),
  expires_at: z.string(),
  turns: z.number(),
  summary: z.string(),
  can_continue: z.boolean(), // 这段对话的运行状态还在不在（历史 3 天、状态快照 24 小时）
});
export type Conversation = z.infer<typeof ConversationSchema>;

const ConversationsSchema = z.object({
  authorized: z.boolean(),
  conversations: z.array(ConversationSchema),
});

export const PlanBriefSchema = z.object({
  plan_id: z.string(),
  status: z.string(),
  max_tier: Tier,
});
export type PlanBrief = z.infer<typeof PlanBriefSchema>;

export const HistoryTurnSchema = z.object({
  seq: z.number(),
  at: z.string(), // 银行时区
  user: z.string(),
  assistant: z.string(),
  trace_id: z.string().nullable(),
  kind: z.string().nullable(),
  options: z.array(z.string()),
  plan: PlanBriefSchema.nullable(),
  // 与 /chat 的 plan_view 同源的脱敏预览；旧记录可能没有
  plan_view: PlanViewSchema.nullable().optional(),
  cards: Cards,
  fallback: z.boolean().default(false), // 旧记录没有这个字段：按普通回复显示
});
export type HistoryTurn = z.infer<typeof HistoryTurnSchema>;

const HistorySchema = z.object({
  session_id: z.string(),
  turns: z.array(HistoryTurnSchema),
  can_continue: z.boolean(),
});
export type History = z.infer<typeof HistorySchema>;

export const AuditRecordSchema = z.object({
  seq: z.number(),
  ts: z.string(),
  trace_id: z.string().nullable(),
  event: z.string(),
  data: z.record(z.string(), z.unknown()),
  prev: z.string().optional(),
  hash: z.string().optional(),
  source: z.string().optional(), // 运行时 / 执行器（缺口 #6 合并后才有）
});
export type AuditRecord = z.infer<typeof AuditRecordSchema>;

export class ApiError extends Error {
  constructor(
    readonly code: string,
    message: string,
    readonly status: number,
  ) {
    super(message);
  }
}

async function call<T>(schema: z.ZodType<T, z.ZodTypeDef, unknown>, path: string, init?: RequestInit): Promise<T> {
  let r: Response;
  try {
    r = await fetch(path, { credentials: "same-origin", cache: "no-store", ...init });
  } catch {
    throw new ApiError("NETWORK", "连不上 Aurix 运行时，请确认它已启动", 0);
  }
  const body: unknown = await r.json().catch(() => null);
  if (!r.ok) {
    const e = ErrorSchema.safeParse(body);
    throw new ApiError(e.success ? e.data.code : "HTTP_" + r.status, e.success ? e.data.message : "请求失败", r.status);
  }
  const parsed = schema.safeParse(body);
  if (!parsed.success) throw new ApiError("BAD_RESPONSE", "运行时返回的结构与前端约定不符", r.status);
  return parsed.data;
}

export const api = {
  chat: (session_id: string, text: string, signal?: AbortSignal) =>
    call(ChatSchema, "/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ session_id, text }),
      signal,
    }),
  status: () => call(StatusSchema, "/status"),
  userOutbox: () => call(UserOutboxSchema, "/outbox"),
  sessionState: (sid: string) => call(SessionStateSchema, `/sessions/${encodeURIComponent(sid)}/state`),
  sessionOutbox: (sid: string) => call(SessionOutboxSchema, `/sessions/${encodeURIComponent(sid)}/outbox`),
  // 历史是只读的：没有删除、没有"从这里继续执行"，也没有任何确认入口
  conversations: (limit = 10) => call(ConversationsSchema, `/sessions?limit=${limit}`),
  history: (sid: string, limit = 200) =>
    call(HistorySchema, `/sessions/${encodeURIComponent(sid)}/history?limit=${limit}`),
  anchor: () => call(AnchorSchema, "/audit/anchor"),
  trace: (id: string) =>
    call(z.object({ records: z.array(AuditRecordSchema) }), `/audit/trace/${encodeURIComponent(id)}`),
};

/** 执行器根地址（执行器把它重定向到确认页）。聊天页只能"链接"过去，不能请求它。 */
export const EXECUTOR_URL: string = __EXECUTOR_URL__;
