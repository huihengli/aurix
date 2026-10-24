// 确认应用的 UI 会话与布局模式（docs/前端设计.md §3.2、docs/确认执行器设计.md §6.2）。
//
// UI 会话有两种交付方式：
// - 独立标签页：执行器下发 HttpOnly Cookie `aurix_ui`，脚本读不到它，这里也不用管；
// - 聊天页弹窗（iframe）：跨站 iframe 里的 SameSite=Strict Cookie 不会被带上，所以改用请求头
//   `X-Aurix-UI-Session`。令牌来自 /ui/authorize 的响应体，只存在内存与本标签页的
//   sessionStorage 里：不写 localStorage，关闭标签页即失效。

const KEY = "aurix.confirm.ui";

export type EmbedView = "dialog" | "authorize";

/** 聊天页把本应用当弹窗嵌入时带来 ?embed=…（由执行器根地址重定向透传），否则是独立标签页。 */
export function embedView(): EmbedView | null {
  try {
    const v = new URLSearchParams(location.search).get("embed");
    return v === "dialog" || v === "authorize" ? v : null;
  } catch {
    return null;
  }
}

export function embedded(): boolean {
  return embedView() !== null;
}

let token: string | null = null;
let loaded = false;

/** 当前持有的 UI 会话令牌；没有就返回 null（独立标签页走 Cookie，这里始终是 null）。 */
export function uiSession(): string | null {
  if (loaded) return token;
  loaded = true;
  try {
    token = sessionStorage.getItem(KEY);
  } catch {
    token = null; // 隐私模式或存储被分区禁用：只剩内存，刷新后重来
  }
  return token;
}

export function rememberSession(value: string): void {
  token = value;
  loaded = true;
  try {
    sessionStorage.setItem(KEY, value);
  } catch {
    // 写不了只影响刷新后的续用，本次仍然可用
  }
}

export function forgetSession(): void {
  token = null;
  loaded = true;
  try {
    sessionStorage.removeItem(KEY);
  } catch {
    // 同上
  }
}
