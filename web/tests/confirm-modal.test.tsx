// 聊天页的确认弹窗（docs/前端设计.md §3.3、§9.1）：弹窗只是壳——内容、按钮、nonce 全在
// 执行器那边（iframe 里的另一个源），聊天页能做的只有打开、关闭，以及认执行器发来的固定消息。
import { act, cleanup, fireEvent, render } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { api, type Status } from "../chat/src/api";
import { ConfirmModal } from "../chat/src/components/ConfirmModal";
import { TopBar } from "../chat/src/components/TopBar";
import { readConfirmMessage } from "../chat/src/iframeMessages";
import { useChat } from "../chat/src/store";

/** 一份"已授权、执行器在跑"的状态：各用例只覆盖自己关心的字段。 */
const statusOf = (over: Partial<Status> = {}): Status => ({
  bank_time: "2026-10-24T13:00:00+08:00",
  authorized: true,
  grant_id: "grt_x",
  expires_at: null,
  auth_state: "ok",
  auth_error: null,
  auth_checked_at: null,
  executor_online: true,
  executor_linked: true,
  vault_key_ephemeral: false,
  ...over,
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  useChat.setState({
    pending: null,
    confirmModal: null,
    confirmCount: 0,
    dialogSeen: false,
    confirmFrame: "loading",
    confirmHeight: null,
    confirmIdle: false,
    confirmFinished: null,
  });
});

