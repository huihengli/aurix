// 顶栏（docs/前端UIUX优化方案v2.md §4.7）：只在对话区上方。左边是会话标题；右边是银行时间、
// 可信徽章、详情面板开关与「更多」菜单。可信徽章的状态判定是安全语义，只改外观、不改逻辑。
import { useEffect, useRef, useState } from "react";
import { bankClock, duration } from "@shared/format";
import { Icon } from "@shared/Icon";
import type { Tier } from "@shared/Tier";
import { authLost } from "../api";
import { bankNow, useChat } from "../store";
import { useNow } from "../useNow";

/** 可信徽章：授权 / 未授权 / 锁定。正常时只有图标 + 文字；异常时保留浅色底，仍是顶栏最显眼的东西。 */
function TrustBadge({
  state,
  label,
  onClick,
}: {
  state: "ok" | "warn" | "danger";
  label: string;
  onClick?: () => void;
}) {
  const tone =
    state === "ok"
      ? "border-transparent text-green"
      : state === "danger"
        ? "border-red/20 bg-red-soft text-red"
        : "border-yellow/20 bg-yellow-soft text-yellow";
  const cls = `flex h-8 items-center gap-1.5 rounded-lg border px-2.5 text-[12.5px] font-medium ${tone}`;
  const body = (
    <>
      <Icon name={state === "ok" ? "shieldCheck" : "shieldAlert"} size={16} strokeWidth={1.75} />
      {label}
    </>
  );

  if (!onClick) {
    return (
      <span className={cls} title="授权状态由确认执行器核验">
        {body}
      </span>
    );
  }
  return (
    <button type="button" onClick={onClick} className={`${cls} hover:underline`} title="打开授权接入页">
      {body}
    </button>
  );
}

const HINT_DOT: Record<Tier, string> = { green: "bg-green", yellow: "bg-yellow", red: "bg-red" };

/** 「更多」菜单：会话编号（调试信息）、新对话、审计回放 */
function MoreMenu({
  sessionId,
  canNew,
  canReplay,
  onNew,
  onReplay,
}: {
  sessionId: string;
  canNew: boolean;
  canReplay: boolean;
  onNew: () => void;
  onReplay: () => void;
}) {
  const [open, setOpen] = useState(false);
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!open) return;
    const onDown = (e: MouseEvent) => {
      if (ref.current && !ref.current.contains(e.target as Node)) setOpen(false);
    };
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && setOpen(false);
    document.addEventListener("mousedown", onDown);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("mousedown", onDown);
      document.removeEventListener("keydown", onKey);
    };
  }, [open]);

  const item =
    "block w-full rounded-lg px-3 py-2 text-left text-[13px] text-ink-2 hover:bg-hover hover:text-ink disabled:opacity-40 disabled:hover:bg-transparent";
  return (
    <div ref={ref} className="relative">
      <button
        type="button"
        aria-label="更多"
        aria-haspopup="menu"
        aria-expanded={open}
        onClick={() => setOpen((v) => !v)}
        className="grid size-9 place-items-center rounded-lg text-ink-2 hover:bg-hover"
      >
        <Icon name="more" size={18} strokeWidth={2} />
      </button>
      {open && (
        <div
          role="menu"
          className="absolute top-full right-0 z-30 mt-1 w-56 rounded-card border border-line bg-surface p-1.5 shadow-pop"
        >
          <button
            type="button"
            role="menuitem"
            className={item}
            disabled={!canNew}
            title={canNew ? undefined : "有在途轮次时不可切换"}
            onClick={() => {
              setOpen(false);
              onNew();
            }}
          >
            新对话
          </button>
          <button
            type="button"
            role="menuitem"
            className={item}
            disabled={!canReplay}
            onClick={() => {
              setOpen(false);
              onReplay();
            }}
          >
            审计回放
          </button>
          <div className="mt-1 border-t border-line px-3 pt-2 pb-1 font-mono text-[11px] break-all text-ink-3">
            会话 {sessionId}
          </div>
        </div>
      )}
    </div>
  );
}

