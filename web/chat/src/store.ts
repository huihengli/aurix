// 聊天页状态。只存对话展示所需的数据：没有令牌、验证码、nonce。
import { create } from "zustand";
import {
  api,
  ApiError,
  authLost,
  type Anchor,
  type Conversation,
  type HistoryTurn,
  type PlanBrief,
  type PlanView,
  type ProgressStep,
  type ReplyKind,
  type ServiceCard,
  type Status,
} from "./api";
import type { Tier } from "@shared/Tier";
import { stepText } from "./steps";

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
      // 旧历史可能只有摘要（没有节点参数与日累计）；有 plan_view 时优先画完整计划卡
      planBrief?: PlanBrief | null;
      anchor: Anchor | null;
      traceId: string;
      // 服务卡片（余额、账单）：数字取自本轮工具结果，不经大模型
      cards: ServiceCard[];
      fresh: boolean; // 新到达：做一次淡入
      // 没答上来的兜底：null 不是；retryText 是「重试」要原样再发的那句用户原话，null 就不给按钮
      fallback?: { retryText: string | null } | null;
      // 本轮办理过程（本页发出的轮次才有）：步骤文案与用时，回复上方收成一行显示步数与用时
      process?: { steps: string[]; ms: number };
    }
  | { id: string; role: "notice"; tag: string; text: string; options: string[]; fresh: boolean }
  | { id: string; role: "system"; kind: "auth" | "relink" | "error" | "unreachable"; text: string };

export type TraceItem = {
  traceId: string;
  at: number;
  userText: string;
  kind: ReplyKind;
  plan: PlanView | null;
};

export type PanelTab = "plan" | "security" | "audit";

/** 聊天页里能打开的两个弹窗：授权接入（表单）与确认框。内容都由执行器在 iframe 里画。 */
export type ConfirmModalMode = "authorize" | "dialog";

type State = {
  sessionId: string;
  messages: Msg[];
  // awaiting：此刻有确认框在等用户；confirmed：本轮等过确认（之后进入执行）
  // autoOpened：这一轮已经自动把确认弹窗打开过一次（用户手动关掉后不再强开）
  // resumed：这一轮不是本页发出的（刷新/切走时还在办），办完后用历史补齐，回复不会再推过来
  pending: {
    text: string;
    startedAt: number;
    awaiting: boolean;
    confirmed: boolean;
    autoOpened: boolean;
    resumed?: boolean;
    // 运行时返回的当前轮审计步骤摘要（细粒度 harness 文案）
    progress: ProgressStep[];
  } | null;
  locked: boolean;
  status: Status | null;
  statusAt: number; // 取到状态时的本地时刻，用于在两次轮询之间推进银行时间
  statusError: boolean;
  traces: TraceItem[];
  lastPlan: PlanView | null;
  draft: string;
  // 右侧详情面板（v2 §3.2）：默认关；标签；有新计划或熔断而面板关着时，开关上亮一个提示点
  consoleOpen: boolean;
  panelTab: PanelTab;
  panelHint: Tier | null;
  // 左侧会话栏（v2 §3.1）：展开 240px / 收起成图标轨
  sidebarOpen: boolean;
  replay: { open: boolean; traceId: string | null; focusNode: string | null };
  // 确认/授权弹窗。confirmCount 与 dialogSeen 只来自执行器发来的固定消息（数量，不含内容）；
  // confirmFrame 表示 iframe 里的执行器有没有报"我起来了"（没报就是浏览器没连上它）
  confirmModal: ConfirmModalMode | null;
  confirmCount: number;
  dialogSeen: boolean;
  confirmFrame: "loading" | "ready";
  // iframe 报上来的内容高度：弹窗据此长到刚好，里面就不会出现第二条滚动条
  confirmHeight: number | null;
  // 执行器报"一条都不剩了"：确认弹窗据此自动收起
  confirmIdle: boolean;
  // 等待确认的那一轮 /chat 已经返回（时间戳）：确认弹窗的第二条自动收起信号
  confirmFinished: number | null;
  // 用户刚在授权弹窗里提交令牌成功（时间戳）：授权弹窗据此自动收起
  authorizeFinished: number | null;
  // 已经提示过"执行器重启过、需要重新接入"（重新接上后复位）
  relinkNotified: boolean;
  // 历史对话（只读回看，列在左侧会话栏）：后端是唯一的真相源，浏览器里不另存一份对话
  conversations: Conversation[];
  conversationsError: boolean;
  historyLoading: boolean;
  send: (text: string) => Promise<void>;
  setDraft: (s: string) => void;
  pollOutbox: () => Promise<void>;
  pollPending: () => Promise<void>;
  refreshStatus: () => Promise<void>;
  toggleConsole: () => void;
  openPanel: (tab?: PanelTab) => void;
  setPanelTab: (tab: PanelTab) => void;
  toggleSidebar: () => void;
  openConfirmModal: (mode: ConfirmModalMode) => void;
  closeConfirmModal: () => void;
  setConfirmCount: (count: number) => void;
  setConfirmFrame: (state: "loading" | "ready") => void;
  setConfirmHeight: (px: number | null) => void;
  setConfirmIdle: (idle: boolean) => void;
  setAuthorizeFinished: () => void;
  openReplay: (traceId?: string | null) => void;
  closeReplay: () => void;
  focusNode: (node: string | null) => void;
  settle: (id: string) => void;
  restore: () => Promise<void>;
  hydrate: (force?: boolean) => Promise<void>;
  refreshConversations: () => Promise<void>;
  newConversation: () => Promise<void>;
  openConversation: (sid: string) => Promise<void>;
};

