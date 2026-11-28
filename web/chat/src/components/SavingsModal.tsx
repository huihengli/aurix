// 自动存钱管理弹窗（docs/前端设计.md 预算日历 · 自动存钱，docs/自动存钱设计.md §7）。
//
// 这里**不直接改本地数据**：表单只是"话术生成器"，提交时把结构化输入交给对话，由计划校验与
// 确认框决定是否落库（与「固定收入」弹窗、日历上的「设置提醒」同一模式）。
// 交互与动效沿用 `IncomeModal`：门户挂载、遮罩淡入、卡片 rise 入场、Esc/点遮罩关闭、Tab 在框内循环。
import { motion, useReducedMotion } from "motion/react";
import { type KeyboardEvent, useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { Icon } from "@shared/Icon";
import { ease, enter } from "@shared/motion";
import type { SavingsPlan } from "../cashCalendar";

/** 金额只收纯数字（可带两位小数）：拼进话术时原样保留，金额来源才对得上 */
const AMOUNT_INPUT = /^\d{1,12}(\.\d{1,2})?$/;
const CADENCES = [
  { value: "1", label: "每天" },
  { value: "3", label: "每 3 天" },
  { value: "7", label: "每周" },
];
const day = (value: string) => `${Number(value.slice(5, 7))} 月 ${Number(value.slice(8))} 日`;
const field =
  "mt-1 block h-9 rounded-lg border border-line bg-surface px-2 text-sm text-ink focus:border-brand focus:ring-2 focus:ring-brand/20 focus:outline-none";

export type SavingsDraft = {
  purpose: string;
  target: string;
  deadline: string;
  cadence: string;
  accountId: string;
};

/** 计划状态：界面用中文说清楚，别把 at_risk 这类内部词直接摆给用户 */
const STATUS_TEXT: Record<string, string> = {
  active: "攒钱中",
  at_risk: "已暂停，等你决定",
  completed: "已攒满，等到期释放",
};

function Progress({ plan }: { plan: SavingsPlan }) {
  const ratio = Math.max(0, Math.min(1, Number.isFinite(plan.progress) ? plan.progress : 0));
  return (
    <span className="flex min-w-0 flex-1 items-center gap-2">
      <span className="h-1.5 min-w-0 flex-1 rounded-full bg-sunken" aria-hidden="true">
        <span className="block h-1.5 rounded-full bg-brand" style={{ width: `${Math.round(ratio * 100)}%` }} />
      </span>
      <span className="shrink-0 text-[12px] tabular-nums text-ink-2">{Math.round(ratio * 100)}%</span>
    </span>
  );
}

export function SavingsModal({
  plans,
  accounts,
  today,
  busy,
  onAdd,
  onStop,
  onClose,
}: {
  plans: SavingsPlan[];
  accounts: { id: string; name: string }[];
  today: string;
  busy: boolean;
  onAdd: (draft: SavingsDraft) => void;
  onStop: (plan: SavingsPlan) => void;
  onClose: () => void;
}) {
  const reduce = useReducedMotion();
  const box = useRef<HTMLDivElement>(null);
  const [purpose, setPurpose] = useState("");
  const [target, setTarget] = useState("");
  // 默认留出一周：今天存第一期，截止日当天这笔钱刚好攒满并释放
  const [deadline, setDeadline] = useState("");
  const [cadence, setCadence] = useState("1");
  const [account, setAccount] = useState(accounts.length === 1 ? accounts[0]!.id : "");
  const [error, setError] = useState("");

  useEffect(() => {
    box.current?.focus();
  }, []);

  /** Esc 关闭；Tab 在弹窗内循环，焦点不跑到遮罩后面的页面上 */
  const onKey = (event: KeyboardEvent) => {
    if (event.key === "Escape") {
      event.stopPropagation();
      onClose();
      return;
    }
    if (event.key !== "Tab") return;
    const items = [...(box.current?.querySelectorAll<HTMLElement>("button, input, select") ?? [])]
      .filter((item) => !item.hasAttribute("disabled") && item.tabIndex >= 0);
    const first = items[0];
    const last = items[items.length - 1];
    if (event.shiftKey && document.activeElement === first) {
      event.preventDefault();
      last?.focus();
    } else if (!event.shiftKey && document.activeElement === last) {
      event.preventDefault();
      first?.focus();
    }
  };

  function submit() {
    const trimmed = purpose.trim();
    if (!trimmed) return setError("先填这笔钱打算用来干什么，比如 买手机、交学费");
    if (!AMOUNT_INPUT.test(target.trim()) || Number(target.trim()) <= 0) {
      return setError("目标金额只填数字，最多两位小数");
    }
    if (!/^\d{4}-\d{2}-\d{2}$/.test(deadline)) return setError("选一个要攒到的日子");
    if (deadline <= today) return setError("要攒到的日子得晚于今天；当天就要用的钱请改成资金预留");
    if (!account) return setError("选一个付款账户");
    setError("");
    onAdd({ purpose: trimmed, target: target.trim(), deadline, cadence, accountId: account });
  }

  return createPortal(
    <motion.div
      className="fixed inset-0 z-40 flex items-center justify-center bg-ink/25 p-4 backdrop-blur-[2px]"
      initial={{ opacity: 0 }}
      animate={{ opacity: 1 }}
      exit={{ opacity: 0 }}
      transition={{ duration: 0.16, ease: ease.out }}
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) onClose();
      }}
    >
      <motion.div
        ref={box}
        tabIndex={-1}
        role="dialog"
        aria-modal="true"
        aria-label="自动存钱管理"
        onKeyDown={onKey}
        initial={reduce ? false : { opacity: 0, y: 10, scale: 0.985 }}
        animate={{ opacity: 1, y: 0, scale: 1 }}
        exit={reduce ? { opacity: 0 } : { opacity: 0, y: 8, scale: 0.985 }}
        transition={enter.rise}
        className="flex max-h-[calc(100vh-32px)] w-[600px] max-w-full flex-col overflow-hidden rounded-[18px] border border-line bg-surface shadow-pop outline-none"
      >
        <header className="flex shrink-0 items-center gap-2 border-b border-line px-5 py-3.5">
          <span className="grid size-6 place-items-center rounded-lg bg-brand-soft text-brand-ink">
            <Icon name="calendar" size={14} strokeWidth={2} />
          </span>
          <h2 className="text-[15px] font-semibold text-ink">自动存钱</h2>
          <span className="text-[12px] text-ink-3">{plans.length > 0 ? `${plans.length} 个计划` : "还没有"}</span>
          <button
            type="button"
            onClick={onClose}
            aria-label="关闭"
            className="ml-auto grid size-7 place-items-center rounded-md text-ink-3 transition-colors hover:bg-sunken hover:text-ink"
          >
            <Icon name="x" size={15} strokeWidth={1.75} />
          </button>
        </header>

        <div className="scrollbar-none min-h-0 flex-1 overflow-y-auto px-5 py-4">
          <p className="text-[12px] leading-relaxed text-ink-3">
            自动存钱只是把目标金额分摊到每天，并在 Aurix 里把这部分额度占用起来——钱不会从你的账户转走，
            也不是银行冻结；刷卡、自动代扣不经过我，仍可能用到它。到截止日占用释放，真要把钱转出去
            还要你在确认框里确认。新增与停用都要经对话里的确认框确认。
          </p>

          {plans.length === 0 ? (
            <p className="mt-4 rounded-xl border border-dashed border-line px-4 py-5 text-center text-[13px] text-ink-3">
              还没有存钱计划。比如 11 月 11 日之前攒出 200 元，在下面填一行就行。
            </p>
          ) : (
            <ul className="mt-4 space-y-2" aria-label="存钱计划列表">
              {plans.map((plan, index) => (
                <motion.li
                  key={plan.id}
                  initial={reduce ? false : { opacity: 0, y: 6 }}
                  animate={{ opacity: 1, y: 0 }}
                  transition={{ ...enter.rise, delay: reduce ? 0 : index * 0.04 }}
                  className="rounded-xl border border-line bg-paper px-3.5 py-2.5"
                >
                  <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
                    <span className="text-[14px] font-medium text-ink">{plan.purpose}</span>
                    <span className="text-[13px] font-medium tabular-nums text-ink">
                      {plan.saved} / {plan.target} 元
                    </span>
                    <span className="text-[12px] text-ink-3">
                      {plan.cadenceDays === 1 ? "每天" : `每 ${plan.cadenceDays} 天`} {plan.perAmount} 元
                      · 共 {plan.installments} 期 · {day(plan.deadline)} 截止
                      {plan.nextDate ? ` · 下一期 ${day(plan.nextDate)}` : ""}
                    </span>
                    <button
                      type="button"
                      disabled={busy}
                      onClick={() => onStop(plan)}
                      className="ml-auto flex items-center gap-1 rounded-lg border border-red/25 bg-red-soft px-2.5 py-1 text-[12px] font-medium text-red transition-all duration-150 hover:border-red hover:bg-red hover:text-white hover:shadow-sm active:scale-[0.97] disabled:pointer-events-none disabled:opacity-40"
                    >
                      <Icon name="x" size={12} strokeWidth={2.25} />
                      停用「{plan.purpose}」
                    </button>
                  </div>
                  <div className="mt-2 flex items-center gap-2">
                    <Progress plan={plan} />
                    <span className="shrink-0 text-[11.5px] text-ink-3">{STATUS_TEXT[plan.status] ?? plan.status}</span>
                  </div>
                </motion.li>
              ))}
            </ul>
          )}

          <div className="mt-5 border-t border-line pt-4">
            <div className="mb-2 text-[13px] font-semibold text-ink">新增一个计划</div>
            <div className="flex flex-wrap items-end gap-2">
              <label className="text-[12px] text-ink-2">
                这笔钱的用途
                <input
                  value={purpose}
                  onChange={(event) => setPurpose(event.target.value)}
                  placeholder="买手机"
                  className={field + " w-32"}
                />
              </label>
              <label className="text-[12px] text-ink-2">
                目标金额（元）
                <input
                  value={target}
                  onChange={(event) => setTarget(event.target.value)}
                  inputMode="decimal"
                  placeholder="200"
                  className={field + " w-28 tabular-nums"}
                />
              </label>
              <label className="text-[12px] text-ink-2">
                要攒到哪天
                <input
                  type="date"
                  value={deadline}
                  min={today}
                  onChange={(event) => setDeadline(event.target.value)}
                  className={field + " w-40 tabular-nums"}
                />
              </label>
              <label className="text-[12px] text-ink-2">
                多久存一次
                <select value={cadence} onChange={(event) => setCadence(event.target.value)} className={field + " w-24"}>
                  {CADENCES.map((item) => <option key={item.value} value={item.value}>{item.label}</option>)}
                </select>
              </label>
              {accounts.length > 1 && (
                <label className="text-[12px] text-ink-2">
                  付款账户
                  <select value={account} onChange={(event) => setAccount(event.target.value)} className={field + " max-w-[168px]"}>
                    {accounts.map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}
                  </select>
                </label>
              )}
            </div>
            <div className="mt-3 flex items-center gap-3">
              <button
                type="button"
                disabled={busy}
                onClick={submit}
                className="flex h-9 items-center gap-1.5 rounded-[10px] bg-ink px-4 text-[13px] font-medium text-white transition-colors hover:bg-ink/85 disabled:opacity-40"
              >
                <Icon name="plus" size={14} strokeWidth={2} />
                添加
              </button>
              <span className="text-[11.5px] text-ink-3">每期金额与期数由系统按目标与日子分摊，确认框里会写清楚。</span>
            </div>
            {error && (
              <motion.p
                role="alert"
                initial={reduce ? false : { opacity: 0, y: -4 }}
                animate={{ opacity: 1, y: 0 }}
                className="mt-2 text-[12px] text-red"
              >
                {error}
              </motion.p>
            )}
          </div>
        </div>

        <footer className="shrink-0 border-t border-line px-5 py-3 text-[11.5px] text-ink-3">
          每天最多存 1000 元、最长 366 天；余额不够的那一期会往后顺延，不会自动加钱。
        </footer>
      </motion.div>
    </motion.div>,
    document.body,
  );
}
