// 一键授权（docs/确认执行器设计.md §3.1）：确认应用只认自己打开的那个同源窗口发来的结果；
// 回调页只把结果发给同源 opener、授权码只提交一次、用完就从地址栏抹掉。
import { act, cleanup, fireEvent, render, waitFor } from "@testing-library/react";
import { StrictMode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { api } from "../confirm/src/api";
import { Authorize } from "../confirm/src/Authorize";
import { readConnectResult, sendConnectResult } from "../confirm/src/connect";
import { ConnectCallback } from "../confirm/src/ConnectCallback";
import { forgetSession, uiSession } from "../confirm/src/session";

const AUTHORIZED = {
  ok: true as const,
  grant_id: "grt_x",
  user_id: "usr_001",
  expires_at: "2026-11-24T20:00:00+01:00",
  resumed: 0,
  audit_key_id: "k1",
  ui_session: "ui_abc",
};
const OK = { source: "aurix-connect", ok: true, authorized: AUTHORIZED };
const win = () => ({ postMessage: vi.fn() }) as unknown as Window & { postMessage: ReturnType<typeof vi.fn> };
const message = (data: unknown, source: Window | null, origin = location.origin) =>
  new MessageEvent("message", { data, origin, source: source as MessageEventSource | null });

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  forgetSession();
  Object.defineProperty(window, "opener", { value: null, configurable: true, writable: true });
  history.replaceState(null, "", "/");
});

describe("结果的来源核对", () => {
  it("只认自己打开的窗口、同源、结构正确的消息", () => {
    const popup = win();
    // jsdom 不允许把普通对象当 MessageEvent.source，这里直接给事件对象
    const e = (data: unknown, source: unknown, origin = location.origin) => ({ data, source, origin }) as MessageEvent;
    expect(readConnectResult(e(OK, popup), popup)).toEqual({ ok: true, authorized: AUTHORIZED });
    expect(readConnectResult(e(OK, win()), popup)).toBeNull();
    expect(readConnectResult(e(OK, popup), null)).toBeNull();
    expect(readConnectResult(e(OK, popup, "http://localhost:8100"), popup)).toBeNull();
    expect(readConnectResult(e({ ...OK, source: "other" }, popup), popup)).toBeNull();
    expect(readConnectResult(e({ source: "aurix-connect", ok: true }, popup), popup)).toBeNull();
  });

  it("回传的目标源写死为自己，绝不用 *", () => {
    const opener = win();
    sendConnectResult(opener, { ok: true, authorized: AUTHORIZED });
    expect(opener.postMessage).toHaveBeenCalledWith(OK, location.origin);
  });
});

describe("授权接入页", () => {
  it("没启用一键授权时只有手工粘贴，且不再要求授权编号", () => {
    const { queryByText, container } = render(<Authorize onDone={() => undefined} />);
    expect(queryByText("连接澜台")).toBeNull();
    expect([...container.querySelectorAll("input")].map((i) => i.name)).toEqual(["agent_token", "executor_token"]);
  });

  it("点连接澜台后收到自己窗口的结果：保存会话并报授权成功；别的窗口的消息不理", async () => {
    history.replaceState(null, "", "/?embed=authorize");
    const popup = window; // jsdom 里唯一能当 MessageEvent.source 的窗口
    const open = vi.spyOn(window, "open").mockReturnValue(popup);
    const onAuthorized = vi.fn();
    const { getByText, findByText } = render(<Authorize connect onDone={() => undefined} onAuthorized={onAuthorized} />);
    fireEvent.click(getByText("连接澜台"));
    expect(open.mock.calls[0]?.[0]).toBe("/ui/authorize/start");
    expect(String(open.mock.calls[0]?.[2])).not.toContain("noopener"); // 加了就收不到结果
    act(() => void window.dispatchEvent(message(OK, null)));
    act(() => void window.dispatchEvent(message(OK, popup, "http://evil.test")));
    expect(onAuthorized).not.toHaveBeenCalled();
    expect(uiSession()).toBeNull();
    act(() => void window.dispatchEvent(message(OK, popup)));
    await findByText("授权成功");
    expect(onAuthorized).toHaveBeenCalledTimes(1);
    expect(uiSession()).toBe("ui_abc");
  });

  it("弹窗被浏览器拦下时说明原因", () => {
    history.replaceState(null, "", "/?embed=authorize");
    vi.spyOn(window, "open").mockReturnValue(null);
    const { getByText, getByRole } = render(<Authorize connect onDone={() => undefined} />);
    fireEvent.click(getByText("连接澜台"));
    expect(getByRole("alert").textContent).toContain("允许弹窗");
  });
});

describe("回调页", () => {
  it("授权码只提交一次、立刻从地址栏抹掉，结果交给 opener，自己不留会话", async () => {
    const opener = win();
    Object.defineProperty(window, "opener", { value: opener, configurable: true });
    history.replaceState(null, "", "/ui/authorize/callback?code=c1&state=s1");
    const complete = vi.spyOn(api, "completeConnect").mockResolvedValue(AUTHORIZED);
    const { findByText } = render(
      <StrictMode>
        <ConnectCallback />
      </StrictMode>,
    );
    await findByText("授权成功");
    expect(complete).toHaveBeenCalledTimes(1);
    expect(complete).toHaveBeenCalledWith({ code: "c1", state: "s1", cookie: false });
    expect(location.search).toBe("");
    expect(opener.postMessage).toHaveBeenCalledWith(OK, location.origin);
    expect(uiSession()).toBeNull();
  });

  it("没有 opener（独立标签页）时才用 Cookie", async () => {
    history.replaceState(null, "", "/ui/authorize/callback?code=c1&state=s1");
    const complete = vi.spyOn(api, "completeConnect").mockRejectedValue(new Error("x"));
    render(<ConnectCallback />);
    await waitFor(() => expect(complete).toHaveBeenCalledWith({ code: "c1", state: "s1", cookie: true }));
  });

  it("用户取消：不调用执行器，把取消告诉 opener", async () => {
    const opener = win();
    Object.defineProperty(window, "opener", { value: opener, configurable: true });
    history.replaceState(null, "", "/ui/authorize/callback?error=access_denied&state=s1");
    const complete = vi.spyOn(api, "completeConnect");
    const { findByText } = render(<ConnectCallback />);
    await findByText("没有完成授权");
    expect(complete).not.toHaveBeenCalled();
    expect(opener.postMessage.mock.calls[0]?.[0]).toMatchObject({ ok: false });
  });
});
