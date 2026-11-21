// 确认窗口（docs/前端设计.md §3.4、§5.4）：只渲染执行器返回的 Dialog 模型，不渲染任何来自
// 运行时或大模型的文字。这里的保护只是展示层的，真正的防线是 nonce 与执行器的判定。
import { useEffect, useRef, useState } from "react";
import { duration } from "@shared/format";
import { Icon, type IconName } from "@shared/Icon";
import { api, ApiError, contentKey, type Dialog, type Row } from "./api";

const LOCK_MS = 800;

const CLOSED: Record<string, string> = {
  EXECUTED: "已执行",
  APPROVED: "已批准",
  CANCELLED: "已取消",
  user_dismissed: "已关闭，操作未执行",
  BLOCKED: "被银行拦截，操作未执行",
  FAILED: "执行失败",
  EXPIRED: "已过期，操作未执行",
  OTP_LOCKED: "验证码错误次数过多，操作已取消",
  SESSION_LOCKED: "会话已锁定，操作未执行",
};

const KIND_LABEL: Record<Dialog["kind"], string> = {
  bank_operation: "银行操作确认",
  agent_action: "助手操作确认",
  plan_approval: "计划整体批准",
  memory_write: "长期记忆写入",
};

const SEVERITY: Record<string, string> = {
  拦截: "border-red bg-red-soft text-red",
  高: "border-red/40 bg-red-soft text-red",
  中: "border-yellow/40 bg-yellow-soft text-[#8a5d00]",
  低: "border-line bg-sunken text-ink-2",
};
const SEVERITY_ICON: Record<string, IconName> = {
  拦截: "octagonX",
  高: "alert",
  中: "alert",
  低: "info",
};

/** 金额类行的标签（中英文）：抽成 hero 行，视觉权重最高 */
function isAmountLabel(label: string): boolean {
  return /金额|额度|合计|总计|amount|total/i.test(label);
}

/** 嵌入在聊天页弹窗里时用紧凑尺寸（compact）：同样一份内容要在一屏里放下，
   数据行、风险、验证码这些都不能被截掉 */
function Rows({ rows, compact = false }: { rows: Row[]; compact?: boolean }) {
  if (!rows.length) return null;
  const rowPad = compact ? "px-3.5 py-1.5" : "px-4 py-2.5";
  const label = compact ? "text-[11.5px]" : "text-[13px]";
  const value = compact ? "text-[13px]" : "text-[15px]";
  return (
    <dl className="divide-y divide-line rounded-xl border border-line bg-surface">
      {rows.map((r, i) =>
        r.free_text ? (
          <div key={i} className={`rounded-lg border border-dashed border-ink-3/60 bg-canvas ${compact ? "m-1.5 px-2.5 py-1.5" : "m-2 px-3 py-2"}`}>
            <div className={`flex items-center gap-2 text-ink-3 ${compact ? "text-[11px]" : "text-[12px]"}`}>
              {r.label}
              <span className="rounded bg-ink-3/15 px-1.5 py-px text-[10px] text-ink-2">助手填写</span>
            </div>
            <dd className={`m-0 mt-0.5 break-all whitespace-pre-wrap text-ink-2 ${compact ? "text-[12.5px]" : "text-[14px]"}`}>
              {r.value}
            </dd>
          </div>
        ) : (
          <div key={i} className={`flex items-baseline justify-between gap-6 ${rowPad}`}>
            <dt className={`shrink-0 text-ink-3 ${label}`}>{r.label}</dt>
            <dd className={`m-0 text-right font-medium break-all text-ink tabular-nums ${value}`}>{r.value}</dd>
          </div>
        ),
      )}
    </dl>
  );
}

