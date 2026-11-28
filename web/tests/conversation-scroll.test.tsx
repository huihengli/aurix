// 中栏滚动（docs/前端设计.md §7.2）：新内容出现时跟随到底部；用户手动上滚后停止跟随并浮出
// 「回到最新」按钮，但再发送新消息时要回到最新位置——发送是用户主动的动作，说明他已经不看
// 历史了；只收到回复/提醒则不打断阅读位置，维持停止跟随。点按钮同样回到最新位置。
import { act, cleanup, fireEvent, render, waitFor } from "@testing-library/react";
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

/** 把滚动容器撑出布局量：jsdom 没有布局，不撑出来就永远算"在最新位置" */
function stretchScroller() {
  const el = document.querySelector<HTMLElement>(".overflow-y-auto");
  if (!el) throw new Error("找不到滚动容器");
  Object.defineProperty(el, "scrollHeight", { value: 1200, configurable: true });
  Object.defineProperty(el, "clientHeight", { value: 300, configurable: true });
  return el;
}

/** 模拟用户上滚：距底远超 48px，应停止跟随并浮出「回到最新」 */
function scrollUp() {
  fireEvent.scroll(stretchScroller());
}

const jumpButton = () => document.querySelector<HTMLButtonElement>('button[title="滚动到最新对话位置"]');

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

  it("跟随状态下发送新消息：平滑滚到最新位置", () => {
    render(<Conversation />);
    act(() => useChat.setState({ messages: [userMsg("查一下余额"), replyMsg("余额是 1,000.00 元")] }));
    // jsdom 没有布局：撑出尺寸表示"发送后不在最新位置"，验证发送路径本身会平滑滚动
    stretchScroller();
    scrollTo.mockClear();

    sendUser("帮我分析这个月账单");
    expect(scrollTo).toHaveBeenCalled();
    expect(scrollTo.mock.calls.at(-1)?.[0]).toMatchObject({ behavior: "smooth" });
  });

  it("上滚看历史后只收到新回复：不滚动，保持阅读位置，按钮仍浮出", () => {
    render(<Conversation />);
    act(() => useChat.setState({ messages: [userMsg("查一下余额"), replyMsg("余额是 1,000.00 元")] }));
    scrollUp();
    expect(jumpButton()).toBeTruthy();
    scrollTo.mockClear();

    act(() => useChat.setState({ messages: [...useChat.getState().messages, replyMsg("这是新的回复")] }));
    expect(scrollTo).not.toHaveBeenCalled();
    expect(jumpButton()).toBeTruthy();
  });

  it("在最新位置时按钮不显示；上滚后浮出，点击滚回底部并恢复跟随（按钮收起）", async () => {
    const { getByRole, queryByRole } = render(<Conversation />);
    act(() => useChat.setState({ messages: [userMsg("查一下余额"), replyMsg("余额是 1,000.00 元")] }));
    expect(queryByRole("button", { name: "回到最新" })).toBeNull();

    scrollUp();
    expect(getByRole("button", { name: "回到最新" })).toBeTruthy();
    scrollTo.mockClear();

    fireEvent.click(getByRole("button", { name: "回到最新" }));
    expect(scrollTo.mock.calls.at(-1)?.[0]).toMatchObject({ behavior: "smooth" });
    // 恢复跟随（follow=true）后按钮条件不成立，退出动画结束后从 DOM 移除
    await waitFor(() => expect(queryByRole("button", { name: "回到最新" })).toBeNull());
  });
});
