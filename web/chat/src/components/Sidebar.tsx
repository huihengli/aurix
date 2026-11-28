// 左侧会话栏（docs/前端UIUX优化方案v2.md §3.1，参考 Claude 的侧栏只管会话）：
// 新对话 + 按银行日期分组的历史对话，可收起成 56px 图标轨。替代原来的场景栏与历史抽屉。
// 只读：这里没有删除、没有"重放操作"，也没有任何确认入口；对话内容不在浏览器里另存一份。
import { useEffect } from "react";
import { bankClock } from "@shared/format";
import { Icon } from "@shared/Icon";
import { AURIX_LOGO_URL } from "@shared/logo";
import type { Conversation } from "../api";
import { useChat } from "../store";
import { useNow } from "../useNow";
import { shiftIso } from "./TopBar";

/** 银行墙上时间往前推 n 天的 "MM-DD"（墙上时间当 UTC 推算，不换算时区） */
function dayShift(iso: string, days: number): string {
  const m = /^(\d{4}-\d{2}-\d{2})/.exec(iso);
  if (!m?.[1]) return "";
  return new Date(Date.parse(`${m[1]}T00:00:00Z`) - days * 86_400_000).toISOString().slice(5, 10);
}

export type ConversationGroup = { label: string; items: Conversation[] };

/**
 * 按银行日期分组：今天 / 昨天 / 更早的按 "MM-DD"。顺序保持后端给的（最近在前）。
 * 没有银行时间时不猜"今天"，全部按日期显示。
 */
export function groupConversations(list: readonly Conversation[], bankIso: string | null): ConversationGroup[] {
  const today = bankIso ? dayShift(bankIso, 0) : null;
  const yesterday = bankIso ? dayShift(bankIso, 1) : null;
  const groups: ConversationGroup[] = [];
  for (const c of list) {
    const day = bankClock(c.updated_at).slice(0, 5);
    const label = day === today ? "今天" : day === yesterday ? "昨天" : day;
    const last = groups[groups.length - 1];
    if (last && last.label === label) last.items.push(c);
    else groups.push({ label, items: [c] });
  }
  return groups;
}

function RailButton({
  label,
  icon,
  onClick,
  disabled,
  boxed,
}: {
  label: string;
  icon: "panelLeft" | "plus" | "clock" | "calendar";
  onClick: () => void;
  disabled?: boolean;
  boxed?: boolean;
}) {
  return (
    <button
      type="button"
      aria-label={label}
      title={label}
      onClick={onClick}
      disabled={disabled}
      className={`grid size-9 place-items-center rounded-[10px] transition-colors disabled:opacity-40 ${
        boxed ? "border border-line bg-surface text-ink" : "text-ink-3 hover:bg-hover hover:text-ink-2"
      }`}
    >
      <Icon name={icon} size={18} />
    </button>
  );
}

