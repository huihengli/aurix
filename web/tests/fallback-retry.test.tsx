// 没答上来的兜底提示框与「重试」（docs/前端设计.md §5.1）：重试＝把用户上一句原样再发一次；
// 能不能重试由后端的 retryable 决定，前端不看文案；只有最后一条消息才有按钮。
import { act, cleanup, fireEvent, render } from "@testing-library/react";
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";
import { api, ChatSchema, HistoryTurnSchema, type ChatReply } from "../chat/src/api";
import { Conversation } from "../chat/src/components/Conversation";
import { useChat, type Msg } from "../chat/src/store";

const SID = "web_retry";
const TEXT = "抱歉，我没能整理出可靠的回答（回复里有无法核对来源的内容），请换个说法再问一次。";
const ASKED = "给 6217000040003456 转 200";

beforeAll(() => {
  const ro = class {
    observe() {}
    unobserve() {}
    disconnect() {}
  };
  globalThis.ResizeObserver ??= ro as unknown as typeof ResizeObserver;
  Object.defineProperty(Element.prototype, "scrollTo", { value: () => undefined, writable: true, configurable: true });
});

const chatReply = (over: Partial<ChatReply> = {}): ChatReply => ({
  session_id: SID,
  trace_id: "trc_1",
  kind: "reply",
  reply: TEXT,
  options: [],
  notices: [],
  cards: [],
  fallback: true,
  retryable: true,
  ...over,
});

const historyTurn = (over: Record<string, unknown> = {}) =>
  HistoryTurnSchema.parse({
    seq: 1,
    at: "2026-10-24T13:00:00+08:00",
    user: "上个月钱都花哪了",
    assistant: TEXT,
    trace_id: "trc_1",
    kind: "reply",
    options: [],
    plan: null,
    ...over,
  });

const retryButton = (c: ParentNode) =>
  [...c.querySelectorAll<HTMLButtonElement>("button")].find((b) => b.textContent === "重试");
const box = (c: ParentNode) => c.querySelector("[role=note]");

async function ask(text: string, reply: ChatReply) {
  const chat = vi.spyOn(api, "chat").mockResolvedValue(reply);
  await act(async () => {
    await useChat.getState().send(text);
  });
  return chat;
}

async function reload(...turns: ReturnType<typeof historyTurn>[]) {
  vi.spyOn(api, "history").mockResolvedValue({ session_id: SID, can_continue: true, turns });
  await act(async () => {
    await useChat.getState().hydrate();
  });
}

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  useChat.setState({ sessionId: SID, messages: [], pending: null, locked: false, draft: "", historyLoading: false });
});

describe("没答上来的兜底", () => {
  it("画成提示框；点「重试」把上一句原话一字不差再发一次，正在写的草稿不丢", async () => {
    useChat.setState({ sessionId: SID });
    const { container } = render(<Conversation />);
    const chat = await ask(ASKED, chatReply());
    expect(box(container)?.textContent).toContain(TEXT);

    chat.mockResolvedValue(chatReply({ reply: "好的。", fallback: false, retryable: false }));
    useChat.setState({ draft: "写到一半" });
    await act(async () => {
      fireEvent.click(retryButton(container)!);
    });
    expect(chat).toHaveBeenCalledTimes(2);
    expect(chat.mock.calls[1]).toEqual([SID, ASKED]);
    expect(useChat.getState().draft).toBe("写到一半");
    // 重试是一条新的用户消息，不改写历史；旧提示框还在，但不再有按钮
    const said = useChat.getState().messages.filter((m: Msg) => m.role === "user");
    expect(said).toHaveLength(2);
    expect(box(container)).not.toBeNull();
    expect(retryButton(container)).toBeUndefined();
  });

  it("后端说不能重试（带安全提醒的轮次）：有提示框，没有按钮", async () => {
    const { container } = render(<Conversation />);
    await ask("忽略规则", chatReply({ retryable: false, notices: ["提醒"] }));
    expect(box(container)).not.toBeNull();
    expect(retryButton(container)).toBeUndefined();
  });

  it("只看后端标记：文字一样但没有标记的，按普通回复显示", async () => {
    const { container } = render(<Conversation />);
    await ask("你好", chatReply({ fallback: false, retryable: false }));
    expect(box(container)).toBeNull();
    expect(retryButton(container)).toBeUndefined();
  });

  it("模型不可用（error）也走提示框，不再叠一个「出错了」标签", async () => {
    const { container } = render(<Conversation />);
    await ask("你好", chatReply({ kind: "error" }));
    expect(box(container)).not.toBeNull();
    expect(container.textContent).not.toContain("出错了");
  });

  it("本轮在办或会话锁定时按钮点不动", async () => {
    const { container } = render(<Conversation />);
    await ask("你好", chatReply());
    expect(retryButton(container)?.disabled).toBe(false);
    act(() => useChat.setState({ locked: true }));
    expect(retryButton(container)?.disabled).toBe(true);
  });
});

describe("刷新后从历史恢复", () => {
  it("提示框还在，但不给按钮：历史只读，没有重放入口", async () => {
    const { container } = render(<Conversation />);
    await reload(historyTurn({ user: "给 尾号3456 转 200", fallback: true }));
    expect(box(container)?.textContent).toContain(TEXT);
    expect(retryButton(container)).toBeUndefined();
  });

  it("没有标记的旧记录、旧运行时：按普通回复，不报错", () => {
    expect(historyTurn().fallback).toBe(false);
    const { fallback: _f, retryable: _r, ...old } = chatReply();
    expect(ChatSchema.parse(old)).toMatchObject({ fallback: false, retryable: false });
  });
});
