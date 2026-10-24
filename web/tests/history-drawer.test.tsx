// 历史对话抽屉的开合（docs/前端设计.md §5.7）：关掉之后不能在页面上留下任何全屏元素。
// 遮罩是 fixed inset-0 的，一旦没有真的从 DOM 里消失，它会把整页的点击都吃掉，
// 再交给"点遮罩"的处理器——于是点页面上任何地方都在切换抽屉的开合。
import { act, cleanup, fireEvent, render } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { api } from "../chat/src/api";
import { HistoryPanel } from "../chat/src/components/HistoryPanel";
import { useChat } from "../chat/src/store";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  useChat.setState({
    historyOpen: false,
    conversations: [],
    conversationsError: false,
    historyLoading: false,
  });
});

/** 等动画帧跑完（jsdom 里 motion 靠 rAF 与定时器）。 */
async function settle(ms = 600): Promise<void> {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, ms));
  });
}

function backdrop(container: HTMLElement): HTMLElement | null {
  // 抽屉根节点就是遮罩（fixed inset-0）；点它等于点到抽屉外面
  return container.firstElementChild as HTMLElement | null;
}

describe("历史对话抽屉", () => {
  it("点遮罩关掉之后，抽屉从页面上彻底消失", async () => {
    vi.spyOn(api, "conversations").mockResolvedValue({ authorized: true, conversations: [] });
    useChat.setState({ historyOpen: true });
    const { container } = render(<HistoryPanel />);
    await settle(80);
    expect(container.textContent).toContain("历史对话");

    fireEvent.click(backdrop(container) as HTMLElement);
    expect(useChat.getState().historyOpen).toBe(false);
    await settle();

    // 关键：关掉之后页面上不能再留下东西，否则它会挡住下面所有的点击
    expect(container.textContent).toBe("");
    expect(container.firstElementChild).toBeNull();
  });

  it("连点遮罩不会把它又打开（关是关，不是切换）", async () => {
    vi.spyOn(api, "conversations").mockResolvedValue({ authorized: true, conversations: [] });
    useChat.setState({ historyOpen: true });
    const { container } = render(<HistoryPanel />);
    await settle(80);

    const dim = backdrop(container) as HTMLElement;
    fireEvent.click(dim);
    fireEvent.click(dim); // 关门动画期间再点两下
    fireEvent.click(dim);
    expect(useChat.getState().historyOpen).toBe(false);
    await settle();
    expect(container.textContent).toBe("");
  });

  it("点抽屉里面不会把抽屉关掉", async () => {
    vi.spyOn(api, "conversations").mockResolvedValue({ authorized: true, conversations: [] });
    useChat.setState({ historyOpen: true });
    const { container, getByText, getByLabelText } = render(<HistoryPanel />);
    await settle(80);

    fireEvent.click(getByText("只在本机保留 3 天"));
    expect(useChat.getState().historyOpen).toBe(true);
    fireEvent.click(getByLabelText("关闭"));
    expect(useChat.getState().historyOpen).toBe(false);
    await settle();
    expect(container.textContent).toBe("");
  });
});
