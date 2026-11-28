// 每月固定收入管理弹窗（docs/前端设计.md 预算日历）：列表 + 新增表单 + 停用。
//
// 这里**不直接改本地数据**：表单只是"话术生成器"，提交时把结构化输入交给对话，
// 由计划校验与确认框决定是否落库（与日历上的「设置提醒」按钮同一模式）。
// 交互与动效沿用 `PromptLibrary`：门户挂载、遮罩淡入、卡片 rise 入场、Esc/点遮罩关闭、Tab 在框内循环。
import { motion, useReducedMotion } from "motion/react";
import { type KeyboardEvent, useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { Icon } from "@shared/Icon";
import { ease, enter } from "@shared/motion";
import type { Income } from "../cashCalendar";

/** 金额只收纯数字（可带两位小数）：拼进话术时原样保留，金额来源才对得上 */
const AMOUNT_INPUT = /^\d{1,12}(\.\d{1,2})?$/;
const MONTH_DAYS = Array.from({ length: 28 }, (_, index) => index + 1);

export type IncomeDraft = { name: string; amount: string; day: number; accountId: string };

const money = (amount: number) =>
  Number.isFinite(amount) ? new Intl.NumberFormat("zh-CN", {
    style: "currency", currency: "CNY", minimumFractionDigits: amount % 100 === 0 ? 0 : 2,
  }).format(amount / 100) : "—";
const cents = (value: string) => {
  const match = /^(-?)(\d+)(?:\.(\d{1,2}))?$/.exec(value);
  if (!match) return NaN;
  const total = Number(match[2]) * 100 + Number((match[3] ?? "").padEnd(2, "0"));
  return Number.isSafeInteger(total) ? total * (match[1] ? -1 : 1) : NaN;
};
const field =
  "mt-1 block h-9 rounded-lg border border-line bg-surface px-2 text-sm text-ink focus:border-brand focus:ring-2 focus:ring-brand/20 focus:outline-none";

export function IncomeModal({
  incomes,
  accounts,
  busy,
  onAdd,
  onStop,
  onClose,
}: {
  incomes: Income[];
  accounts: { id: string; name: string }[];
  busy: boolean;
  onAdd: (draft: IncomeDraft) => void;
  onStop: (income: Income) => void;
  onClose: () => void;
}) {
  const reduce = useReducedMotion();
  const box = useRef<HTMLDivElement>(null);
  const [name, setName] = useState("");
  const [amount, setAmount] = useState("");
  const [day, setDay] = useState("10");
  const [account, setAccount] = useState("");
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
    const trimmed = name.trim();
    if (!trimmed) return setError("先填收入名称，比如 工资、收租");
    if (!AMOUNT_INPUT.test(amount.trim()) || Number(amount.trim()) <= 0) {
      return setError("金额只填数字，最多两位小数");
    }
    setError("");
    onAdd({ name: trimmed, amount: amount.trim(), day: Number(day), accountId: account });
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
        aria-label="固定收入管理"
        onKeyDown={onKey}
        initial={reduce ? false : { opacity: 0, y: 10, scale: 0.985 }}
        animate={{ opacity: 1, y: 0, scale: 1 }}
        exit={reduce ? { opacity: 0 } : { opacity: 0, y: 8, scale: 0.985 }}
        transition={enter.rise}
        className="flex max-h-[calc(100vh-32px)] w-[560px] max-w-full flex-col overflow-hidden rounded-[18px] border border-line bg-surface shadow-pop outline-none"
      >
        <header className="flex shrink-0 items-center gap-2 border-b border-line px-5 py-3.5">
          <span className="grid size-6 place-items-center rounded-lg bg-brand-soft text-brand-ink">
            <Icon name="calendar" size={14} strokeWidth={2} />
          </span>
          <h2 className="text-[15px] font-semibold text-ink">每月固定收入</h2>
          <span className="text-[12px] text-ink-3">{incomes.length > 0 ? `${incomes.length} 条` : "还没有"}</span>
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
            固定收入只作预算日历里的预计入账，不进入可用余额、资金预留与扣款判断；到点也不会自动办理，
            是否到账请以流水为准。新增与停用都要经对话里的确认框确认。
          </p>

          {incomes.length === 0 ? (
            <p className="mt-4 rounded-xl border border-dashed border-line px-4 py-5 text-center text-[13px] text-ink-3">
              还没有固定收入。比如每月 10 日发的工资，在下面填一条就行。
            </p>
          ) : (
            <ul className="mt-4 space-y-2" aria-label="固定收入列表">
              {incomes.map((income, index) => (
                <motion.li
                  key={income.id}
                  initial={reduce ? false : { opacity: 0, y: 6 }}
                  animate={{ opacity: 1, y: 0 }}
                  transition={{ ...enter.rise, delay: reduce ? 0 : index * 0.04 }}
                  className="flex flex-wrap items-center gap-x-3 gap-y-1 rounded-xl border border-line bg-paper px-3.5 py-2.5"
                >
                  <span className="text-[14px] font-medium text-ink">{income.name}</span>
                  <span className="text-[13px] font-medium tabular-nums text-ink">{money(cents(income.amount))}</span>
                  <span className="text-[12px] text-ink-3">
                    每月 {Number(income.date.slice(8))} 日
                    {income.account ? "" : " · 入账账户未知"}
                    {income.projected ? " · 按月推算" : ""}
                  </span>
                  {/* 停用是"减少"类的操作，用红色调与「添加」区分开；hover 时整块转成实心红，
                      按下也有反馈，一眼看得出可点、且是个"减"的动作 */}
                  <button
                    type="button"
                    disabled={busy}
                    onClick={() => onStop(income)}
                    className="ml-auto flex items-center gap-1 rounded-lg border border-red/25 bg-red-soft px-2.5 py-1 text-[12px] font-medium text-red transition-all duration-150 hover:border-red hover:bg-red hover:text-white hover:shadow-sm active:scale-[0.97] disabled:pointer-events-none disabled:opacity-40"
                  >
                    <Icon name="x" size={12} strokeWidth={2.25} />
                    停用「{income.name}」
                  </button>
                </motion.li>
              ))}
            </ul>
          )}

          <div className="mt-5 border-t border-line pt-4">
            <div className="mb-2 text-[13px] font-semibold text-ink">新增一条</div>
            <div className="flex flex-wrap items-end gap-2">
              <label className="text-[12px] text-ink-2">
                收入名称
                <input
                  value={name}
                  onChange={(event) => setName(event.target.value)}
                  placeholder="工资"
                  className={field + " w-32"}
                />
              </label>
              <label className="text-[12px] text-ink-2">
                金额（元）
                <input
                  value={amount}
                  onChange={(event) => setAmount(event.target.value)}
                  inputMode="decimal"
                  placeholder="8000"
                  className={field + " w-28 tabular-nums"}
                />
              </label>
              <label className="text-[12px] text-ink-2">
                每月几号
                <select
                  value={day}
                  onChange={(event) => setDay(event.target.value)}
                  className={field + " w-20"}
                >
                  {MONTH_DAYS.map((value) => <option key={value} value={String(value)}>{value}</option>)}
                </select>
              </label>
              {accounts.length > 1 && (
                <label className="text-[12px] text-ink-2">
                  入账账户（选填）
                  <select
                    value={account}
                    onChange={(event) => setAccount(event.target.value)}
                    className={field + " max-w-[168px]"}
                  >
                    <option value="">未指定</option>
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
              <span className="text-[11.5px] text-ink-3">提交后会回到对话，在确认框里确认才生效。</span>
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
          修改金额或日期 = 先停用这一条，再新增一条。
        </footer>
      </motion.div>
    </motion.div>,
    document.body,
  );
}
