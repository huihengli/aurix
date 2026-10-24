// 聊天页状态。只存对话展示所需的数据：没有令牌、验证码、nonce。
import { create } from "zustand";
import { api, ApiError, type Anchor, type PlanView, type ReplyKind, type Status } from "./api";

export type Msg =
  | { id: string; role: "user"; text: string }
  | {
      id: string;
      role: "assistant";
      kind: ReplyKind;
      text: string;
      options: string[];
      notices: string[];
      plan: PlanView | null;
      anchor: Anchor | null;
      traceId: string;
      fresh: boolean; // 新到达：做一次淡入
    }
  | { id: string; role: "notice"; tag: string; text: string; options: string[]; fresh: boolean }
  | { id: string; role: "system"; kind: "auth" | "error" | "unreachable"; text: string };

export type TraceItem = {
  traceId: string;
  at: number;
  userText: string;
  kind: ReplyKind;
  plan: PlanView | null;
};

type State = {
  sessionId: string;
  messages: Msg[];
  // awaiting：此刻有确认框在等用户；confirmed：本轮等过确认（之后进入执行）
  pending: { text: string; startedAt: number; awaiting: boolean; confirmed: boolean } | null;
  locked: boolean;
  status: Status | null;
  statusAt: number; // 取到状态时的本地时刻，用于在两次轮询之间推进银行时间
  statusError: boolean;
  traces: TraceItem[];
  lastPlan: PlanView | null;
  draft: string;
  consoleOpen: boolean;
  replay: { open: boolean; traceId: string | null; focusNode: string | null };
  send: (text: string) => Promise<void>;
  setDraft: (s: string) => void;
  pollOutbox: () => Promise<void>;
  pollPending: () => Promise<void>;
  refreshStatus: () => Promise<void>;
  toggleConsole: () => void;
  openReplay: (traceId?: string | null) => void;
  closeReplay: () => void;
  focusNode: (node: string | null) => void;
  settle: (id: string) => void;
};

let seq = 0;
const uid = () => `m${Date.now().toString(36)}${(seq++).toString(36)}`;

function initialSession(): string {
  const key = "aurix.chat.session";
  try {
    const saved = localStorage.getItem(key);
    if (saved && /^[A-Za-z0-9_-]{1,40}$/.test(saved)) return saved;
    const id = "web_" + crypto.getRandomValues(new Uint32Array(2)).reduce((s, n) => s + n.toString(36), "");
    localStorage.setItem(key, id.slice(0, 40));
    return id.slice(0, 40);
  } catch {
    return "web_" + Math.random().toString(36).slice(2, 12);
  }
}

// 与 triggers/engine.py 的 Notice.kind 对应；不认识的统一叫"提醒"
const NOTICE_TAG: Record<string, string> = {
  renewal: "续费提醒",
  schedule_transfer: "定时转账",
  schedule_reminder: "定时提醒",
  birthday_soon: "生日提醒",
  birthday_month: "生日提醒",
  aa_progress: "AA 跟踪",
  aa_expired: "AA 跟踪",
  txn_anomaly: "异常交易",
  reserve_expired: "预留到期",
  deposit_matured: "定期到期",
  risk_profile: "风险测评",
};

export const useChat = create<State>((set, get) => ({
  sessionId: initialSession(),
  messages: [],
  pending: null,
  locked: false,
  status: null,
  statusAt: 0,
  statusError: false,
  traces: [],
  lastPlan: null,
  draft: "",
  consoleOpen: true,
  replay: { open: false, traceId: null, focusNode: null },

  setDraft: (draft) => set({ draft }),

  send: async (raw) => {
    const text = raw.trim();
    const s = get();
    if (!text || s.pending || s.locked) return;
    set({
      messages: [...s.messages, { id: uid(), role: "user", text }],
      pending: { text, startedAt: Date.now(), awaiting: false, confirmed: false },
      draft: "",
    });
    try {
      // /chat 在等确认框时最长挂起约 330 秒：这里不设超时，输入框以外的功能照常可用
      const r = await api.chat(get().sessionId, text);
      set((st) => ({
        messages: [
          ...st.messages.map((m) => ("fresh" in m ? { ...m, fresh: false } : m)),
          {
            id: uid(),
            role: "assistant",
            kind: r.kind,
            text: r.reply,
            options: r.options,
            notices: r.notices,
            plan: r.plan_view ?? null,
            anchor: r.anchor ?? null,
            traceId: r.trace_id,
            fresh: true,
          },
        ],
        locked: r.kind === "locked",
        lastPlan: r.plan_view ?? st.lastPlan,
        traces: [
          { traceId: r.trace_id, at: Date.now(), userText: text, kind: r.kind, plan: r.plan_view ?? null },
          ...st.traces.filter((t) => t.traceId !== r.trace_id),
        ].slice(0, 50),
      }));
    } catch (e) {
      const err = e instanceof ApiError ? e : new ApiError("UNKNOWN", "出错了，请稍后再试", 0);
      const kind = err.code === "NOT_AUTHORIZED" ? "auth" : err.code === "NETWORK" ? "unreachable" : "error";
      set((st) => ({ messages: [...st.messages, { id: uid(), role: "system", kind, text: err.message }] }));
    } finally {
      set({ pending: null });
      void get().refreshStatus();
    }
  },

  pollOutbox: async () => {
    const sid = get().sessionId;
    const [user, session] = await Promise.allSettled([api.userOutbox(), api.sessionOutbox(sid)]);
    const add: Msg[] = [];
    if (user.status === "fulfilled")
      for (const m of user.value.messages)
        add.push({ id: uid(), role: "notice", tag: NOTICE_TAG[m.kind] ?? "提醒", text: m.text, options: m.options, fresh: true });
    if (session.status === "fulfilled")
      for (const t of session.value.messages)
        add.push({ id: uid(), role: "notice", tag: "计划进展", text: t, options: [], fresh: true });
    if (add.length) set((st) => ({ messages: [...st.messages, ...add] }));
  },

  pollPending: async () => {
    if (!get().pending) return;
    try {
      const st = await api.sessionState(get().sessionId);
      set((s) =>
        s.pending
          ? { pending: { ...s.pending, awaiting: st.awaiting_confirmation, confirmed: s.pending.confirmed || st.awaiting_confirmation } }
          : {},
      );
    } catch {
      // 查不到就当没有确认在等：宁可不提示，也不误导
    }
  },

  refreshStatus: async () => {
    try {
      const status = await api.status();
      set({ status, statusAt: Date.now(), statusError: false });
    } catch {
      set({ statusError: true });
    }
  },

  toggleConsole: () => set((s) => ({ consoleOpen: !s.consoleOpen })),
  openReplay: (traceId) =>
    set((s) => ({ replay: { open: true, traceId: traceId ?? s.traces[0]?.traceId ?? null, focusNode: null } })),
  closeReplay: () => set((s) => ({ replay: { ...s.replay, open: false } })),
  focusNode: (node) => set((s) => ({ replay: { ...s.replay, focusNode: node } })),
  settle: (id) =>
    set((s) => ({ messages: s.messages.map((m) => (m.id === id && "fresh" in m ? { ...m, fresh: false } : m)) })),
}));

/** 两次轮询之间按本地流逝推进银行时间（只用于显示；判定全在后端）。 */
export function bankNow(status: Status | null, statusAt: number, now: number): Date | null {
  if (!status) return null;
  const base = Date.parse(status.bank_time);
  return Number.isNaN(base) ? null : new Date(base + (now - statusAt));
}
