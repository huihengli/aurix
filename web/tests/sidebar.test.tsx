// 左侧会话栏（docs/前端UIUX优化方案v2.md §3.1）：按银行日期分组、可收起、只读。
import { act, cleanup, fireEvent, render } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { api, type Conversation } from "../chat/src/api";
import { groupConversations, Sidebar } from "../chat/src/components/Sidebar";
import { useChat } from "../chat/src/store";

function conv(id: string, updated: string, extra: Partial<Conversation> = {}): Conversation {
  return {
    session_id: id,
    created_at: updated,
    updated_at: updated,
    expires_at: updated,
    turns: 2,
    summary: `对话 ${id}`,
    can_continue: true,
    ...extra,
  };
}

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  useChat.setState({ sidebarOpen: true, conversations: [], conversationsError: false, status: null });
});

describe("会话分组", () => {
  it("按银行日期分成今天 / 昨天 / 更早，跨月也算得对", () => {
    const groups = groupConversations(
      [
        conv("a", "2026-12-01T09:00:00+08:00"),
        conv("b", "2026-12-01T08:00:00+08:00"),
        conv("c", "2026-11-30T23:00:00+08:00"),
        conv("d", "2026-11-28T10:00:00+08:00"),
      ],
      "2026-12-01T10:00:00+08:00",
    );
    expect(groups.map((g) => [g.label, g.items.map((c) => c.session_id)])).toEqual([
      ["今天", ["a", "b"]],
      ["昨天", ["c"]],
      ["11-28", ["d"]],
    ]);
  });

  it("没有银行时间时不猜今天，按日期显示", () => {
    const groups = groupConversations([conv("a", "2026-12-01T09:00:00+08:00")], null);
    expect(groups[0]?.label).toBe("12-01");
  });
});

describe("会话栏", () => {
  it("标出当前对话，过期对话标为仅回看", async () => {
    useChat.setState({
      sessionId: "s1",
      conversations: [conv("s1", "2026-12-01T09:00:00+08:00"), conv("s2", "2026-12-01T08:00:00+08:00", { can_continue: false })],
    });
    const { getByText } = render(<Sidebar />);
    expect(getByText("对话 s1").closest("button")?.getAttribute("aria-current")).toBe("true");
    expect(getByText("对话 s2").closest("button")?.getAttribute("aria-current")).toBeNull();
    expect(getByText("对话 s2").closest("button")?.textContent).toContain("仅回看");
  });

  it("没有授权时提示去授权，不显示列表", () => {
    const { container } = render(<Sidebar />);
    expect(container.textContent).toContain("完成授权接入后才会显示");
  });

  it("收起成图标轨后能再展开", async () => {
    vi.spyOn(api, "conversations").mockResolvedValue({ authorized: true, conversations: [] });
    const { getByLabelText, queryByText } = render(<Sidebar />);
    fireEvent.click(getByLabelText("收起侧栏"));
    expect(useChat.getState().sidebarOpen).toBe(false);
    expect(queryByText("个人银行助手")).toBeNull();
    await act(async () => {
      fireEvent.click(getByLabelText("展开侧栏"));
    });
    expect(useChat.getState().sidebarOpen).toBe(true);
  });
});