describe("ConfirmModal", () => {
  it("把执行器的确认应用装进 iframe，两个弹窗各带自己的 embed 参数", () => {
    for (const [mode, wantSrc] of [
      ["dialog", "http://127.0.0.1:8200/?embed=dialog"],
      ["authorize", "http://127.0.0.1:8200/?embed=authorize"],
    ] as const) {
      const { container } = render(<ConfirmModal mode={mode} onClose={() => undefined} />);
      expect(container.querySelector("iframe")?.getAttribute("src")).toBe(wantSrc);
      cleanup();
    }
  });

  it("聊天页在弹窗里没有确认按钮：只有关闭与「在新窗口打开」", () => {
    const { container } = render(<ConfirmModal mode="dialog" onClose={() => undefined} />);
    // 按钮是图标时文字为空，按可读名称（aria-label 优先）核对
    const names = [...container.querySelectorAll("button, a")].map(
      (e) => e.getAttribute("aria-label") ?? e.textContent?.trim(),
    );
    expect(names.some((n) => n?.includes("确认") && !n.includes("确认执行器"))).toBe(false);
    expect(names.some((n) => n?.includes("拒绝"))).toBe(false);
    expect(names).toContain("关闭弹窗");
  });

  it("执行器没起来时可以就地重新加载，不必关掉弹窗", () => {
    const { container, getByLabelText } = render(<ConfirmModal mode="authorize" onClose={() => undefined} />);
    const before = container.querySelector("iframe");
    expect(before?.getAttribute("src")).toBe("http://127.0.0.1:8200/?embed=authorize");
    fireEvent.click(getByLabelText("重新加载弹窗内容"));
    const after = container.querySelector("iframe");
    expect(after).not.toBe(before); // 换 key 重挂：浏览器会重新发起请求，错误页不会一直留着
    expect(after?.getAttribute("src")).toBe("http://127.0.0.1:8200/?embed=authorize");
  });

  it("执行器报上来的内容高度决定 iframe 高度（弹窗里不再出现第二条滚动条）", () => {
    const { container } = render(<ConfirmModal mode="dialog" onClose={() => undefined} />);
    const frame = container.querySelector("iframe") as HTMLIFrameElement;
    expect(frame.style.height).toBe("420px"); // 还没报高度时的兜底
    act(() => {
      useChat.getState().setConfirmHeight(512);
    });
    expect((container.querySelector("iframe") as HTMLIFrameElement).style.height).toBe("512px");
  });

  it("执行器报「一条都不剩了」就收起弹窗（那一屏已经是「没有待你确认的操作」）", () => {
    vi.useFakeTimers();
    try {
      const onClose = vi.fn();
      useChat.setState({ dialogSeen: true, confirmCount: 0, confirmFrame: "ready", confirmIdle: false });
      render(<ConfirmModal mode="dialog" onClose={onClose} />);
      // 打开时先重置，等执行器真的报上来
      act(() => {
        useChat.getState().setConfirmIdle(true);
      });
      act(() => {
        vi.advanceTimersByTime(800);
      });
      expect(onClose).toHaveBeenCalledTimes(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it("还没见过确认框、或者是授权弹窗时，不会因为 idle 自己关", () => {
    vi.useFakeTimers();
    try {
      const onClose = vi.fn();
      // 刚打开、还没轮询到确认框：这时候 iframe 也是空态，不能因此关窗
      useChat.setState({ dialogSeen: false, confirmCount: 0, confirmFrame: "ready", confirmIdle: true });
      render(<ConfirmModal mode="dialog" onClose={onClose} />);
      act(() => {
        vi.advanceTimersByTime(3000);
      });
      expect(onClose).not.toHaveBeenCalled();
      cleanup();
      // 授权弹窗不自动关（审计公钥指纹要留给用户看）
      useChat.setState({ dialogSeen: true, confirmCount: 0, confirmFrame: "ready", confirmIdle: true });
      render(<ConfirmModal mode="authorize" onClose={onClose} />);
      act(() => {
        vi.advanceTimersByTime(12000);
      });
      expect(onClose).not.toHaveBeenCalled();
    } finally {
      vi.useRealTimers();
    }
  });

  it("授权成功之后弹窗自己收起，不用点按钮", () => {
    vi.useFakeTimers();
    try {
      const onClose = vi.fn();
      useChat.setState({ confirmFrame: "ready", authorizeFinished: null });
      render(<ConfirmModal mode="authorize" onClose={onClose} />);
      act(() => {
        useChat.getState().setAuthorizeFinished();
      });
      act(() => {
        vi.advanceTimersByTime(1500);
      });
      expect(onClose).not.toHaveBeenCalled(); // 先把授权编号与审计公钥指纹看一会儿
      act(() => {
        vi.advanceTimersByTime(2800);
      });
      expect(onClose).toHaveBeenCalledTimes(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it("只是打开授权弹窗（执行器本来就有授权）不会自动关", () => {
    vi.useFakeTimers();
    try {
      const onClose = vi.fn();
      useChat.setState({ confirmFrame: "ready", authorizeFinished: null });
      render(<ConfirmModal mode="authorize" onClose={onClose} />);
      act(() => {
        vi.advanceTimersByTime(15000);
      });
      expect(onClose).not.toHaveBeenCalled();
    } finally {
      vi.useRealTimers();
    }
  });

  it("等确认的那一轮返回之后，即使没收到 idle 也会自动关（独立信号）", () => {
    vi.useFakeTimers();
    try {
      const onClose = vi.fn();
      useChat.setState({ dialogSeen: true, confirmCount: 0, confirmFrame: "ready", confirmIdle: false, confirmFinished: null });
      render(<ConfirmModal mode="dialog" onClose={onClose} />);
      act(() => {
        useChat.setState({ confirmFinished: Date.now() });
      });
      act(() => {
        vi.advanceTimersByTime(1000);
      });
      expect(onClose).not.toHaveBeenCalled(); // 结果还要给用户看一会儿
      act(() => {
        vi.advanceTimersByTime(3800);
      });
      expect(onClose).toHaveBeenCalledTimes(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it("还有确认在等的时候不会自己关", () => {
    vi.useFakeTimers();
    try {
      const onClose = vi.fn();
      useChat.setState({ dialogSeen: true, confirmCount: 1, confirmFrame: "ready", confirmIdle: false });
      render(<ConfirmModal mode="dialog" onClose={onClose} />);
      act(() => {
        vi.advanceTimersByTime(12000);
      });
      expect(onClose).not.toHaveBeenCalled();
    } finally {
      vi.useRealTimers();
    }
  });

  it("执行器一直没报「已加载」时，弹窗自己说明连不上而不是留个浏览器错误页", () => {
    vi.useFakeTimers();
    try {
      const { container, getByText } = render(<ConfirmModal mode="authorize" onClose={() => undefined} />);
      expect(container.textContent).not.toContain("连不上确认执行器");
      act(() => {
        vi.advanceTimersByTime(4100);
      });
      expect(getByText("连不上确认执行器")).toBeTruthy();
      // 提示里带执行器地址，方便用户自己去核对
      expect(container.textContent).toContain("http://127.0.0.1:8200");
    } finally {
      vi.useRealTimers();
    }
  });

  it("报「已加载」之前 iframe 一直藏着：先显示正在连接，连不上也不露出浏览器的错误页", () => {
    vi.useFakeTimers();
    try {
      const { container, getByRole, getAllByRole } = render(<ConfirmModal mode="authorize" onClose={() => undefined} />);
      const hidden = () => container.querySelector("iframe")!.classList.contains("invisible");
      expect(hidden()).toBe(true);
      expect(getByRole("status").textContent).toContain("正在连接");
      act(() => {
        vi.advanceTimersByTime(4100);
      });
      expect(hidden()).toBe(true);
      expect(getByRole("alert").textContent).toContain("连不上确认执行器");
      // 执行器后来起来了，点「重新加载」回到正在连接；报了已加载才露出来
      fireEvent.click(getAllByRole("button", { name: "重新加载" })[0]!);
      expect(getByRole("status")).toBeTruthy();
      act(() => {
        useChat.getState().setConfirmFrame("ready");
      });
      expect(hidden()).toBe(false);
      expect(container.querySelector("[role=alert], [role=status]")).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });

  it("执行器报了「已加载」就不显示连不上的提示", () => {
    vi.useFakeTimers();
    try {
      const { container } = render(<ConfirmModal mode="authorize" onClose={() => undefined} />);
      act(() => {
        useChat.getState().setConfirmFrame("ready");
      });
      act(() => {
        vi.advanceTimersByTime(4100);
      });
      expect(container.textContent).not.toContain("连不上确认执行器");
    } finally {
      vi.useRealTimers();
    }
  });

  it("Esc 与点遮罩都只关弹窗，不发任何请求", () => {
    const onClose = vi.fn();
    const sent = vi.spyOn(globalThis, "fetch");
    const { container } = render(<ConfirmModal mode="dialog" onClose={onClose} />);
    fireEvent.keyDown(document, { key: "Escape" });
    expect(onClose).toHaveBeenCalledTimes(1);
    const backdrop = container.firstElementChild as HTMLElement;
    fireEvent.mouseDown(backdrop);
    expect(onClose).toHaveBeenCalledTimes(2);
    // 关闭动作本身不碰执行器：取消操作只能在确认框里点「关闭（不执行）」
    expect(sent).not.toHaveBeenCalled();
  });
});

describe("readConfirmMessage", () => {
  it("只认执行器源发来的四种消息", () => {
    expect(readConfirmMessage("http://127.0.0.1:8200", { source: "aurix-confirm", type: "ready" })).toEqual({
      kind: "ready",
    });
    // 授权完成：fresh 区分"用户刚提交了令牌"与"打开时本来就有授权"
    expect(readConfirmMessage("http://127.0.0.1:8200", { source: "aurix-confirm", type: "authorized" })).toEqual({
      kind: "authorized",
      fresh: false,
    });
    expect(
      readConfirmMessage("http://127.0.0.1:8200", { source: "aurix-confirm", type: "authorized", fresh: true }),
    ).toEqual({ kind: "authorized", fresh: true });
    expect(
      readConfirmMessage("http://127.0.0.1:8200", { source: "aurix-confirm", type: "dialogs", count: 2 }),
    ).toEqual({ kind: "dialogs", count: 2 });
    expect(readConfirmMessage("http://127.0.0.1:8200", { source: "aurix-confirm", type: "height", px: 512 })).toEqual({
      kind: "height",
      px: 512,
    });
    expect(readConfirmMessage("http://127.0.0.1:8200", { source: "aurix-confirm", type: "idle" })).toEqual({
      kind: "idle",
    });
  });

  it("别家的源、别家的标记、畸形载荷一律忽略", () => {
    expect(readConfirmMessage("http://localhost:8100", { source: "aurix-confirm", type: "authorized" })).toBeNull();
    expect(readConfirmMessage("http://evil.example", { source: "aurix-confirm", type: "authorized" })).toBeNull();
    expect(readConfirmMessage("http://127.0.0.1:8200", { source: "other", type: "authorized" })).toBeNull();
    expect(readConfirmMessage("http://127.0.0.1:8200", { source: "aurix-confirm", type: "dialogs" })).toBeNull();
    expect(readConfirmMessage("http://127.0.0.1:8200", "authorized")).toBeNull();
    expect(readConfirmMessage("http://127.0.0.1:8200", null)).toBeNull();
    // 高度：异常值不许把弹窗撑爆
    expect(readConfirmMessage("http://127.0.0.1:8200", { source: "aurix-confirm", type: "height", px: 0 })).toBeNull();
    expect(readConfirmMessage("http://127.0.0.1:8200", { source: "aurix-confirm", type: "height", px: 99999 })).toBeNull();
    expect(readConfirmMessage("http://127.0.0.1:8200", { source: "aurix-confirm", type: "height", px: "512" })).toBeNull();
  });
});

describe("确认结束后自动收起的两条独立信号", () => {
  it("等过确认的那一轮返回时记下完成时刻（不依赖 iframe 消息）", async () => {
    useChat.setState({ sessionId: "web_test", confirmFinished: null });
    vi.spyOn(api, "chat").mockImplementation(async () => {
      // 模拟这一轮在等确认框（pollPending 会这样标记）
      const p = useChat.getState().pending;
      if (p) useChat.setState({ pending: { ...p, awaiting: true, confirmed: true } });
      return {
        session_id: "web_test",
        trace_id: "trc_1",
        kind: "final" as const,
        reply: "已转账 100.00 元",
        options: [],
        notices: [],
        cards: [],
        fallback: false,
        retryable: false,
      };
    });
    await useChat.getState().send("给张三转 100 元");
    expect(useChat.getState().confirmFinished).not.toBeNull();
    expect(useChat.getState().pending).toBeNull();
  });

  it("没等过确认的普通一轮不会标记完成", async () => {
    useChat.setState({ sessionId: "web_test", confirmFinished: null });
    vi.spyOn(api, "chat").mockResolvedValue({
      session_id: "web_test",
      trace_id: "trc_2",
      kind: "reply" as const,
      reply: "本月餐饮 320.00 元",
      options: [],
      notices: [],
      cards: [],
      fallback: false,
      retryable: false,
    });
    await useChat.getState().send("这周花了多少");
    expect(useChat.getState().confirmFinished).toBeNull();
  });
  it("运行时重启导致授权丢失时，在对话里说清情况和下一步", async () => {
    useChat.setState({ messages: [], status: statusOf() });
    vi.spyOn(api, "status").mockResolvedValue(statusOf({ authorized: false, grant_id: null }));
    await useChat.getState().refreshStatus();
    const last = useChat.getState().messages.at(-1);
    expect(last?.role).toBe("system");
    expect(last && "text" in last ? last.text : "").toContain("运行时重启过");
    expect(useChat.getState().status?.authorized).toBe(false);
  });

  it("澜台撤销授权时说的是「重新签发」，不是「重启过」（探活 #16）", async () => {
    // 内存里的令牌还在，但澜台已经不认了：探活（GET /api/v1/me）把它揭出来
    useChat.setState({ messages: [], status: statusOf() });
    vi.spyOn(api, "status").mockResolvedValue(
      statusOf({ authorized: false, grant_id: null, auth_state: "revoked", auth_error: "AUTH_REVOKED" }),
    );
    await useChat.getState().refreshStatus();
    const last = useChat.getState().messages.at(-1);
    const text = last && "text" in last ? last.text : "";
    expect(text).toContain("授权被撤销");
    expect(text).toContain("重新签发");
    expect(text).not.toContain("运行时重启过");
    expect(useChat.getState().status?.auth_state).toBe("revoked");
  });

  it("探活只是连不上澜台时（unknown）不算失效：仍显示已授权、不弹提示", async () => {
    useChat.setState({ messages: [], status: statusOf({ auth_state: "unknown" }) });
    vi.spyOn(api, "status").mockResolvedValue(statusOf({ auth_state: "unknown" }));
    await useChat.getState().refreshStatus();
    expect(useChat.getState().messages).toHaveLength(0);
  });
  it("状态从未授权变成已授权也算授权完成（不依赖 iframe 消息）", async () => {
    useChat.setState({
      messages: [],
      status: statusOf({ authorized: false, grant_id: null }),
      authorizeFinished: null,
    });
    vi.spyOn(api, "status").mockResolvedValue(statusOf());
    await useChat.getState().refreshStatus();
    expect(useChat.getState().authorizeFinished).not.toBeNull();
  });

  it("打开弹窗时本来就已授权，不会因此自动关", async () => {
    useChat.setState({ messages: [], status: statusOf(), authorizeFinished: null });
    vi.spyOn(api, "status").mockResolvedValue(statusOf());
    await useChat.getState().refreshStatus();
    expect(useChat.getState().authorizeFinished).toBeNull();
  });

  it("临时加密密钥只提醒一次（历史对话重启后会读不出来）", async () => {
    useChat.setState({ messages: [], status: null });
    vi.spyOn(api, "status").mockResolvedValue(
      statusOf({ authorized: false, grant_id: null, vault_key_ephemeral: true }),
    );
    await useChat.getState().refreshStatus();
    await useChat.getState().refreshStatus();
    const warnings = useChat
      .getState()
      .messages.filter((m) => "text" in m && m.text.includes("临时加密密钥"));
    expect(warnings).toHaveLength(1);
  });

  it("执行器停掉时说清链路断了：令牌还在，但确认框弹不出来", async () => {
    // 令牌在运行时内存里，执行器进程没了它不会失效——所以 authorized 仍是 true
    useChat.setState({ messages: [], status: statusOf(), relinkNotified: false });
    // 进程不在时 linked 也是假（谈不上"认不认这枚密钥"）：只该提示"执行器未运行"
    vi.spyOn(api, "status").mockResolvedValue(
      statusOf({ executor_online: false, executor_linked: false }),
    );
    await useChat.getState().refreshStatus();
    const sys = useChat.getState().messages.filter((m) => m.role === "system");
    expect(sys).toHaveLength(1);
    const last = sys.at(-1);
    expect(last?.role === "system" && last.kind).toBe("unreachable");
    expect(last?.role === "system" && last.text).toContain("确认执行器已停止运行");
    expect(useChat.getState().status?.authorized).toBe(true);
  });

  it("执行器重启过（绑定没了）时提示重新接入，重启前后各报一次不重复", async () => {
    useChat.setState({ messages: [], status: statusOf(), relinkNotified: false });
    // 先停掉：只说"未运行"
    vi.spyOn(api, "status").mockResolvedValue(
      statusOf({ executor_online: false, executor_linked: false }),
    );
    await useChat.getState().refreshStatus();
    // 重启回来：进程在，但这枚通道密钥它不认了
    vi.mocked(api.status).mockResolvedValue(statusOf({ executor_linked: false }));
    await useChat.getState().refreshStatus();
    await useChat.getState().refreshStatus(); // 再轮询一次不会重复提示
    const relink = useChat.getState().messages.filter((m) => m.role === "system" && m.kind === "relink");
    expect(relink).toHaveLength(1);
    expect(relink[0]?.role === "system" && relink[0].text).toContain("授权接入弹窗");
    // 重新接入成功之后复位：下次再丢还能再提示一次
    vi.mocked(api.status).mockResolvedValue(statusOf());
    await useChat.getState().refreshStatus();
    expect(useChat.getState().relinkNotified).toBe(false);
  });
});

describe("顶栏授权徽章", () => {
  it("澜台判定授权失效时，徽章给出重新接入的入口（缺口 #16）", () => {
    useChat.setState({
      status: statusOf({ authorized: false, grant_id: null, auth_state: "revoked" }),
      confirmModal: null,
    });
    const { getByText } = render(<TopBar />);
    const badge = getByText("授权已失效 · 去接入");
    fireEvent.click(badge);
    expect(useChat.getState().confirmModal).toBe("authorize");
  });

  it("已授权时徽章也能打开授权接入页：换一枚令牌不必等它失效", () => {
    useChat.setState({ status: statusOf(), confirmModal: null });
    const { getByText } = render(<TopBar />);
    fireEvent.click(getByText("已授权"));
    expect(useChat.getState().confirmModal).toBe("authorize");
  });
});

describe("确认弹窗的自动打开", () => {
  const pending = {
    text: "给张三转 100 元",
    startedAt: Date.now(),
    awaiting: false,
    confirmed: false,
    autoOpened: false,
    progress: [] as { event: string; detail: string; seq?: number | null }[],
  };

  it("确认框在等用户时自动打开一次；用户关掉后不再强开", async () => {
    vi.spyOn(api, "sessionState").mockResolvedValue({
      awaiting_confirmation: true,
      kind: "bank",
      turn_in_progress: true,
      progress: [{ event: "confirmation", detail: "bank · awaiting", seq: 1 }],
    });
    useChat.setState({ sessionId: "web_test", pending, confirmModal: null, dialogSeen: false });

    await useChat.getState().pollPending();
    expect(useChat.getState().confirmModal).toBe("dialog");
    expect(useChat.getState().pending?.confirmed).toBe(true);

    useChat.getState().closeConfirmModal();
    await useChat.getState().pollPending();
    expect(useChat.getState().confirmModal).toBeNull();
  });

  it("没有确认在等时不开弹窗", async () => {
    vi.spyOn(api, "sessionState").mockResolvedValue({
      awaiting_confirmation: false,
      kind: null,
      turn_in_progress: true,
      progress: [],
    });
    useChat.setState({ sessionId: "web_test", pending, confirmModal: null, dialogSeen: false });

    await useChat.getState().pollPending();
    expect(useChat.getState().confirmModal).toBeNull();
    expect(useChat.getState().dialogSeen).toBe(false);
  });

  it("执行器报的数量只用来判断「这一轮处理完了」，不参与任何放行判断", () => {
    useChat.getState().setConfirmCount(1);
    expect(useChat.getState().dialogSeen).toBe(true);
    useChat.getState().setConfirmCount(0);
    expect(useChat.getState().confirmCount).toBe(0);
    expect(useChat.getState().dialogSeen).toBe(true); // 见过就一直记得，只用于文案
  });
});