export function TopBar() {
  const {
    status,
    statusAt,
    statusError,
    sessionId,
    openReplay,
    toggleConsole,
    consoleOpen,
    panelHint,
    messages,
    traces,
    pending,
    locked,
    newConversation,
    openConfirmModal,
  } = useChat();
  const now = useNow();
  const bank = bankNow(status, statusAt, now);
  const bankIso = status ? shiftIso(status.bank_time, now - statusAt) : null;
  const hour = bankIso ? Number(bankIso.slice(11, 13)) : 12;
  const night = hour >= 22 || hour < 6;
  const left =
    status?.authorized && status.expires_at && bank ? (Date.parse(status.expires_at) - bank.getTime()) / 1000 : null;
  // 会话标题：这段对话的第一句原话（用户自己的话，不是模型生成的摘要）
  const first = messages.find((m) => m.role === "user");
  const title = first?.role === "user" ? first.text : "新对话";

  return (
    <header className="flex h-14 shrink-0 items-center gap-2 px-5">
      <div className="min-w-0 flex-1 truncate text-[14px] font-medium text-ink" title={title}>
        {title}
      </div>
      <div
        className="flex h-8 items-center gap-2 rounded-lg bg-sunken px-2.5"
        title="以澜台银行时钟为准（演示时可能被快进或拨到夜间）"
      >
        <span className="text-[12px] text-ink-3">银行时间</span>
        <span className="font-mono text-[12.5px] tabular-nums text-ink">
          {statusError ? "连不上运行时" : bankClock(bankIso)}
        </span>
        {night && !statusError && (
          <span className="rounded bg-[#1d2340] px-1.5 py-px text-[10px] text-white">夜间</span>
        )}
      </div>

      {locked ? (
        <TrustBadge state="danger" label="会话已锁定" />
      ) : status && !status.executor_online ? (
        // 执行器进程不在了：运行时内存里的令牌还在，但确认框弹不出来，不能说"已授权"
        <TrustBadge state="danger" label="执行器未运行" />
      ) : status && authLost(status) ? (
        // 澜台判定这次授权失效（撤销 / 过期 / 无效）：内存里的令牌再好也没用了，只能重新接入。
        // 这里的入口是必须的——没有它，用户只能重启运行时才能重新粘贴令牌（缺口 #16）
        <TrustBadge
          state="danger"
          label="授权已失效 · 去接入"
          onClick={() => openConfirmModal("authorize")}
        />
      ) : status?.authorized && !status.executor_linked ? (
        // 执行器重启过，这次授权接入的通道它已经不认了（或它自己已发现令牌失效）：重新粘贴令牌即可
        <TrustBadge state="danger" label="需重新接入" onClick={() => openConfirmModal("authorize")} />
      ) : status?.authorized ? (
        // 已授权也能点开授权接入页：换一枚令牌不该只有"失效之后"才做得到
        <TrustBadge
          state="ok"
          label={left != null && left > 0 ? `已授权 · 剩余 ${duration(left)}` : "已授权"}
          onClick={() => openConfirmModal("authorize")}
        />
      ) : (
        <TrustBadge state="warn" label="未授权 · 去接入" onClick={() => openConfirmModal("authorize")} />
      )}

      <button
        type="button"
        onClick={toggleConsole}
        aria-label={consoleOpen ? "关闭详情面板" : panelHint ? "打开详情面板（有新内容）" : "打开详情面板"}
        aria-pressed={consoleOpen}
        title="详情面板：计划 / 安全 / 审计"
        className={`relative grid size-9 place-items-center rounded-lg transition-colors ${
          consoleOpen ? "bg-line text-ink" : "text-ink-2 hover:bg-hover"
        }`}
      >
        <Icon name="panelRight" size={18} />
        {panelHint && !consoleOpen && (
          <span
            className={`absolute top-1.5 right-1.5 size-2 rounded-full border-2 border-canvas ${HINT_DOT[panelHint]}`}
          />
        )}
      </button>
      <MoreMenu
        sessionId={sessionId}
        canNew={!pending}
        canReplay={traces.length > 0}
        onNew={() => void newConversation()}
        onReplay={() => openReplay()}
      />
    </header>
  );
}

/** 把带时区偏移的 ISO 时间往后推 ms 毫秒，结果仍按原偏移书写（显示银行墙上时间，不换算到浏览器时区）。 */
export function shiftIso(iso: string, ms: number): string {
  const m = /^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.\d+)?(Z|[+-]\d{2}:\d{2})?$/.exec(iso);
  if (!m?.[1]) return iso;
  // 把墙上时间当作 UTC 推进，再原样写回：偏移不变，墙上时间正确
  return new Date(Date.parse(m[1] + "Z") + ms).toISOString().slice(0, 19) + (m[2] ?? "");
}
