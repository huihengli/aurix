// 确认应用的全部网络请求：只连确认执行器（同源 /ui/*）。
// UI 会话在 HttpOnly Cookie 里，脚本读不到也不保存；令牌只在提交授权的那一次请求里出现。
import { z } from "zod";

const RowSchema = z.object({ label: z.string(), value: z.string(), free_text: z.boolean().default(false) });

export const DialogSchema = z.object({
  confirmation_id: z.string(),
  kind: z.enum(["bank_operation", "agent_action", "plan_approval", "memory_write"]),
  state: z.enum(["awaiting_user", "processing", "closed"]),
  title: z.string(),
  notice: z.string(),
  style: z.string().default("normal"),
  rows: z.array(RowSchema),
  risks: z.array(z.object({ code: z.string(), severity: z.string(), message: z.string() })),
  steps: z.array(z.object({ title: z.string(), rows: z.array(RowSchema), notes: z.array(z.string()) })),
  notes: z.array(z.string()),
  requires_otp: z.boolean(),
  otp_length: z.number().int().positive().default(6),
  otp_hint: z.string().nullable(),
  attempts_left: z.number().nullable(),
  message: z.string().nullable(),
  expires_at: z.string(),
  remaining_seconds: z.number(),
  nonce: z.string().nullable(),
  closed_status: z.string().nullable(),
});
export type Dialog = z.infer<typeof DialogSchema>;
export type Row = z.infer<typeof RowSchema>;

const SessionSchema = z.object({
  authorized: z.boolean(),
  grant_id: z.string().optional(),
  expires_at: z.string().optional(),
  audit_key_id: z.string().optional(),
});
export type UiSession = z.infer<typeof SessionSchema>;

// 授权成功的回执：响应里的 ui_session 不取（Cookie 已由执行器设置），这里也不声明它
const AuthorizedSchema = z.object({
  ok: z.literal(true),
  grant_id: z.string(),
  user_id: z.string(),
  expires_at: z.string(),
  resumed: z.number().int().nonnegative(),
  audit_key_id: z.string(),
});
export type Authorized = z.infer<typeof AuthorizedSchema>;

const ErrorSchema = z.object({ code: z.string(), message: z.string() });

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
    throw new ApiError("NETWORK", "连不上确认执行器，请确认它已启动", 0);
  }
  const body: unknown = await r.json().catch(() => null);
  if (!r.ok) {
    const e = ErrorSchema.safeParse(body);
    throw new ApiError(e.success ? e.data.code : `HTTP_${r.status}`, e.success ? e.data.message : "请求失败", r.status);
  }
  const parsed = schema.safeParse(body);
  if (!parsed.success) throw new ApiError("BAD_RESPONSE", "执行器返回的结构与前端约定不符", r.status);
  return parsed.data;
}

const json = (body: unknown): RequestInit => ({
  method: "POST",
  headers: { "Content-Type": "application/json" },
  body: JSON.stringify(body),
});

export const api = {
  session: () => call(SessionSchema, "/ui/session"),
  authorize: (form: { grant_id: string; agent_token: string; executor_token: string }) =>
    call(AuthorizedSchema, "/ui/authorize", json(form)),
  dialogs: () => call(z.object({ dialogs: z.array(DialogSchema) }), "/ui/dialogs"),
  dialog: (cid: string) => call(DialogSchema, `/ui/dialogs/${encodeURIComponent(cid)}`),
  act: (cid: string, nonce: string, action: "confirm" | "reject" | "close", otp?: string) =>
    call(DialogSchema, `/ui/dialogs/${encodeURIComponent(cid)}/action`, json(otp ? { nonce, action, otp } : { nonce, action })),
};

/** 显示内容的指纹（不含 nonce、倒计时、状态）：变化时锁定确认按钮，防止内容刚换就被连点。 */
export function contentKey(d: Dialog): string {
  return JSON.stringify([d.confirmation_id, d.kind, d.title, d.notice, d.rows, d.risks, d.steps, d.notes, d.requires_otp]);
}
