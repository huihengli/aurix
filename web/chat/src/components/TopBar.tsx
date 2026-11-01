// 顶栏：品牌、银行时间、可信徽章、会话与主操作。信息降噪，把状态做成一眼可读的徽章。
import { AURIX_LOGO_URL } from "@shared/logo";
import { bankClock, duration } from "@shared/format";
import { authLost } from "../api";
import { bankNow, useChat } from "../store";
import { useNow } from "../useNow";

/** 可信徽章：授权 / 未授权 / 锁定。左侧光条 + 图标，不闪不闹。 */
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
      ? { wrap: "bg-green-soft text-green border-green/20", dot: "bg-green" }
      : state === "danger"
        ? { wrap: "bg-red-soft text-red border-red/20", dot: "bg-red" }
        : { wrap: "bg-yellow-soft text-yellow border-yellow/20", dot: "bg-yellow" };

  const body = (
    <>
      <span className={`size-1.5 rounded-full ${tone.dot}`} />
      <span className="text-[12px] font-medium">{label}</span>
    </>
  );

  if (!onClick) {
    return (
      <span
        className={`flex items-center gap-1.5 rounded-lg border px-2.5 py-1.5 ${tone.wrap}`}
        title="授权状态由确认执行器核验"
      >
        {body}
      </span>
    );
  }

  return (
    <button
      type="button"
      onClick={onClick}
      className={`flex items-center gap-1.5 rounded-lg border px-2.5 py-1.5 hover:underline ${tone.wrap}`}
    >
      {body}
    </button>
  );
}

function ToolButton({
  children,
  onClick,
  active,
  disabled,
  title,
}: {
  children: React.ReactNode;
  onClick: () => void;
  active?: boolean;
  disabled?: boolean;
  title?: string;
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      disabled={disabled}
      title={title}
      className={`rounded-lg border px-2.5 py-1.5 text-[12px] transition-colors disabled:opacity-40 ${
        active ? "border-brand/30 bg-brand-soft text-brand-ink" : "border-line bg-surface text-ink-2 hover:bg-canvas"
      }`}
    >
      {children}
    </button>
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
    traces,
    pending,
    locked,
    historyOpen,
    toggleHistory,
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

  return (
    <header className="flex h-14 shrink-0 items-center gap-3 border-b border-line bg-surface/90 px-5 backdrop-blur">
      <div className="flex items-center gap-2.5">
        <img
          src={AURIX_LOGO_URL}
          alt=""
          width={32}
          height={32}
          className="size-8 rounded-[10px] shadow-glow"
        />
        <div>
          <div className="text-[15px] font-semibold leading-tight tracking-[-0.01em]">Aurix</div>
          <div className="text-[11px] leading-tight text-ink-3">个人银行助手</div>
        </div>
      </div>

      <div
        className="ml-3 flex items-center gap-2 rounded-lg border border-line bg-canvas px-2.5 py-1.5"
        title="以澜台银行时钟为准（演示时可能被快进或拨到夜间）"
      >
        <span className="text-[10px] font-medium tracking-wide text-ink-3">银行时间</span>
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

      <div className="ml-auto flex items-center gap-2">
        <span className="font-mono text-[11px] text-ink-3" title="会话编号">
          会话 {sessionId}
        </span>
        <ToolButton onClick={toggleHistory} active={historyOpen}>
          历史对话
        </ToolButton>
        <ToolButton onClick={() => void newConversation()} disabled={!!pending} title="有在途轮次时不可切换">
          新对话
        </ToolButton>
        <ToolButton onClick={() => openReplay()} disabled={traces.length === 0}>
          审计回放
        </ToolButton>
        <ToolButton onClick={toggleConsole} active={consoleOpen}>
          安全控制台
        </ToolButton>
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
