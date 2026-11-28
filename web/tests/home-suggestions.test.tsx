// 首屏预设（docs/前端UIUX优化方案v2.md §4.1）：并排几个场景 + 更多；展开可收回；只填不发；展开不把页面往上顶。
import { act, cleanup, fireEvent, render, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Composer } from "../chat/src/components/Composer";
import { Conversation } from "../chat/src/components/Conversation";
import { EmptyState } from "../chat/src/components/EmptyState";
import { allPrompts, HOME_SCENARIOS, SCENARIOS } from "../chat/src/scenarios";
import { useChat } from "../chat/src/store";

const send = vi.fn();
const realSend = useChat.getState().send;

beforeEach(() => {
  send.mockReset();
  useChat.setState({ draft: "", messages: [], pending: null, locked: false, status: null, send });
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  useChat.setState({ draft: "", messages: [], pending: null, send: realSend });
});

describe("首屏场景行", () => {
  it("只并排显示前几个场景，其余在「更多」里；输入框里不再有「场景」按钮", () => {
    const { getByRole, queryByRole } = render(<EmptyState />);
    for (const s of SCENARIOS.slice(0, HOME_SCENARIOS)) expect(getByRole("button", { name: s.title })).toBeTruthy();
    for (const s of SCENARIOS.slice(HOME_SCENARIOS)) expect(queryByRole("button", { name: s.title })).toBeNull();
    expect(getByRole("button", { name: "更多" })).toBeTruthy();
    expect(queryByRole("button", { name: "场景" })).toBeNull();
  });

  it("点一下展开、再点收回，都不动用户已经打的字", async () => {
    useChat.setState({ draft: "我自己打的字" });
    const { getByRole, queryByText, getByText } = render(<EmptyState />);
    const first = SCENARIOS[0]!;
    const chip = getByRole("button", { name: first.title });
    fireEvent.click(chip);
    expect(chip.getAttribute("aria-expanded")).toBe("true");
    expect(getByText(first.examples[0]!)).toBeTruthy();
    fireEvent.click(chip);
    expect(chip.getAttribute("aria-expanded")).toBe("false");
    await waitFor(() => expect(queryByText(first.examples[0]!)).toBeNull());
    expect(useChat.getState().draft).toBe("我自己打的字");
  });

  it("展开着一个时点另一个：换成另一个场景的示例", () => {
    const { getByRole, getByText, queryByText } = render(<EmptyState />);
    fireEvent.click(getByRole("button", { name: SCENARIOS[0]!.title }));
    fireEvent.click(getByRole("button", { name: SCENARIOS[1]!.title }));
    expect(getByText(SCENARIOS[1]!.examples[0]!)).toBeTruthy();
    expect(queryByText(SCENARIOS[0]!.examples[0]!)).toBeNull();
  });

  it("点示例只填输入框，不发送", () => {
    const { getByRole, getByText } = render(<EmptyState />);
    fireEvent.click(getByRole("button", { name: SCENARIOS[1]!.title }));
    fireEvent.click(getByText(SCENARIOS[1]!.examples[1]!));
    expect(useChat.getState().draft).toBe(SCENARIOS[1]!.examples[1]);
    expect(send).not.toHaveBeenCalled();
  });
});