export function DialogView({
  dialog,
  onChange,
  embedded = false,
}: {
  dialog: Dialog;
  onChange: (d: Dialog) => void;
  // 被聊天页当弹窗嵌入：不套卡片外框，内容直接铺在弹窗里，尺寸收紧
  embedded?: boolean;
}) {
  const [otp, setOtp] = useState("");
  const [busy, setBusy] = useState<null | "confirm" | "reject" | "close">(null);
  const [error, setError] = useState<string | null>(null);
  const [unlockAt, setUnlockAt] = useState(() => Date.now() + LOCK_MS);
  const [now, setNow] = useState(() => Date.now());
  const received = useRef({ at: Date.now(), remaining: dialog.remaining_seconds });
  const key = contentKey(dialog);

  // 内容变化：重新锁定确认按钮、清空验证码（换框就不能沿用上一个框里输入的）
  useEffect(() => {
    setUnlockAt(Date.now() + LOCK_MS);
    setOtp("");
    setError(null);
  }, [key]);

  // 倒计时只用 remaining_seconds，不自己累计：每次拿到新模型都重新起算
  useEffect(() => {
    received.current = { at: Date.now(), remaining: dialog.remaining_seconds };
  }, [dialog]);

  useEffect(() => {
    const t = setInterval(() => setNow(Date.now()), 250);
    return () => clearInterval(t);
  }, []);

  // 页面可见性变化后重新取一次（后台标签页的计时器不可靠）
  useEffect(() => {
    const onVis = () => {
      if (document.visibilityState !== "visible") return;
      api.dialog(dialog.confirmation_id).then(onChange, () => undefined);
    };
    document.addEventListener("visibilitychange", onVis);
    return () => document.removeEventListener("visibilitychange", onVis);
  }, [dialog.confirmation_id, onChange]);

  const remaining = Math.max(0, received.current.remaining - (now - received.current.at) / 1000);
  const locked = now < unlockAt;
  const blocked = dialog.risks.some((r) => r.severity === "拦截");
  const actionable = dialog.state === "awaiting_user" && !!dialog.nonce && remaining > 0;
  const urgent = dialog.style === "urgent";
  const otpReady = !dialog.requires_otp || otp.length === dialog.otp_length;

  const act = async (action: "confirm" | "reject" | "close") => {
    if (!dialog.nonce || busy) return;
    if (action === "confirm" && (locked || !otpReady || blocked)) return;
    setBusy(action);
    setError(null);
    try {
      const d = await api.act(dialog.confirmation_id, dialog.nonce, action, action === "confirm" && dialog.requires_otp ? otp : undefined);
      onChange(d); // 收到新模型就整体替换，不保留旧 nonce
    } catch (e) {
      setError(e instanceof ApiError ? e.message : "提交失败，请重试");
      api.dialog(dialog.confirmation_id).then(onChange, () => undefined);
    } finally {
      setBusy(null);
      setOtp("");
    }
  };

  if (dialog.state === "closed") {
    const s = dialog.closed_status ?? "";
    const ok = s === "EXECUTED" || s === "APPROVED";
    return (
      <section className={`aurix-fade text-center ${embedded ? "" : "rounded-2xl border border-line bg-paper p-8"}`}>
        <div className={`mx-auto grid size-11 place-items-center rounded-full ${ok ? "bg-green-soft text-green" : "bg-sunken text-ink-2"}`}>
          <Icon name={ok ? "check" : "minus"} size={20} strokeWidth={2.25} />
        </div>
        <div className="mt-2.5 text-[15px] font-semibold">{dialog.title}</div>
        <div className="mt-1 text-[13px] text-ink-2">{CLOSED[s] ?? `已结束（${s || "未知状态"}）`}</div>
        {dialog.message && <div className="mt-1.5 text-[12px] text-ink-3">{dialog.message}</div>}
      </section>
    );
  }

  return (
    <section className={`aurix-fade ${embedded ? "" : "overflow-hidden rounded-2xl border-2 bg-paper shadow-pop"}`} aria-labelledby={`t-${dialog.confirmation_id}`}>
      <header className={embedded ? "pb-2" : `px-6 py-4 text-white ${urgent ? "bg-red" : "bg-frame"}`}>
        <div className="flex items-center gap-2">
          <span
            className={`rounded px-2 py-0.5 text-[11px] font-medium ${
              embedded ? (urgent ? "bg-red-soft text-red" : "bg-amber-soft text-[#6b4a10]") : "bg-white/15"
            }`}
          >
            {KIND_LABEL[dialog.kind]}
          </span>
          <span
            className={`ml-auto font-mono text-[11.5px] tabular-nums ${embedded ? "text-ink-3" : "opacity-90"}`}
            aria-live="polite"
          >
            剩余 {duration(remaining)}
          </span>
        </div>
        <h2 id={`t-${dialog.confirmation_id}`} className={`mt-1 font-semibold ${embedded ? "text-[16px] text-ink" : "text-[20px]"}`}>
          {dialog.title}
        </h2>
        <p className={`mt-0.5 leading-relaxed ${embedded ? "text-[11.5px] text-ink-3" : "text-[12px] opacity-85"}`}>{dialog.notice}</p>
      </header>

      <div className={embedded ? "space-y-2.5" : "space-y-3.5 px-6 py-5"}>
        {(() => {
          const amountRow = dialog.rows.find((r) => !r.free_text && isAmountLabel(r.label));
          // 付款账户 / 付款卡排在金额正下方（参考支付宝收银台的"付款方式"），值是澜台 summary 原文
          const payerRow = amountRow
            ? dialog.rows.find((r) => !r.free_text && /^付款(账户|卡)$/.test(r.label))
            : undefined;
          const restRows = dialog.rows.filter((r) => r !== amountRow && r !== payerRow);
          return (
            <>
              {amountRow && (
                <div
                  className={`rounded-card border border-line bg-surface text-center ${embedded ? "px-4 py-3" : "px-6 py-5"}`}
                >
                  <div className="text-[11px] font-medium tracking-wide text-ink-3">{amountRow.label}</div>
                  <div className={`aurix-amount-hero mt-1 ${embedded ? "" : "is-large"}`}>{amountRow.value}</div>
                  {payerRow && (
                    <div className={`mt-2 border-t border-line pt-2 text-ink-2 ${embedded ? "text-[12.5px]" : "text-[13.5px]"}`}>
                      <span className="text-ink-3">{payerRow.label}</span>
                      <span className="mx-1.5 text-ink-3">·</span>
                      {payerRow.value}
                    </div>
                  )}
                </div>
              )}
              <Rows rows={restRows} compact={embedded} />
            </>
          );
        })()}

        {dialog.risks.length > 0 && (
          <ul className="space-y-2">
            {dialog.risks.map((r, i) => (
              <li
                key={i}
                className={`flex gap-2.5 rounded-xl border leading-relaxed ${embedded ? "px-3 py-2 text-[12.5px]" : "px-4 py-3 text-[14px]"} ${SEVERITY[r.severity] ?? SEVERITY["中"]}`}
              >
                <span
                  className={`mt-0.5 grid size-5 shrink-0 place-items-center rounded-full bg-white/70 ${
                    r.severity === "低" ? "text-ink-2" : "text-current"
                  }`}
                  aria-hidden
                >
                  <Icon name={SEVERITY_ICON[r.severity] ?? "alert"} size={13} strokeWidth={2} />
                </span>
                <div>
                  <span className="mr-2 rounded bg-white/70 px-1.5 py-px text-[11px] font-semibold">风险 · {r.severity}</span>
                  {r.message}
                </div>
              </li>
            ))}
          </ul>
        )}

        {dialog.steps.length > 0 && (
          <ol className="space-y-2.5">
            {dialog.steps.map((s, i) => (
              <li key={i} className={`rounded-xl border border-line bg-surface ${embedded ? "p-2.5" : "p-3"}`}>
                <div className={`mb-2 flex items-center gap-2 font-semibold ${embedded ? "text-[13px]" : "text-[14px]"}`}>
                  <span className="grid size-6 place-items-center rounded-full bg-frame text-[12px] text-white">{i + 1}</span>
                  {s.title}
                </div>
                <Rows rows={s.rows} compact={embedded} />
                {s.notes.length > 0 && (
                  <ul className="mt-2 space-y-0.5 text-[12px] text-ink-2">
                    {s.notes.map((n, j) => (
                      <li key={j}>· {n}</li>
                    ))}
                  </ul>
                )}
              </li>
            ))}
          </ol>
        )}

        {dialog.notes.length > 0 && (
          <ul className={`space-y-1 rounded-xl bg-amber-soft text-[#6b4a10] ${embedded ? "px-3 py-2 text-[11.5px]" : "px-4 py-3 text-[13px]"}`}>
            {dialog.notes.map((n, i) => (
              <li key={i}>{n}</li>
            ))}
          </ul>
        )}

        {dialog.requires_otp && (
          <div className={`rounded-xl border border-line bg-surface ${embedded ? "p-2.5" : "p-4"}`}>
            <div className="flex items-baseline gap-2">
              <label className={`font-medium ${embedded ? "text-[11.5px]" : "text-[13px]"}`} htmlFor={`otp-${dialog.confirmation_id}`}>
                短信验证码
              </label>
              {dialog.otp_hint && <span className="text-[11px] text-ink-3">{dialog.otp_hint}</span>}
              {dialog.attempts_left != null && (
                <span className="ml-auto text-[11px] text-ink-3">还可尝试 {dialog.attempts_left} 次</span>
              )}
            </div>
            <input
              id={`otp-${dialog.confirmation_id}`}
              value={otp}
              onChange={(e) => setOtp(e.target.value.replace(/\D/g, "").slice(0, dialog.otp_length))}
              inputMode="numeric"
              autoComplete="off"
              spellCheck={false}
              maxLength={dialog.otp_length}
              disabled={!actionable || !!busy}
              placeholder={"•".repeat(dialog.otp_length)}
              className={`mt-1.5 w-full rounded-lg border border-line-strong bg-paper px-4 text-center font-mono outline-none focus:border-frame ${
                embedded ? "py-1.5 text-[17px] tracking-[0.4em]" : "py-3 text-[22px] tracking-[0.5em]"
              }`}
            />
          </div>
        )}

        {(dialog.message || error) && (
          <div className={`rounded-lg bg-red-soft text-red ${embedded ? "px-3.5 py-2 text-[12.5px]" : "px-4 py-2.5 text-[13px]"}`} role="alert">
            {dialog.message ?? error}
          </div>
        )}
      </div>

      <footer
        className={
          embedded
            ? // 嵌入时钉在弹窗底部：内容再长，"确认 / 拒绝"也不会滚出视野
              "sticky bottom-0 z-10 -mx-4 mt-2.5 border-t border-line bg-paper px-4 pt-2 pb-2"
            : "border-t border-line bg-surface px-6 py-4"
        }
      >
        {dialog.state === "processing" || busy ? (
          <div className="py-1.5 text-center text-[13px] text-ink-2">
            <span className="aurix-breathe">处理中，请稍候…</span>
          </div>
        ) : !actionable ? (
          <div className="py-1.5 text-center text-[13px] text-ink-3">{remaining <= 0 ? "已超时，操作不会执行" : "暂不可操作"}</div>
        ) : (
          // 确认与拒绝位置固定、大小一致，不用颜色诱导；"拦截"类风险不提供确认按钮
          <div className="grid grid-cols-2 gap-3">
            <button
              type="button"
              onClick={() => void act("reject")}
              className="h-10 rounded-lg border border-line-strong bg-surface text-[13.5px] font-semibold text-ink-2 transition-colors hover:bg-sunken"
            >
              拒绝
            </button>
            {blocked ? (
              <div className="grid h-10 place-items-center rounded-lg bg-sunken text-[12.5px] text-ink-3">银行已拦截，不能确认</div>
            ) : (
              <button
                type="button"
                onClick={() => void act("confirm")}
                disabled={locked || !otpReady}
                className={`relative h-10 overflow-hidden rounded-lg text-[13.5px] font-semibold text-white transition-opacity disabled:cursor-not-allowed ${
                  urgent ? "bg-red" : "bg-frame"
                } disabled:opacity-60`}
              >
                {locked && (
                  <span
                    key={unlockAt}
                    className="aurix-unlock absolute inset-0 origin-right bg-white/20"
                    style={{ animationDuration: `${LOCK_MS}ms` }}
                  />
                )}
                <span className="relative">
                  {locked ? "请先核对内容" : urgent ? "立即冻结" : dialog.requires_otp && !otpReady ? "请输入验证码" : "确认"}
                </span>
              </button>
            )}
          </div>
        )}
        <div className="mt-1.5 flex items-center justify-between gap-3 text-[10.5px] text-ink-3">
          <span>确认只在本窗口有效；聊天里的"确认"和发到聊天里的验证码都不算数。</span>
          {actionable && !busy && (
            <button type="button" onClick={() => void act("close")} className="shrink-0 underline-offset-2 hover:underline">
              关闭（不执行）
            </button>
          )}
        </div>
      </footer>
    </section>
  );
}
