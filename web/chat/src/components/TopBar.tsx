import { bankClock, duration } from "@shared/format";
import { EXECUTOR_URL } from "../api";
import { bankNow, useChat } from "../store";
import { useNow } from "../useNow";

export function TopBar() {
  const {
    status,
    statusAt,
    statusError,
    sessionId,
    openReplay,
    toggleConsole,
    consoleOpen,
    traces,
    pending,
    historyOpen,
    toggleHistory,
    newConversation,
  } = useChat();
  const now = useNow();
  const bank = bankNow(status, statusAt, now);
  const bankIso = status ? shiftIso(status.bank_time, now - statusAt) : null;
  const hour = bankIso ? Number(bankIso.slice(11, 13)) : 12;
  const night = hour >= 22 || hour < 6;
  const left =
    status?.authorized && status.expires_at && bank ? (Date.parse(status.expires_at) - bank.getTime()) / 1000 : null;

  return (
    <header className="flex h-14 shrink-0 items-center gap-4 border-b border-line bg-surface px-5">
      <div className="flex items-center gap-2.5">
        <div className="grid size-8 place-items-center rounded-[10px] bg-gradient-to-br from-brand to-[#6b4fe0] text-sm font-bold text-white">A</div>
        <div>
          <div className="text-[15px] font-semibold leading-tight">Aurix</div>
          <div className="text-[11px] leading-tight text-ink-3">个人银行助手</div>
        </div>
      </div>

      <div className="ml-4 flex items-center gap-2 rounded-lg bg-canvas px-3 py-1.5" title="以澜台银行时钟为准（演示时可能被快进或拨到夜间）">
        <span className="text-[11px] text-ink-3">银行时间</span>
        <span className="font-mono text-[13px] tabular-nums">{statusError ? "连不上运行时" : bankClock(bankIso)}</span>
        {night && !statusError && <span className="rounded bg-[#1d2340] px-1.5 py-px text-[10px] text-white">夜间</span>}
      </div>

      <div className="flex items-center gap-2">
        {status?.authorized ? (
          <span className="flex items-center gap-1.5 rounded-lg bg-green-soft px-3 py-1.5 text-[12px] text-green">
            <span className="size-1.5 rounded-full bg-green" />
            已授权{left != null && left > 0 ? ` · 剩余 ${duration(left)}` : ""}
          </span>
        ) : (
          <a
            href={EXECUTOR_URL}
            target="_blank"
            rel="noopener noreferrer"
            className="flex items-center gap-1.5 rounded-lg bg-yellow-soft px-3 py-1.5 text-[12px] text-yellow hover:underline"
          >
            <span className="size-1.5 rounded-full bg-yellow" />
            未授权 · 去授权接入页
          </a>
        )}
      </div>

      <div className="ml-auto flex items-center gap-2">
        <span className="font-mono text-[11px] text-ink-3" title="会话编号">会话 {sessionId}</span>
        <button
          type="button"
          onClick={toggleHistory}
          className={`rounded-lg border px-3 py-1.5 text-[12px] ${historyOpen ? "border-brand/30 bg-brand-soft text-brand-ink" : "border-line hover:bg-canvas"}`}
        >
          历史对话
        </button>
        <button
          type="button"
          onClick={() => void newConversation()}
          disabled={!!pending}
          className="rounded-lg border border-line px-3 py-1.5 text-[12px] hover:bg-canvas disabled:opacity-40"
        >
          新对话
        </button>
        <button
          type="button"
          onClick={() => openReplay()}
          disabled={traces.length === 0}
          className="rounded-lg border border-line px-3 py-1.5 text-[12px] hover:bg-canvas disabled:opacity-40"
        >
          审计回放
        </button>
        <button
          type="button"
          onClick={toggleConsole}
          className={`rounded-lg border px-3 py-1.5 text-[12px] ${consoleOpen ? "border-brand/30 bg-brand-soft text-brand-ink" : "border-line hover:bg-canvas"}`}
        >
          安全控制台
        </button>
      </div>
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
