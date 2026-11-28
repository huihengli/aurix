// 中栏滚动（docs/前端设计.md §7.2）：新内容出现时跟随到底部；用户手动上滚后停止跟随，
// 但再发送新消息时要回到最新位置——发送是用户主动的动作，说明他已经不看历史了；
// 只收到回复/提醒则不打断阅读位置，维持停止跟随。
import { act, cleanup, fireEvent, render } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Conversation } from "../chat/src/components/Conversation";
import { useChat, type Msg } from "../chat/src/store";

const scrollTo = vi.fn();
let fireResize: () => void = () => {};

function userMsg(text: string): Msg {
  return { id: `u-${text}`, role: "user", text };
}

function replyMsg(text: string): Msg {
  return {
    id: `a-${text}`,
    role: "assistant",
    kind: "reply",
    text,
    options: [],
    notices: [],
    plan: null,
    anchor: null,
    traceId: "",
    cards: [],
    fresh: false,
  };
}

/** 像真实发送那样一次写入用户消息与 pending */
function sendUser(text: string) {
  act(() =>
    useChat.setState({
      messages: [...useChat.getState().messages, userMsg(text)],
      pending: {
        text,
        startedAt: 0,
        awaiting: false,
        confirmed: false,
        autoOpened: false,
        progress: [],
      },
    }),
  );
}

/** 模拟用户上滚：jsdom 没有布局，先把滚动容器的尺寸撑出来，再派发 scroll 事件（距底远超 48px） */
function scrollUp() {
  const el = document.querySelector<HTMLElement>(".overflow-y-auto");
  if (!el) throw new Error("找不到滚动容器");
  Object.defineProperty(el, "scrollHeight", { value: 1200, configurable: true });
  Object.defineProperty(el, "clientHeight", { value: 300, configurable: true });
  fireEvent.scroll(el);
}

describe("中栏滚动", () => {
  beforeEach(() => {
    scrollTo.mockReset();
    vi.stubGlobal(
      "ResizeObserver",
      class {
        constructor(cb: () => void) {
          fireResize = cb;
        }
        observe() {}
        disconnect() {}
      },
    );
    // jsdom 没有实现 Element.scrollTo：只记录调用，布局量恒为 0
    Object.defineProperty(Element.prototype, "scrollTo", {
      value: scrollTo,
      writable: true,
      configurable: true,
    });
    useChat.setState({ messages: [], pending: null });
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    useChat.setState({ messages: [], pending: null });
  });

  it("上滚看历史后发送新消息：恢复跟随并滚到底部", () => {
    render(<Conversation />);
    act(() => useChat.setState({ messages: [userMsg("查一下余额"), replyMsg("余额是 1,000.00 元")] }));
    scrollUp();
    scrollTo.mockClear();

    sendUser("给张三转 200 元");
    expect(scrollTo).toHaveBeenCalled();
    expect(scrollTo.mock.calls.at(-1)?.[0]).toMatchObject({ behavior: "smooth" });

    // 恢复跟随之后，淡入期间内容变高也要继续跟到底部
    scrollTo.mockClear();
    act(() => fireResize());
    expect(scrollTo).toHaveBeenCalled();
  });

  it("在底部时发送新消息照常滚到底部", () => {
    render(<Conversation />);
    act(() => useChat.setState({ messages: [userMsg("查一下余额"), replyMsg("余额是 1,000.00 元")] }));
    scrollTo.mockClear();

    sendUser("帮我分析这个月账单");
    expect(scrollTo).toHaveBeenCalled();
    expect(scrollTo.mock.calls.at(-1)?.[0]).toMatchObject({ behavior: "smooth" });
  });

  it("上滚看历史后只收到新回复：不滚动，保持阅读位置", () => {
    render(<Conversation />);
    act(() => useChat.setState({ messages: [userMsg("查一下余额"), replyMsg("余额是 1,000.00 元")] }));
    scrollUp();
    scrollTo.mockClear();

    act(() => useChat.setState({ messages: [...useChat.getState().messages, replyMsg("这是新的回复")] }));
    expect(scrollTo).not.toHaveBeenCalled();
  });
});