export function Sidebar({ calendarOpen, onCalendar, onChat }: {
  calendarOpen?: boolean;
  onCalendar?: () => void;
  onChat?: () => void;
} = {}) {
  const open = useChat((s) => s.sidebarOpen);
  const toggleSidebar = useChat((s) => s.toggleSidebar);
  const conversations = useChat((s) => s.conversations);
  const error = useChat((s) => s.conversationsError);
  const sessionId = useChat((s) => s.sessionId);
  const authorized = useChat((s) => s.status?.authorized ?? false);
  const status = useChat((s) => s.status);
  const statusAt = useChat((s) => s.statusAt);
  const pending = useChat((s) => s.pending);
  const refreshConversations = useChat((s) => s.refreshConversations);
  const openConversation = useChat((s) => s.openConversation);
  const newConversation = useChat((s) => s.newConversation);
  const openConfirmModal = useChat((s) => s.openConfirmModal);
  const now = useNow(60_000);

  // 授权接入完成后（以及之后每次重新接入）拉一次列表；每轮结束后 store 会再刷新
  useEffect(() => {
    if (authorized) void refreshConversations();
  }, [authorized, refreshConversations]);

  if (!open)
    return (
      <aside className="flex h-full w-14 shrink-0 flex-col items-center gap-2 bg-sunken py-3">
        <img src={AURIX_LOGO_URL} alt="Aurix" width={28} height={28} className="mb-2 size-7 rounded-lg" />
        <RailButton label="展开侧栏" icon="panelLeft" onClick={toggleSidebar} />
        <RailButton
          label="新对话"
          icon="plus"
          boxed
          disabled={!!pending}
          onClick={() => { onChat?.(); void newConversation(); }}
        />
        {onCalendar && <RailButton label="资金日历" icon="calendar" onClick={onCalendar} />}
        <RailButton label="历史对话" icon="clock" onClick={toggleSidebar} />
      </aside>
    );

  const bankIso = status ? shiftIso(status.bank_time, now - statusAt) : null;
  const groups = groupConversations(conversations, bankIso);

  return (
    <aside className="flex h-full w-[240px] shrink-0 flex-col bg-sunken">
      <div className="flex items-center gap-2.5 px-4 pt-3.5 pb-3">
        <img src={AURIX_LOGO_URL} alt="" width={28} height={28} className="size-7 rounded-lg" />
        <div className="min-w-0 flex-1">
          <div className="text-[15px] leading-tight font-semibold tracking-[-0.01em]">Aurix</div>
          <div className="text-[11px] leading-tight text-ink-3">个人银行助手</div>
        </div>
        <RailButton label="收起侧栏" icon="panelLeft" onClick={toggleSidebar} />
      </div>

      <div className="px-3">
        <button
          type="button"
          onClick={() => { onChat?.(); void newConversation(); }}
          disabled={!!pending}
          title={pending ? "有在途轮次时不可切换" : undefined}
          className="flex h-10 w-full items-center gap-2.5 rounded-[10px] border border-line bg-surface px-3 text-left text-[14px] font-medium text-ink transition-colors hover:border-line-strong disabled:opacity-40"
        >
          <Icon name="plus" size={18} />
          新对话
        </button>
        {onCalendar && <button type="button" onClick={onCalendar} aria-current={calendarOpen ? "page" : undefined}
          className={`mt-2 flex h-10 w-full items-center gap-2.5 rounded-[10px] px-3 text-left text-sm font-medium ${calendarOpen ? "bg-brand-soft text-brand-ink" : "text-ink-2 hover:bg-hover"}`}>
          <Icon name="calendar" size={18} />资金日历
        </button>}
      </div>

      <nav aria-label="历史对话" className="scrollbar-none mt-2 min-h-0 flex-1 overflow-y-auto px-3 pb-3">
        {error && (
          <div className="mt-2 rounded-xl border border-yellow/30 bg-yellow-soft px-3 py-2 text-[12px] text-yellow">
            暂时读不到历史：运行时没启动，或还没完成授权接入。
          </div>
        )}
        {!error && !authorized && (
          <div className="mt-2 rounded-xl border border-yellow/30 bg-yellow-soft px-3 py-2 text-[12px] leading-relaxed text-yellow">
            历史按用户保存。完成授权接入后才会显示。
            <button
              type="button"
              onClick={() => openConfirmModal("authorize")}
              className="ml-1 underline underline-offset-2"
            >
              去授权
            </button>
          </div>
        )}
        {!error && authorized && conversations.length === 0 && (
          <div className="px-2 py-6 text-[12px] text-ink-3">还没有历史对话。</div>
        )}
        {groups.map((g) => (
          <div key={g.label}>
            <div className="px-3 pt-4 pb-1.5 text-[12px] text-ink-3">{g.label}</div>
            {g.items.map((c) => {
              const current = !calendarOpen && c.session_id === sessionId;
              return (
                <button
                  key={c.session_id}
                  type="button"
                  disabled={!!pending}
                  onClick={() => { onChat?.(); void openConversation(c.session_id); }}
                  aria-current={current ? "true" : undefined}
                  title={`${c.turns} 轮 · ${bankClock(c.updated_at)}${c.can_continue ? "" : " · 仅回看"}`}
                  className={`flex h-9 w-full items-center gap-2 rounded-[10px] px-3 text-left text-[13.5px] transition-colors disabled:opacity-50 ${
                    current ? "bg-line font-medium text-ink" : "text-ink-2 hover:bg-hover hover:text-ink"
                  }`}
                >
                  <span className="min-w-0 flex-1 truncate">{c.summary || "（这段对话没有留下文字）"}</span>
                  {!c.can_continue && <span className="shrink-0 text-[11px] text-ink-3">仅回看</span>}
                </button>
              );
            })}
          </div>
        ))}
      </nav>

      <div className="px-5 py-3 text-[12px] leading-relaxed text-ink-3">
        回看不会重放任何操作。账户、限额、风险测评请在澜台 App 中操作。
      </div>
    </aside>
  );
}