/** 本轮步骤 → 人话列表（办理过程行据此计步数）：跳过复述原话的 user_message，合并相邻重复文案 */
export function processSteps(progress: readonly ProgressStep[]): string[] {
  const out: string[] = [];
  for (const p of progress) {
    if (p.event === "user_message") continue;
    const t = stepText(p);
    if (out[out.length - 1] !== t) out.push(t);
  }
  return out;
}

let seq = 0;
const uid = () => `m${Date.now().toString(36)}${(seq++).toString(36)}`;

const SESSION_KEY = "aurix.chat.session";

function newSessionId(): string {
  try {
    return (
      "web_" +
      crypto
        .getRandomValues(new Uint32Array(2))
        .reduce((s, n) => s + n.toString(36), "")
    ).slice(0, 40);
  } catch {
    return ("web_" + Math.random().toString(36).slice(2, 12)).slice(0, 40);
  }
}

/** 当前对话编号：只在本机浏览器里记"正在看哪一段"，对话内容一律从运行时取。 */
const PANEL_KEY = "aurix.panelOpen";
const SIDEBAR_KEY = "aurix.sidebarOpen";

/** 界面偏好（面板/侧栏开合）：只是便利，读写失败按默认值处理 */
function readPref(key: string, fallback: boolean): boolean {
  try {
    const v = localStorage.getItem(key);
    return v == null ? fallback : v === "1";
  } catch {
    return fallback;
  }
}

function writePref(key: string, v: boolean): void {
  try {
    localStorage.setItem(key, v ? "1" : "0");
  } catch {
    // 隐私模式下写不了：只是下次回到默认
  }
}

/** 窄屏（<1280）同时开左栏和面板会把对话挤得太窄：开面板时自动收起左栏 */
const NARROW_PX = 1280;

function rememberSession(id: string): void {
  try {
    localStorage.setItem(SESSION_KEY, id);
  } catch {
    // 隐私模式下写不了：不影响使用，只是刷新后回到更早的那段
  }
}

function initialSession(): string {
  try {
    const saved = localStorage.getItem(SESSION_KEY);
    if (saved && /^[A-Za-z0-9_-]{1,40}$/.test(saved)) return saved;
  } catch {
    // 读不到就用新的
  }
  const id = newSessionId();
  rememberSession(id);
  return id;
}

// 回复类型（Reply.kind）；历史里存的是当时的类型，认不出的一律按普通回复显示
const REPLY_KINDS = new Set<ReplyKind>([
  "reply",
  "ask",
  "plan",
  "final",
  "locked",
  "auth",
  "handoff",
  "error",
  "off_scope",
  "identity",
]);

