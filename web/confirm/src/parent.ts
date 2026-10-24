// 嵌入模式只向父页（聊天页）报状态：已加载、有没有待确认的框、是否已完成授权、内容高度。
// 不带金额、对方、编号、nonce——聊天页本来就看不到这些，消息里也不给。
import { embedded } from "./session";

export type ParentEvent =
  | { type: "ready" }
  // fresh：这次是用户刚提交令牌成功的（区别于"打开时发现执行器本来就有授权"）
  | { type: "authorized"; fresh?: boolean }
  | { type: "dialogs"; count: number }
  // 一条待确认的都不剩了（结果卡片也收起了）：父页据此把弹窗收起来
  | { type: "idle" }
  // 内容高度：跨源拿不到布局，只能由页面自己量了报上去，父页据此把弹窗撑到刚好，
  // 免得里面出现第二条滚动条
  | { type: "height"; px: number };

/**
 * 把消息发给谁。优先用浏览器给出的真实祖先源（`ancestorOrigins`，Chrome/Edge 有）：
 * 构建时写死的 `__CHAT_ORIGIN__` 一旦和实际打开的聊天页地址不一致，浏览器会静默丢掉消息，
 * 父页就会误以为"连不上执行器"。拿不到祖先源时（Firefox 等）才退回构建时常量。
 */
function targetOrigin(): string {
  const loc = window.location as Location & { ancestorOrigins?: DOMStringList };
  const top = loc.ancestorOrigins && loc.ancestorOrigins.length ? loc.ancestorOrigins[0] : "";
  return top || __CHAT_ORIGIN__;
}

export function toParent(event: ParentEvent): void {
  if (!embedded() || window.parent === window) return;
  // 目标源写死为实际父页，不用 "*"：别的页面就算嵌了也收不到消息
  window.parent.postMessage({ source: "aurix-confirm", ...event }, targetOrigin());
}
