// 选项按钮只在这一轮有效（docs/前端设计.md §5.1）：气泡里的「活期账户 / 储蓄账户」这类按钮
// 点了只是把选项文字作为一条用户消息发出去，所以它必须跟着那一轮一起过期——同一段对话里只有
// 最后一条消息的选项还能点；新的一句发出或新的回复到达之后，旧气泡上的按钮就只是历史记录。
import { cleanup, fireEvent, render } from "@testing-library/react";
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";
import { api } from "../chat/src/api";
import { Conversation } from "../chat/src/components/Conversation";
import { MessageView } from "../chat/src/components/MessageView";
import { useChat, type Msg } from "../chat/src/store";

beforeAll(() => {
  // jsdom 没有 ResizeObserver，也没有 Element.scrollTo：对话区要跟随滚动，这里只求能量出来
  const ro = class {
    observe() {}
    unobserve() {}
    disconnect() {}
  };
  globalThis.ResizeObserver ??= ro as unknown as typeof ResizeObserver;
  Object.defineProperty(Element.prototype, "scrollTo", {
    value: () => undefined,
    writable: true,
    configurable: true,
  });
});

const ask = (id: string, options: string[], text = "请选择账户"): Msg => ({
  id,
  role: "assistant",
  kind: "ask",
  text,
  options,
  notices: [],
  cards: [],
  plan: null,
  anchor: null,
  traceId: "trc_1",
  fresh: false,
});

const user = (id: string, text: string): Msg => ({ id, role: "user", text });

const OLD = ["活期账户（尾号1001）", "储蓄账户（尾号2002）"];
const NOW = ["查看本月账单", "查看上月账单"];

const button = (scope: ParentNode, text: string) =>
  [...scope.querySelectorAll<HTMLButtonElement>("button")].find((b) => b.textContent === text);

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  useChat.setState({ messages: [], pending: null, locked: false, sessionId: "web_opt", draft: "" });
});

describe("选项按钮跟着这一轮过期", () => {
  it("只有最后一条消息的选项可点，更早那一轮的两个都点不动", () => {
    const chat = vi.spyOn(api, "chat").mockResolvedValue({
      session_id: "web_opt",
      trace_id: "trc_2",
      kind: "reply",
      reply: "好的。",
      options: [],
      notices: [],
      cards: [],
      fallback: false,
      retryable: false,
    });
    useChat.setState({
      sessionId: "web_opt",
      messages: [ask("m1", OLD), user("m2", "1"), ask("m3", [], "已转账 200.00 元"), ask("m4", NOW)],
      pending: null,
      locked: false,
    });
    const { container } = render(<Conversation />);

    const stale = OLD.map((o) => button(container, o));
    const fresh = NOW.map((o) => button(container, o));
    expect(stale.every((b) => b?.disabled === true)).toBe(true);
    expect(fresh.every((b) => b?.disabled === false)).toBe(true);

    // 点旧的不发任何请求，点新的才把选项文字发出去
    fireEvent.click(stale[0] as HTMLButtonElement);
    expect(chat).not.toHaveBeenCalled();
    fireEvent.click(fresh[0] as HTMLButtonElement);
    expect(chat).toHaveBeenCalledTimes(1);
    expect(chat.mock.calls[0]?.[1]).toBe(NOW[0]);
  });

  it("用户发出新的一句之后，上一条提问的按钮立刻不可点", () => {
    useChat.setState({ sessionId: "web_opt", messages: [ask("m1", OLD)], pending: null, locked: false });
    const { container, rerender } = render(<Conversation />);
    expect(button(container, OLD[0] as string)?.disabled).toBe(false);

    // 这一轮过去了：新的一句进来（回复还没回来时也一样）
    useChat.setState({ messages: [ask("m1", OLD), user("m2", OLD[0] as string)] });
    rerender(<Conversation />);
    expect(button(container, OLD[0] as string)?.disabled).toBe(true);
  });

  it("单独渲染一条消息时默认不算当前这一轮", () => {
    const m = ask("m1", OLD);
    const { container, rerender } = render(<MessageView m={m} />);
    expect(button(container, OLD[0] as string)?.disabled).toBe(true);
    rerender(<MessageView m={m} current />);
    expect(button(container, OLD[0] as string)?.disabled).toBe(false);
  });

  it("会话锁定或本轮在办时，连最后一条的选项也不可点", () => {
    const m = ask("m1", OLD);
    useChat.setState({ messages: [m], pending: null, locked: true });
    const { container, rerender } = render(<MessageView m={m} current />);
    expect(button(container, OLD[0] as string)?.disabled).toBe(true);

    useChat.setState({
      locked: false,
      pending: {
        text: OLD[0] as string,
        startedAt: Date.now(),
        awaiting: false,
        confirmed: false,
        autoOpened: false,
        progress: [],
      },
    });
    rerender(<MessageView m={m} current />);
    expect(button(container, OLD[0] as string)?.disabled).toBe(true);
  });
});
