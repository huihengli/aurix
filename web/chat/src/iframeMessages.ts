// 执行器（iframe 里的确认应用）发回聊天的消息：已加载、授权完成、还有几个确认在等、
// 内容高度。这里只管解析与放行判定：来源必须是嵌的那个执行器源（跨源消息谁都能发，必须核对
// origin），载荷必须是执行器自己的标记。消息里没有金额、对方、编号与 nonce，解析出来也不会有。
import { EXECUTOR_URL } from "./api";

export const EXECUTOR_ORIGIN = new URL(EXECUTOR_URL).origin;

export type ConfirmEvent =
  | { kind: "ready" }
  | { kind: "authorized"; fresh: boolean }
  | { kind: "idle" }
  | { kind: "dialogs"; count: number }
  | { kind: "height"; px: number };

export function readConfirmMessage(origin: string, data: unknown): ConfirmEvent | null {
  if (origin !== EXECUTOR_ORIGIN) return null;
  if (typeof data !== "object" || data === null) return null;
  const msg = data as { source?: unknown; type?: unknown; count?: unknown; px?: unknown; fresh?: unknown };
  if (msg.source !== "aurix-confirm") return null;
  if (msg.type === "ready") return { kind: "ready" };
  // fresh：用户刚提交令牌成功（打开弹窗时发现本来就有授权，则不是）
  if (msg.type === "authorized") return { kind: "authorized", fresh: msg.fresh === true };
  if (msg.type === "idle") return { kind: "idle" };
  if (msg.type === "dialogs" && typeof msg.count === "number") {
    return { kind: "dialogs", count: msg.count };
  }
  // 只接受合理区间的高度，避免异常值把弹窗撑爆
  if (msg.type === "height" && typeof msg.px === "number" && msg.px > 0 && msg.px < 4000) {
    return { kind: "height", px: Math.ceil(msg.px) };
  }
  return null;
}
