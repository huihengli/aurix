// 一键授权（docs/确认执行器设计.md §3.1）：确认应用打开澜台授权窗口，回调页把结果交回来。
//
// UI 会话只经同源 postMessage 交付：发送方写死目标源，接收方核对来源与"就是我打开的那个窗口"。
// 不用轮询领取——运行时与本机其它进程也能轮询，浏览器的同源检查它们绕不过去。
import { z } from "zod";
import { AuthorizedSchema, type Authorized } from "./api";

export const START_PATH = "/ui/authorize/start";
export const CALLBACK_PATH = "/ui/authorize/callback";
const SOURCE = "aurix-connect";

const ResultSchema = z.union([
  z.object({ source: z.literal(SOURCE), ok: z.literal(true), authorized: AuthorizedSchema }),
  z.object({ source: z.literal(SOURCE), ok: z.literal(false), message: z.string() }),
]);
export type ConnectResult = { ok: true; authorized: Authorized } | { ok: false; message: string };

/** 打开澜台授权窗口；返回 null 表示被浏览器拦下。必须保留 opener，不能加 noopener。 */
export function openConnectWindow(): Window | null {
  return window.open(START_PATH, "aurix-connect", "popup,width=600,height=900");
}

/** 只认自己打开的那个窗口、且此刻是同源页面发来的结果。 */
export function readConnectResult(e: MessageEvent, popup: Window | null): ConnectResult | null {
  if (popup === null || e.source !== popup || e.origin !== location.origin) return null;
  const r = ResultSchema.safeParse(e.data);
  if (!r.success) return null;
  return r.data.ok ? { ok: true, authorized: r.data.authorized } : { ok: false, message: r.data.message };
}

/** 回调页：把结果交给打开它的确认应用。目标源写死为自己，别的页面收不到。 */
export function sendConnectResult(opener: Window, result: ConnectResult): void {
  opener.postMessage({ source: SOURCE, ...result }, location.origin);
}

export interface CallbackParams {
  code: string;
  state: string;
}

/** 取出授权码后立刻从地址栏与历史里抹掉。没有授权码（用户取消）时返回 null。 */
export function takeCallbackParams(): CallbackParams | null {
  const q = new URLSearchParams(location.search);
  history.replaceState(null, "", location.pathname);
  const code = q.get("code");
  const state = q.get("state");
  return code && state ? { code, state } : null;
}
