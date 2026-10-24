// 审计回放演示（docs/前端设计.md §5.5）：逐步播放时新节点超出窗口要自动跟随到最后一条。
import { act, render, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const RECORDS = [
  { seq: 1, ts: "2026-03-01T10:00:00+08:00", trace_id: "t1", event: "user_message", data: { text: "给张三转 200 元" } },
  { seq: 2, ts: "2026-03-01T10:00:01+08:00", trace_id: "t1", event: "plan_submitted", data: { nodes: 2 } },
  { seq: 3, ts: "2026-03-01T10:00:02+08:00", trace_id: "t1", event: "operation", data: { status: "EXECUTED" } },
  { seq: 4, ts: "2026-03-01T10:00:03+08:00", trace_id: "t1", event: "reply", data: { kind: "final" } },
];

vi.mock("../chat/src/api", async () => {
  const actual = await vi.importActual<typeof import("../chat/src/api")>("../chat/src/api");
  return {
    ...actual,
    api: {
      ...actual.api,
      trace: async () => ({ records: RECORDS }),
      anchor: async () => null,
    },
  };
});

const { AuditReplay } = await import("../chat/src/components/AuditReplay");
const { useChat } = await import("../chat/src/store");

const scrollTo = vi.fn();

describe("审计回放演示", () => {
  beforeEach(() => {
    scrollTo.mockClear();
    // jsdom 没有实现 Element.scrollTo：只记录调用，布局量恒为 0
    Object.defineProperty(Element.prototype, "scrollTo", { value: scrollTo, writable: true, configurable: true });
    useChat.setState({
      traces: [{ traceId: "t1", at: 0, userText: "给张三转 200 元", kind: "final", plan: null }],
      replay: { open: true, traceId: "t1", focusNode: null },
    });
  });

  afterEach(() => {
    useChat.setState({ replay: { open: false, traceId: null, focusNode: null } });
  });

  it("打开时停在顶部，不滚动", () => {
    render(<AuditReplay />);
    return waitFor(() => expect(document.body.textContent).toContain("原话")).then(() => {
      expect(scrollTo).not.toHaveBeenCalled();
    });
  });

  it("逐步播放时每出现一条新节点都跟随到最后一条", async () => {
    render(<AuditReplay />);
    await waitFor(() => expect(document.body.textContent).toContain("原话"));
    act(() => {
      const btn = [...document.querySelectorAll("button")].find((b) => b.textContent?.includes("逐步播放"));
      if (!btn) throw new Error("没有播放按钮");
      btn.click();
    });
    // 750ms 一条：播放开始后每出现一条都要重新跟到底部
    await waitFor(() => expect(scrollTo.mock.calls.length).toBeGreaterThan(0), { timeout: 4000 });
    const first = scrollTo.mock.calls.length;
    await waitFor(() => expect(scrollTo.mock.calls.length).toBeGreaterThan(first), { timeout: 4000 });
    expect(scrollTo.mock.calls.at(-1)?.[0]).toMatchObject({ behavior: "smooth" });
  });
});
