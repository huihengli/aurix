// 回复丢失的修复（docs/前端设计.md §5.7）：回复只推给发起请求的那个页面，同时写进对话历史；
// 刷新页面或切走时那个页面已经不在了，所以页面要么接着等（运行时说这一轮还在办），
// 要么在切回这段对话时从历史里把它补回来——不能出现"审计里有、页面上没有"。
import { afterEach, describe, expect, it, vi } from "vitest";
import { api, type ChatReply, type Status } from "../chat/src/api";
import { useChat } from "../chat/src/store";

const SID = "web_turn";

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

const stateOf = (over: Partial<Record<string, unknown>> = {}) => ({
  awaiting_confirmation: false,
  kind: null,
  turn_in_progress: false,
  progress: [] as { event: string; detail: string; seq?: number | null }[],
  ...over,
});

const historyOf = (...replies: string[]) => ({
  session_id: SID,
  can_continue: true,
  turns: replies.map((assistant, i) => ({
    seq: i + 1,
    at: "2026-10-24T13:00:00+08:00",
    user: "给李四转200",
    assistant,
    trace_id: `trc_${i + 1}`,
    kind: "final",
    options: [],
    plan: null,
    cards: [],
    fallback: false,
  })),
});

afterEach(() => {
  vi.restoreAllMocks();
  useChat.setState({
    sessionId: SID,
    messages: [],
    pending: null,
    traces: [],
    historyLoading: false,
    locked: false,
  });
});

describe("刷新/切走时那一轮还没回来", () => {
  it("运行时说还在办：先接着等，办完用历史把回复补上", async () => {
    useChat.setState({ sessionId: SID, messages: [], pending: null });
    let calls = 0;
    // 前三次问到的都是"还在办"（restore 一次 + 紧接着那一次 + 阶段条一秒一次），之后办完
    const sessionState = vi.spyOn(api, "sessionState").mockImplementation(async () => {
      calls += 1;
      return calls <= 3 ? stateOf({ turn_in_progress: true }) : stateOf();
    });
    const history = vi.spyOn(api, "history").mockResolvedValue(historyOf("已转账 200.00 元"));

    await useChat.getState().restore();
    // 还没办完：只等着，不读历史（此时历史里也还没有这一轮）
    expect(useChat.getState().pending?.resumed).toBe(true);
    expect(history).not.toHaveBeenCalled();
    expect(useChat.getState().messages).toHaveLength(0);
    expect(sessionState).toHaveBeenCalledTimes(2);

    await useChat.getState().pollPending();
    expect(useChat.getState().pending?.resumed).toBe(true);
    expect(history).not.toHaveBeenCalled();

    await useChat.getState().pollPending();
    expect(useChat.getState().pending).toBeNull();
    expect(history).toHaveBeenCalledTimes(1);
    const texts = useChat.getState().messages.map((m) => ("text" in m ? m.text : ""));
    expect(texts).toEqual(["给李四转200", "已转账 200.00 元"]);
    // 这一轮的 trace 也补进审计回放的入口
    expect(useChat.getState().traces.map((t) => t.traceId)).toContain("trc_1");
    expect(sessionState).toHaveBeenCalledTimes(4);
  });

  it("办完了才刷新：直接读历史，不进等待状态", async () => {
    useChat.setState({ sessionId: SID, messages: [], pending: null });
    vi.spyOn(api, "sessionState").mockResolvedValue(stateOf());
    const history = vi.spyOn(api, "history").mockResolvedValue(historyOf("已转账 200.00 元"));

    await useChat.getState().restore();
    expect(useChat.getState().pending).toBeNull();
    expect(history).toHaveBeenCalledTimes(1);
    expect(useChat.getState().messages).toHaveLength(2);
  });

  it("补历史时把页面上已有的旧历史整段换成最新的（force）", async () => {
    // 刷新后先补到了旧的几轮，之后这一轮才落进历史：靠 force 重新整段覆盖
    useChat.setState({ sessionId: SID, messages: [], pending: null });
    vi.spyOn(api, "sessionState").mockResolvedValue(stateOf({ turn_in_progress: true }));
    vi.spyOn(api, "history").mockResolvedValue(historyOf("已转账 200.00 元"));
    await useChat.getState().restore();
    useChat.setState({ pending: null });
    useChat.setState({ messages: [{ id: "h1u", role: "user", text: "给李四转200" }] });

    await useChat.getState().hydrate(true);
    const texts = useChat.getState().messages.map((m) => ("text" in m ? m.text : ""));
    expect(texts).toEqual(["给李四转200", "已转账 200.00 元"]);
  });

  it("查不到运行时状态时不硬等：照常补历史，输入框可用", async () => {
    useChat.setState({ sessionId: SID, messages: [], pending: null });
    vi.spyOn(api, "sessionState").mockRejectedValue(new Error("offline"));
    const history = vi.spyOn(api, "history").mockResolvedValue(historyOf("上月餐饮 320.00 元"));

    await useChat.getState().restore();
    expect(useChat.getState().pending).toBeNull();
    expect(history).toHaveBeenCalledTimes(1);
  });
});

describe("回复回来时已经换了对话", () => {
  it("回复不算进当前这段对话（它已经写进原来那段的历史了）", async () => {
    vi.spyOn(api, "status").mockResolvedValue(statusOf());
    let land: (r: ChatReply) => void = () => undefined;
    vi.spyOn(api, "chat").mockReturnValue(
      new Promise<ChatReply>((resolve) => {
        land = resolve;
      }),
    );
    useChat.setState({ sessionId: "web_a", messages: [], pending: null });
    const sending = useChat.getState().send("给李四转200");
    expect(useChat.getState().pending).not.toBeNull();

    // 等回复的这段时间用户换到了另一段（只有刷新后才可能：切换本身被 pending 挡住）
    useChat.setState({ sessionId: "web_b", messages: [], pending: null });
    land({
      session_id: "web_a",
      trace_id: "trc_9",
      kind: "final",
      reply: "已转账 200.00 元",
      options: [],
      notices: [],
      cards: [],
      fallback: false,
      retryable: false,
    });
    await sending;

    expect(useChat.getState().messages).toHaveLength(0); // 没有落到 web_b
    expect(useChat.getState().traces).toHaveLength(0);
  });
});
