// 右侧详情面板（docs/前端UIUX优化方案v2.md §3.2）：默认关、三个标签、
// 面板关着时来了新计划只在开关上亮提示点，不自动弹出。
import { cleanup, fireEvent, render } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { api, type ChatReply, type PlanView } from "../chat/src/api";
import { DetailPanel } from "../chat/src/components/DetailPanel";
import { useChat } from "../chat/src/store";

const PLAN: PlanView = {
  plan_id: "p1",
  status: "awaiting_confirmation",
  max_tier: "red",
  needs_plan_approval: false,
  order: [],
  nodes: [],
  cumulative: null,
};

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  useChat.setState({
    consoleOpen: false,
    panelTab: "plan",
    panelHint: null,
    traces: [],
    lastPlan: null,
    messages: [],
    pending: null,
    locked: false,
    replay: { open: false, traceId: null, focusNode: null },
  });
});

describe("详情面板", () => {
  it("关着时不渲染任何东西", () => {
    const { container } = render(<DetailPanel />);
    expect(container.textContent).toBe("");
  });

  it("切到审计标签，点一轮打开审计回放", () => {
    useChat.setState({
      consoleOpen: true,
      traces: [{ traceId: "t1", at: 0, userText: "给张三转 200", kind: "final", plan: null }],
    });
    const { getByRole, getByText } = render(<DetailPanel />);
    fireEvent.click(getByRole("tab", { name: "审计" }));
    expect(useChat.getState().panelTab).toBe("audit");
    fireEvent.click(getByText("给张三转 200"));
    expect(useChat.getState().replay).toMatchObject({ open: true, traceId: "t1" });
  });

  it("熔断时安全标签上有提示点，关闭按钮收起面板", () => {
    useChat.setState({ consoleOpen: true, locked: true, panelTab: "security" });
    const { getByRole, getByLabelText } = render(<DetailPanel />);
    expect(getByRole("tab", { name: "安全" }).querySelector(".bg-red")).not.toBeNull();
    fireEvent.click(getByLabelText("关闭详情面板"));
    expect(useChat.getState().consoleOpen).toBe(false);
  });
});

describe("面板提示点", () => {
  const reply = (over: Partial<ChatReply>): ChatReply =>
    ({ kind: "plan", reply: "方案如下", options: [], notices: [], plan_view: PLAN, anchor: null, trace_id: "t9", ...over }) as ChatReply;

  it("面板关着时来了新计划：亮最高分级的提示点，不自动打开", async () => {
    vi.spyOn(api, "chat").mockResolvedValue(reply({}));
    vi.spyOn(api, "conversations").mockResolvedValue({ authorized: true, conversations: [] });
    await useChat.getState().send("给李四转 1500");
    expect(useChat.getState().consoleOpen).toBe(false);
    expect(useChat.getState().panelHint).toBe("red");
  });

  it("打开面板后提示点清掉；面板开着时不再亮", async () => {
    useChat.setState({ panelHint: "yellow" });
    useChat.getState().openPanel("plan");
    expect(useChat.getState().panelHint).toBeNull();
    vi.spyOn(api, "chat").mockResolvedValue(reply({}));
    vi.spyOn(api, "conversations").mockResolvedValue({ authorized: true, conversations: [] });
    await useChat.getState().send("再来一次");
    expect(useChat.getState().panelHint).toBeNull();
  });
});