function kindOf(kind: string | null): ReplyKind {
  return kind && REPLY_KINDS.has(kind as ReplyKind) ? (kind as ReplyKind) : "reply";
}

/**
 * 历史消息 → 消息流。选项、重试都不做成按钮：历史里的按钮点了会把文字发进当前这段对话；
 * 重试还多一层——历史里的原话是渲染成尾号的，重发出去已经不是用户说的那句。
 */
function messagesFrom(turns: HistoryTurn[]): Msg[] {
  const out: Msg[] = [];
  for (const t of turns) {
    out.push({ id: `h${t.seq}u`, role: "user", text: t.user });
    out.push({
      id: `h${t.seq}a`,
      role: "assistant",
      kind: kindOf(t.kind),
      text: t.assistant,
      options: [],
      notices: [],
      plan: t.plan_view ?? null,
      planBrief: t.plan,
      anchor: null,
      traceId: t.trace_id ?? "",
      cards: t.cards,
      fallback: t.fallback ? { retryText: null } : null,
      fresh: false,
    });
  }
  return out;
}

/** 历史轮次 → 审计回放的入口（刷新后仍能回看过去几轮）。 */
function tracesFrom(turns: HistoryTurn[]): TraceItem[] {
  return turns
    .filter((t) => !!t.trace_id)
    .map((t) => ({
      traceId: t.trace_id as string,
      at: Date.parse(t.at) || Date.now(),
      userText: t.user,
      kind: kindOf(t.kind),
      plan: t.plan_view ?? null,
    }))
    .reverse();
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
  consoleOpen: readPref(PANEL_KEY, false),
  panelTab: "plan",
  panelHint: null,
  sidebarOpen: readPref(SIDEBAR_KEY, true),
  replay: { open: false, traceId: null, focusNode: null },
  confirmModal: null,
  confirmCount: 0,
  dialogSeen: false,
  confirmFrame: "loading",
  confirmHeight: null,
  confirmIdle: false,
  confirmFinished: null,
  authorizeFinished: null,
  relinkNotified: false,
  conversations: [],
  conversationsError: false,
  historyLoading: false,

  setDraft: (draft) => set({ draft }),

  send: async (raw) => {
    const text = raw.trim();
    const s = get();
    if (!text || s.pending || s.locked) return;
    const sid = s.sessionId; // 这一轮属于哪段对话：回来的回复只能落回这段
    set({
      messages: [...s.messages, { id: uid(), role: "user", text }],
      pending: {
        text,
        startedAt: Date.now(),
        awaiting: false,
        confirmed: false,
        autoOpened: false,
        progress: [],
      },
      draft: "",
    });
    try {
      // /chat 在等确认框时最长挂起约 330 秒：这里不设超时，输入框以外的功能照常可用
      const r = await api.chat(sid, text);
      // 等回复的这段时间换了对话（只有刷新后才可能，切换本身被 pending 挡住）：
      // 回复会写进那段对话的历史，切回去就能看到；绝不能塞进当前这段
      if (get().sessionId !== sid) return;
      const p = get().pending;
      const process = p ? { steps: processSteps(p.progress), ms: Date.now() - p.startedAt } : undefined;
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
            cards: r.cards,
            fallback: r.fallback ? { retryText: r.retryable ? text : null } : null,
            fresh: true,
            process,
          },
        ],
        locked: r.kind === "locked",
        lastPlan: r.plan_view ?? st.lastPlan,
        panelHint: st.consoleOpen
          ? null
          : r.kind === "locked"
            ? "red"
            : (r.plan_view?.max_tier ?? st.panelHint),
        traces: [
          { traceId: r.trace_id, at: Date.now(), userText: text, kind: r.kind, plan: r.plan_view ?? null },
          ...st.traces.filter((t) => t.traceId !== r.trace_id),
        ].slice(0, 50),
      }));
    } catch (e) {
      const err = e instanceof ApiError ? e : new ApiError("UNKNOWN", "出错了，请稍后再试", 0);
      const kind = err.code === "NOT_AUTHORIZED" ? "auth" : err.code === "NETWORK" ? "unreachable" : "error";
      if (get().sessionId !== sid) return; // 同上：报错也不该记到别的对话里
      set((st) => ({ messages: [...st.messages, { id: uid(), role: "system", kind, text: err.message }] }));
    } finally {
      // 这一轮如果在等确认，等它结束（/chat 返回）也是"确认已经处理完"的独立信号：
      // 不依赖 iframe 那条 idle 消息，弹窗照样能自己收起
      const confirmed = get().pending?.confirmed ?? false;
      set(confirmed ? { pending: null, confirmFinished: Date.now() } : { pending: null });
      void get().refreshStatus();
      // 左侧会话栏顺手刷新一下（这段对话刚多了两轮）
      void get().refreshConversations();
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
    const sid = get().sessionId;
    try {
      const st = await api.sessionState(sid);
      if (get().sessionId !== sid || !get().pending) return;
      // 刷新/切走之前那一轮现在办完了：它的回复只会写进历史，不会再推给这个页面，
      // 所以重新读一遍历史把它补齐（`docs/前端设计.md` §5.7）
      if (get().pending?.resumed && !st.turn_in_progress) {
        set({ pending: null });
        await get().hydrate(true);
        return;
      }
      set((s) =>
        s.pending
          ? {
              pending: {
                ...s.pending,
                awaiting: st.awaiting_confirmation,
                confirmed: s.pending.confirmed || st.awaiting_confirmation,
                progress: st.progress ?? s.pending.progress,
              },
            }
          : {},
      );
      // 确认框真的在等用户：自动把确认弹窗打开一次。之后用户自己关掉就不再强开，
      // 聊天里那个「待你确认」入口随时可以再打开
      const p = get().pending;
      if (p?.awaiting && !p.autoOpened) {
        set({
          pending: { ...p, autoOpened: true },
          confirmModal: "dialog",
          dialogSeen: false,
          confirmIdle: false,
          confirmFinished: null,
          authorizeFinished: null,
          confirmCount: 0,
        });
      }
    } catch {
      // 查不到就当没有确认在等：宁可不提示，也不误导
    }
  },

  refreshStatus: async () => {
    try {
      const status = await api.status();
      const was = get().status;
      const warned = get().status?.vault_key_ephemeral ?? false;
      set({ status, statusAt: Date.now(), statusError: false });
      // 刚刚变成"已授权"：不管 iframe 那边有没有报消息，都算授权完成（授权弹窗据此收起）
      if (!(was?.authorized ?? false) && status.authorized) set({ authorizeFinished: Date.now() });
      // 之前已授权、现在不是了。两种原因要说清楚，因为它们下一步做的事不同：
      // - 澜台判定授权失效（撤销 / 过期 / 无效）：得去澜台重新签发，旧令牌再也用不了；
      // - 运行时重启过、内存里的令牌丢了（执行器的授权记录还在，但它从不保存 Agent 令牌，
      //   没法替你重送）：重新粘贴同一组令牌即可，授权编号不用改。
      if ((was?.authorized ?? false) && !status.authorized) {
        const lost = authLost(status);
        set((st) => ({
          messages: [
            ...st.messages,
            {
              id: uid(),
              role: "system",
              kind: "auth",
              text: lost
                ? `澜台已经判定这次授权失效（${
                    status.auth_state === "revoked"
                      ? "授权被撤销"
                      : status.auth_state === "expired"
                        ? "令牌已过期"
                        : "令牌无效"
                  }）：内存里的旧令牌再也用不了。需要重新签发：请点顶栏的「授权已失效」，在授权接入弹窗里连接澜台。`
                : "运行时重启过，内存里的令牌已经丢失（执行器那边仍显示有授权）。请重新打开授权接入弹窗连接澜台（手工粘贴的可再粘贴同一组令牌）。",
            },
          ],
        }));
      }
  // 执行器探活由"在"变成"不在"：令牌还在运行时内存里，所以 authorized 仍是 true，
  // 但确认框已经弹不出来、涉及资金的操作会挂起。这时说清楚"是执行器停了"
  if ((was?.executor_online ?? true) && !status.executor_online) {
    set((st) => ({
      messages: [
        ...st.messages,
        {
          id: uid(),
          role: "system",
          kind: "unreachable",
          text: "确认执行器已停止运行：查询和计划预览照常，但确认框弹不出来，涉及资金的操作会暂停。请重新启动确认执行器（python -m aurix_executor）后刷新页面；这段时间内已提交到银行的操作可以到澜台银行网页的「确认中心」自行确认。",
        },
      ],
    }));
  }
  // 执行器重启过：它内存里的绑定没了，这枚通道密钥它不再认。令牌不落盘，只能重新接入。
  // 用"已经提示过没有"而不是状态跳变：执行器停着的时候 linked 也是假，重启回来才该提示
  const needsRelink = status.authorized && status.executor_online && !status.executor_linked;
  if (needsRelink && !get().relinkNotified) {
    set({ relinkNotified: true });
    set((st) => ({
      messages: [
        ...st.messages,
        {
          id: uid(),
          role: "system",
          kind: "relink",
          text: "确认执行器重启过，这次授权接入的通道已经失效（它只把绑定留在内存里）。请打开授权接入弹窗重新连接澜台（手工粘贴的可再粘贴同一组令牌）。",
        },
      ],
    }));
  } else if (!needsRelink && get().relinkNotified) {
    set({ relinkNotified: false }); // 重新接入成功：下次再丢还能再提示一次
  }
      // 临时加密密钥：重启后历史对话与断点恢复都读不出来。只在第一次发现时提醒一次
      if (status.vault_key_ephemeral && !warned) {
        set((st) => ({
          messages: [
            ...st.messages,
            {
              id: uid(),
              role: "system",
              kind: "error",
              text: "本次启动用的是临时加密密钥（.env 里没有 REF_VAULT_KEY）：一旦重启运行时，历史对话、会话快照和断点恢复都会读不出来。把 REF_VAULT_KEY 填进 .env 就能长期保留。",
            },
          ],
        }));
      }
    } catch {
      set({ statusError: true });
    }
  },

  toggleConsole: () => {
    if (get().consoleOpen) {
      writePref(PANEL_KEY, false);
      set({ consoleOpen: false });
    } else get().openPanel();
  },
  openPanel: (tab) => {
    writePref(PANEL_KEY, true);
    const narrow = typeof window !== "undefined" && window.innerWidth < NARROW_PX;
    set((s) => ({
      consoleOpen: true,
      panelHint: null,
      panelTab: tab ?? s.panelTab,
      sidebarOpen: narrow ? false : s.sidebarOpen,
    }));
  },
  setPanelTab: (tab) => set({ panelTab: tab }),
  toggleSidebar: () => {
    const open = !get().sidebarOpen;
    writePref(SIDEBAR_KEY, open);
    set({ sidebarOpen: open });
    if (open) void get().refreshConversations();
  },
  // 弹窗里只有执行器画的内容；这里能做的只有"打开/关闭"和记下待确认的数量。
  // 每次打开都把上一条确认留下的结论清掉，"见过确认框"只认本次弹窗会话里执行器报的数量
  openConfirmModal: (confirmModal) =>
    set({
      confirmModal,
      dialogSeen: false,
      confirmIdle: false,
      confirmFinished: null,
      authorizeFinished: null,
      confirmCount: 0,
    }),
  closeConfirmModal: () => set({ confirmModal: null }),
  setConfirmCount: (count) =>
    set((s) => ({
      confirmCount: count,
      dialogSeen: s.dialogSeen || count > 0,
      // 又冒出新的确认框：把"已经空闲"的结论撤掉，免得弹窗被误关
      confirmIdle: count > 0 ? false : s.confirmIdle,
    })),
  setConfirmFrame: (confirmFrame) => set({ confirmFrame }),
  setConfirmHeight: (confirmHeight) => set({ confirmHeight }),
  setConfirmIdle: (confirmIdle) => set({ confirmIdle }),
  setAuthorizeFinished: () => set({ authorizeFinished: Date.now() }),
  openReplay: (traceId) =>
    set((s) => ({ replay: { open: true, traceId: traceId ?? s.traces[0]?.traceId ?? null, focusNode: null } })),
  closeReplay: () => set((s) => ({ replay: { ...s.replay, open: false } })),
  focusNode: (node) => set((s) => ({ replay: { ...s.replay, focusNode: node } })),
  settle: (id) =>
    set((s) => ({ messages: s.messages.map((m) => (m.id === id && "fresh" in m ? { ...m, fresh: false } : m)) })),

  // ---------------- 历史对话（只读回看） ----------------

  restore: async () => {
    // 打开（或刷新后进入）一段对话：先问运行时"这一轮还在不在跑"。
    // 在跑的话回复只会写进历史、不会再推给这个页面（刷新/切走时那个请求已经没了），
    // 所以这里先接着等，办完再用历史补齐——否则会出现审计里有、页面上没有
    const s = get();
    if (s.messages.length || s.pending || s.historyLoading) return;
    const sid = s.sessionId;
    let running = false;
    try {
      running = (await api.sessionState(sid)).turn_in_progress;
    } catch {
      running = false; // 查不到就不等：历史照常补，输入框照常可用
    }
    if (get().sessionId !== sid || get().pending || get().messages.length) return;
    if (!running) {
      await get().hydrate();
      return;
    }
    set({
      pending: {
        text: "",
        startedAt: Date.now(),
        awaiting: false,
        confirmed: false,
        autoOpened: false,
        resumed: true,
        progress: [],
      },
    });
    // 立刻问一次：可能刚好在两步之间办完了（不用等阶段条那一秒一次的轮询）
    await get().pollPending();
  },

  hydrate: async (force = false) => {
    // 刷新页面后把这一段对话补回来。force：不用管页面上已有的消息，以历史为准
    // （那一轮是本页发出去的时候不能 force，会把还没回来的回复冲掉）
    const s = get();
    if (s.historyLoading) return;
    if (!force && (s.messages.length || s.pending)) return;
    set({ historyLoading: true });
    const sid = s.sessionId;
    try {
      const h = await api.history(sid);
      if (get().sessionId !== sid || get().pending) return;
      if (!force && get().messages.length) return;
      set({ messages: messagesFrom(h.turns), traces: tracesFrom(h.turns) });
    } catch {
      // 没授权或运行时没起来：当作没有历史，输入框照常可用
    } finally {
      set({ historyLoading: false });
    }
  },

  refreshConversations: async () => {
    try {
      const r = await api.conversations();
      set({ conversations: r.conversations, conversationsError: false });
    } catch {
      set({ conversationsError: true });
    }
  },

  newConversation: async () => {
    if (get().pending) return; // 这一轮还没回来（可能在等确认框）：先不切换
    const sid = newSessionId();
    rememberSession(sid);
    set({
      sessionId: sid,
      messages: [],
      traces: [],
      lastPlan: null,
      panelHint: null,
      locked: false,
      draft: "",
      confirmModal: null,
      confirmCount: 0,
      dialogSeen: false,
    });
  },

  openConversation: async (sid) => {
    if (get().pending || sid === get().sessionId) return;
    rememberSession(sid);
    set({
      sessionId: sid,
      messages: [],
      traces: [],
      lastPlan: null,
      panelHint: null,
      locked: false,
      draft: "",
      confirmModal: null,
      confirmCount: 0,
      dialogSeen: false,
    });
    // 切到这段对话：它可能有一轮还在办（另一个页面发起的），restore 会接着等
    await get().restore();
    const h = get().conversations.find((c) => c.session_id === sid);
    if (h && !h.can_continue && get().sessionId === sid) {
      // 状态快照（24 小时）已过期：回看可以，接着聊就等于开一段新对话，先说清楚
      set((st) => ({
        messages: [
          ...st.messages,
          {
            id: uid(),
            role: "system",
            kind: "error",
            text: "这段对话的状态已经过期（超过 24 小时，或运行时重启过），只能回看。现在继续发消息会开始一段新的对话。",
          },
        ],
      }));
    }
  },
}));

/** 两次轮询之间按本地流逝推进银行时间（只用于显示；判定全在后端）。 */
export function bankNow(status: Status | null, statusAt: number, now: number): Date | null {
  if (!status) return null;
  const base = Date.parse(status.bank_time);
  return Number.isNaN(base) ? null : new Date(base + (now - statusAt));
}