describe("预设弹框", () => {
  it("左侧列出全部分类，点分类换右侧预设；点一条填进输入框并关闭，不发送", async () => {
    const { getByRole, queryByRole } = render(<EmptyState />);
    fireEvent.click(getByRole("button", { name: "更多" }));
    const dialog = getByRole("dialog", { name: "预设提示词" });
    const tabs = within(dialog).getAllByRole("tab");
    expect(tabs.map((t) => t.textContent)).toEqual(SCENARIOS.map((s) => s.title));

    const last = SCENARIOS[SCENARIOS.length - 1]!;
    fireEvent.click(tabs[tabs.length - 1]!);
    for (const p of allPrompts(last)) expect(within(dialog).getByRole("button", { name: p })).toBeTruthy();
    const pick = last.more[0]!;
    fireEvent.click(within(dialog).getByRole("button", { name: pick }));
    expect(useChat.getState().draft).toBe(pick);
    expect(send).not.toHaveBeenCalled();
    await waitFor(() => expect(queryByRole("dialog")).toBeNull());
  });

  it("展开着某个场景时打开「更多」，直接落在这个分类上", () => {
    const { getByRole } = render(<EmptyState />);
    fireEvent.click(getByRole("button", { name: SCENARIOS[2]!.title }));
    fireEvent.click(getByRole("button", { name: "更多" }));
    expect(getByRole("tab", { selected: true }).textContent).toBe(SCENARIOS[2]!.title);
  });

  it("上下键换分类且焦点跟着走；Esc 关闭，焦点回到「更多」", async () => {
    const { getByRole, queryByRole } = render(<EmptyState />);
    const more = getByRole("button", { name: "更多" });
    fireEvent.click(more);
    const tabs = within(getByRole("dialog")).getAllByRole("tab");
    expect(document.activeElement).toBe(tabs[0]);
    fireEvent.keyDown(tabs[0]!, { key: "ArrowUp" });
    expect(document.activeElement).toBe(tabs[tabs.length - 1]);
    fireEvent.keyDown(tabs[tabs.length - 1]!, { key: "Escape" });
    expect(document.activeElement).toBe(more);
    await waitFor(() => expect(queryByRole("dialog")).toBeNull());
  });

  it("Tab 在弹框内循环", () => {
    const { getByRole } = render(<EmptyState />);
    fireEvent.click(getByRole("button", { name: "更多" }));
    const dialog = getByRole("dialog");
    const buttons = within(dialog).getAllByRole("button");
    const last = buttons[buttons.length - 1]!;
    last.focus();
    fireEvent.keyDown(last, { key: "Tab" });
    expect(document.activeElement).toBe(getByRole("tab", { selected: true }));
    fireEvent.keyDown(document.activeElement!, { key: "Tab", shiftKey: true });
    expect(document.activeElement).toBe(last);
  });

  it("有对话后底部输入框的「场景」打开同一个弹框", () => {
    const { getByRole } = render(<Composer />);
    fireEvent.click(getByRole("button", { name: "场景" }));
    expect(getByRole("dialog", { name: "预设提示词" })).toBeTruthy();
  });
});

describe("预设内容", () => {
  it("不重复，也不写死卡号、账号这类具体号码", () => {
    const all = SCENARIOS.flatMap(allPrompts);
    expect(new Set(all).size).toBe(all.length);
    for (const p of all) expect(p).not.toMatch(/尾号|\d{6,}/);
  });
});

describe("首屏滚动", () => {
  it("首屏内容变高时不跟随到底部（不把输入框往上顶）；有对话后照常跟随", () => {
    let fire: () => void = () => {};
    vi.stubGlobal(
      "ResizeObserver",
      class {
        constructor(cb: () => void) {
          fire = cb;
        }
        observe() {}
        disconnect() {}
      },
    );
    const scrollTo = vi.fn();
    Element.prototype.scrollTo = scrollTo as unknown as Element["scrollTo"];
    render(<Conversation />);
    scrollTo.mockClear();
    act(() => fire());
    expect(scrollTo).not.toHaveBeenCalled();

    act(() => useChat.setState({ messages: [{ id: "u1", role: "user", text: "你好" }] }));
    scrollTo.mockClear();
    act(() => fire());
    expect(scrollTo).toHaveBeenCalled();
  });
});

describe("发送键指示", () => {
  it("处理中时发送键换成三点波动指示（不再是静态太阳花图标）", () => {
    useChat.setState({
      pending: { text: "你好", startedAt: 0, awaiting: false, confirmed: false, autoOpened: false, progress: [] },
    });
    const { getByRole } = render(<Composer />);
    const btn = getByRole("button", { name: "处理中" });
    expect(btn.querySelectorAll("span.rounded-full")).toHaveLength(3);
    expect(btn.querySelector("svg")).toBeNull();
  });

  it("空闲时发送键是向上箭头图标", () => {
    const { getByRole } = render(<Composer />);
    const btn = getByRole("button", { name: "发送" });
    expect(btn.querySelector("svg")).not.toBeNull();
    expect(btn.querySelectorAll("span.rounded-full")).toHaveLength(0);
  });
});
