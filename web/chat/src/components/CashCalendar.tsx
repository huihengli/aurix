import { AnimatePresence } from "motion/react";
import { useEffect, useState } from "react";
import { Icon } from "@shared/Icon";
import {
  addDays, cents, demoCalendar, forecast,
  type Bill, type CashCalendarData, type Income, type SavingsPlan,
} from "../cashCalendar";
import { useChat } from "../store";
import { AccountPicker } from "./AccountPicker";
import { IncomeModal, type IncomeDraft } from "./IncomeModal";
import { SavingsModal, type SavingsDraft } from "./SavingsModal";

const money = (amount: number) =>
  Number.isFinite(amount) ? new Intl.NumberFormat("zh-CN", {
    style: "currency", currency: "CNY", minimumFractionDigits: amount % 100 === 0 ? 0 : 2,
  }).format(amount / 100) : "—";
const dayLabel = (date: string) => `${Number(date.slice(5, 7))} 月 ${Number(date.slice(8))} 日`;
const action = "rounded-lg border border-line px-3 py-2 text-sm font-medium hover:bg-sunken";
const panel = "rounded-2xl border border-line bg-surface";
const weekdays = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"];

function monthGrid(month: string): (string | null)[] {
  const first = month + "-01";
  const start = new Date(first + "T00:00:00Z");
  const offset = (start.getUTCDay() + 6) % 7;
  start.setUTCMonth(start.getUTCMonth() + 1, 0);
  const length = start.getUTCDate();
  return Array.from({ length: Math.ceil((offset + length) / 7) * 7 }, (_, index) =>
    index < offset || index >= offset + length ? null : addDays(first, index - offset));
}

export function CashCalendar({ onBack }: { onBack: () => void }) {
  const grant = useChat((s) => s.status?.authorized ? s.status.grant_id : null);
  const bankDay = useChat((s) => s.status?.bank_time.slice(0, 10));
  const send = useChat((s) => s.send);
  const chatBusy = useChat((s) => Boolean(s.pending || s.locked));
  const [snapshot, setSnapshot] = useState<{ grant: string; data: CashCalendarData | null }>();
  const [retry, setRetry] = useState(0);
  const [demo, setDemo] = useState(false);
  const [accountId, setAccountId] = useState("");
  const [selected, setSelected] = useState<string>();
  const [monthChoice, setMonthChoice] = useState<string>();
  const [panelOpen, setPanelOpen] = useState(false);
  const [savingsOpen, setSavingsOpen] = useState(false);

  useEffect(() => {
    if (!grant) return;
    const controller = new AbortController();
    void fetch("/cash-calendar", { signal: controller.signal, cache: "no-store" })
      .then((response) => {
        if (!response.ok) throw new Error("calendar unavailable");
        return response.json() as Promise<CashCalendarData>;
      })
      .then((data) => { if (!controller.signal.aborted) setSnapshot({ grant, data }); })
      .catch(() => { if (!controller.signal.aborted) setSnapshot({ grant, data: null }); });
    return () => controller.abort();
  }, [grant, bankDay, retry]);

  const live = snapshot?.grant === grant ? snapshot?.data : undefined;
  const isDemo = demo && !live;
  const data = isDemo ? demoCalendar() : live;
  const account = data?.accounts.find((item) => item.id === accountId) ?? data?.accounts[0];
  const refresh = () => setRetry((value) => value + 1);
  const incomes: Income[] = data?.incomes ?? [];
  const savingPlans: SavingsPlan[] = data?.savingsPlans ?? [];
  const heading = (
    <header className="mb-5 flex flex-wrap items-center justify-between gap-3">
      <div className="flex items-center gap-3">
        <h1 className="text-2xl font-semibold tracking-tight">预算日历</h1>
        {isDemo && <span className="rounded-full bg-brand-soft px-2.5 py-1 text-xs text-brand-ink">示例数据</span>}
      </div>
      <div className="flex items-center gap-2">
        {!isDemo && (
          <>
            <button
              type="button"
              className={action}
              aria-haspopup="dialog"
              aria-expanded={savingsOpen}
              onClick={() => setSavingsOpen((open) => !open)}
            >
              自动存钱{savingPlans.length > 0 ? ` · ${savingPlans.length} 个` : ""}
            </button>
            <button
              type="button"
              className={action}
              aria-haspopup="dialog"
              aria-expanded={panelOpen}
              onClick={() => setPanelOpen((open) => !open)}
            >
              固定收入{incomes.length > 0 ? ` · ${incomes.length} 条` : ""}
            </button>
          </>
        )}
        <button type="button" className={action} onClick={onBack}>返回对话</button>
      </div>
    </header>
  );

  if (!data || !account) return (
    <main className="min-h-0 flex-1 overflow-auto px-6 py-5">
      {heading}
      <section className={panel + " p-6"} aria-label="预算日历数据">
        <p className="mb-3 text-sm text-ink-2">
          {!grant ? "连接澜台后查看未来支出和预计余额。" :
            live === undefined ? "正在读取资金安排…" :
            live === null ? "暂时无法读取资金安排。" : "暂无可用于预测的账户余额。"}
        </p>
        {grant && <button className={action + " mr-2"} onClick={refresh}>刷新</button>}
        <button className={action} onClick={() => setDemo(true)}>查看示例</button>
      </section>
    </main>
  );

  const rows = forecast(data, account.id);
  const byDate = new Map(rows.map((row) => [row.date, row]));
  const week = rows.slice(0, 7);
  const upcoming = week.flatMap((row) => row.bills);
  const gap = rows.find((row) => row.spendable < 0);
  const lastDay = addDays(data.today, 29);
  const months = [...new Set(rows.map((row) => row.date.slice(0, 7)))];
  const defaultDay = gap?.date ?? upcoming[0]?.date ?? data.today;
  const month = monthChoice && months.includes(monthChoice) ? monthChoice : defaultDay.slice(0, 7);
  const monthIndex = months.indexOf(month);
  const current = rows.find((row) => row.date === selected && row.date.startsWith(month))
    ?? rows.find((row) => row.date === defaultDay && row.date.startsWith(month))
    ?? rows.find((row) => row.date.startsWith(month));
  const hasUnmappedBills = data.bills.some((bill) => !data.accounts.some((item) => item.id === bill.account));
  const hasUnmappedIncomes = incomes.some((income) => !data.accounts.some((item) => item.id === income.account));
  const accountSavingsPlans = savingPlans.filter((plan) => plan.account === account.id);

  // 日期格只放当天净额：预计入账为正、预计支出为负、预留到期释放为正，格子按净额方向整格变色。
  // 净额只是"当天变动"，不是可用余额——预计收入不进 balance / spendable（见 `cashCalendar.ts`）。
  function dayTone(row?: { net: number; scheduledOut: number; releasedAmount: number }) {
    if (!row) return "border-line/60 bg-surface";
    if (row.net < 0) return "border-red/40 bg-red-soft";
    if (row.net > 0) return "border-green/40 bg-green-soft";
    if (row.scheduledOut > 0 || row.releasedAmount > 0) return "border-line/60 bg-sunken";
    return "border-line/60 bg-surface";
  }
  function daySummary(row: {
    net: number; scheduledOut: number; releasedAmount: number; incomeTotal: number;
    savingsToday: number; savingsHeld: number; savingsPlansActive: string[];
  }) {
    const parts: string[] = [];
    if (row.net < 0) parts.push(`当天净流出 ${money(-row.net)}`);
    else if (row.net > 0) parts.push(`当天净流入 ${money(row.net)}`);
    // 收支正好相抵（含"工资到账正好抵掉房租"）：格子里显示 ±¥0，读屏时说清当天确实有变动
    else if (row.scheduledOut > 0 || row.releasedAmount > 0 || row.incomeTotal > 0) parts.push("当天净变动 ¥0");
    // 自动存钱不进净额（不是花掉），但要让读屏知道这天有没有存钱计划在占着
    if (row.savingsToday > 0) {
      const who = row.savingsPlansActive.join("、");
      parts.push(`当天自动存钱 ${money(row.savingsToday)}${who ? `（${who}）` : ""}，只是占用不含花掉`);
    } else if (row.savingsHeld > 0) {
      parts.push(`自动存钱占用中 ${money(row.savingsHeld)}`);
    }
    return parts.length > 0 ? `，${parts.join("，")}` : "";
  }

  function selectDay(day: string) {
    setMonthChoice(day.slice(0, 7));
    setSelected(day);
  }

  function requestReminder(bill: Bill) {
    if (!bill.reminderKey || bill.reminderSet || useChat.getState().pending) return;
    void send(`请在 ${bill.date} 提醒我核对「${bill.name}」账单（仅提醒，日历编号 ${bill.reminderKey}）`);
    onBack();
  }

  /** 弹窗表单只是"话术生成器"：写库仍要经对话 → 计划校验 → 用户在确认框里确认，界面不直接改数据。 */
  function addIncome(draft: IncomeDraft) {
    const picked = data?.accounts.find((item) => item.id === draft.accountId);
    const where = picked ? `，打到${picked.name.replace(/\s*\*+\d+\s*/g, "").trim() || "这个账户"}` : "";
    void send(`每月 ${draft.day} 日有 ${draft.amount} 元的${draft.name}收入${where}，记进预算日历（固定收入）`);
    onBack();
  }

  function stopIncome(income: Income) {
    void send(`取消「${income.name}」这条固定收入（编号 ${income.id}）`);
    onBack();
  }

  /** 自动存钱的新增与停用：同样只拼话术，写库仍走计划校验与确认框。 */
  function addSavings(draft: SavingsDraft) {
    const picked = data?.accounts.find((item) => item.id === draft.accountId);
    const where = picked
      ? `，从${picked.name.replace(/\s*\*+\d+\s*/g, "").trim() || "这个账户"}出`
      : "";
    const every = draft.cadence === "1" ? "每天" : draft.cadence === "7" ? "每周" : `每 ${draft.cadence} 天`;
    void send(`到 ${draft.deadline} 之前我要攒出 ${draft.target} 元${draft.purpose}，${every}存一次${where}`);
    onBack();
  }

  function stopSavings(plan: SavingsPlan) {
    void send(`停用「${plan.purpose}」这个自动存钱计划（编号 ${plan.id}）`);
    onBack();
  }

  return (
    <main className="min-h-0 flex-1 overflow-auto bg-sunken/40 px-6 py-5">
      <div className="mx-auto max-w-[1340px]">
        {heading}
        <AnimatePresence>
          {savingsOpen && (
            <SavingsModal
              plans={savingPlans.filter((plan) => plan.account === account.id)}
              accounts={data.accounts}
              today={data.today}
              busy={chatBusy}
              onAdd={addSavings}
              onStop={stopSavings}
              onClose={() => setSavingsOpen(false)}
            />
          )}
          {panelOpen && (
            <IncomeModal
              incomes={incomes}
              accounts={data.accounts}
              busy={chatBusy}
              onAdd={addIncome}
              onStop={stopIncome}
              onClose={() => setPanelOpen(false)}
            />
          )}
        </AnimatePresence>
        <section aria-label="未来 7 天资金概览" className={panel + " mb-4 grid grid-cols-3 items-center divide-x divide-line py-4"}>
          <div className="px-5">
            <p className="font-semibold">未来 7 天 · {upcoming.length} 笔待支付</p>
            {gap && <button className="mt-1 text-left text-sm font-medium text-red underline-offset-4 hover:underline"
              onClick={() => selectDay(gap.date)}>
              {dayLabel(gap.date)}预计差 {money(-gap.spendable)} <span aria-hidden="true">›</span>
            </button>}
          </div>
          <div className="px-5"><p className="text-xs text-ink-2">当前可用</p>
            <p className="text-2xl font-semibold tabular-nums text-brand-ink">{money(cents(account.available))}</p></div>
          <div className="px-5"><p className="text-xs text-ink-2">未来 7 天可支配预算</p>
            <p className="text-2xl font-semibold tabular-nums text-brand-ink">{money(Math.max(0, Math.min(...week.map((row) => row.spendable))))}</p></div>
        </section>

        <div className="grid items-start gap-4 min-[1100px]:grid-cols-[minmax(0,1.65fr)_minmax(280px,1fr)]">
          <section className={panel + " p-4"} aria-label="30 天预算日历">
            <header className="mb-4 flex flex-wrap items-center justify-between gap-3">
              <div className="flex items-center gap-2">
                <button className={action + " disabled:opacity-30"} aria-label="上个月" disabled={monthIndex <= 0}
                  onClick={() => setMonthChoice(months[monthIndex - 1])}>‹</button>
                <h2 className="text-lg font-semibold">{month.slice(0, 4)} 年 {Number(month.slice(5))} 月</h2>
                <button className={action + " disabled:opacity-30"} aria-label="下个月" disabled={monthIndex >= months.length - 1}
                  onClick={() => setMonthChoice(months[monthIndex + 1])}>›</button>
              </div>
              <div className="flex items-center gap-3 text-xs text-ink-2">
                {data.accounts.length > 1 && (
                  <AccountPicker accounts={data.accounts} value={account.id}
                    onChange={(id) => { setAccountId(id); setSelected(undefined); setMonthChoice(undefined); }} />
                )}
                {!isDemo && <button className="flex items-center gap-1 rounded-chip px-1.5 py-1 font-medium text-brand-ink transition-colors hover:bg-brand-soft"
                  onClick={refresh}>
                  <Icon name="refresh" size={13} />刷新
                </button>}
              </div>
            </header>
            <div className="grid grid-cols-7 gap-1" aria-label={`${month} 日历`}>
              {weekdays.map((day) => <div key={day} className="py-2 text-center text-xs font-medium text-ink-2">{day}</div>)}
              {monthGrid(month).map((day, index) => {
                if (!day) return <div key={`empty-${index}`} />;
                const row = byDate.get(day);
                const active = current?.date === day;
                return <button key={day} type="button" disabled={!row} aria-pressed={active}
                  aria-label={row ? `${dayLabel(day)}${daySummary(row)}` : dayLabel(day)}
                  onClick={() => selectDay(day)}
                  className={`flex min-h-[70px] min-w-0 flex-col items-center justify-center gap-1 rounded-lg border px-1 py-2 transition-colors disabled:opacity-40 enabled:hover:brightness-95 ${dayTone(row)} ${active ? "ring-2 ring-brand" : ""}`}>
                  <span className="text-sm font-semibold">{Number(day.slice(8))}{day === data.today && <small className="ml-1 text-brand-ink">今</small>}</span>
                  {row && row.net !== 0 && <span className={`text-xs font-medium tabular-nums ${row.net > 0 ? "text-green" : "text-red"}`}>
                    {row.net > 0 ? "+" : "−"}{money(Math.abs(row.net))}
                  </span>}
                  {row && row.net === 0 && (row.scheduledOut > 0 || row.releasedAmount > 0 || row.incomeTotal > 0) &&
                    <span className="text-xs font-medium tabular-nums text-ink-2">±{money(0)}</span>}
                  {row && row.net === 0 && !row.scheduledOut && !row.releasedAmount && !row.incomeTotal && !row.savingsToday &&
                    <span aria-hidden="true" className="text-xs text-ink-3">—</span>}
                  {/* 自动存钱不进净额（不是花掉）：当天新存一期标出金额，仍在占用期只挂一个小点 */}
                  {row && row.savingsToday > 0 &&
                    <span className="rounded-chip bg-brand-soft px-1.5 text-[10.5px] font-medium text-brand-ink">
                      存 {money(row.savingsToday)}
                    </span>}
                  {row && row.savingsToday === 0 && row.savingsHeld > 0 &&
                    <span className="rounded-chip bg-brand-soft/60 px-1.5 text-[10.5px] font-medium text-brand-ink/80"
                      title={`自动存钱占用中：${money(row.savingsHeld)}`}>存</span>}
                </button>;
              })}
            </div>
            <p className="mt-3 text-xs text-ink-3">预测截至 {dayLabel(lastDay)}：格子里是当天净额（预计入账为正、预计支出为负，预留到期释放为正），红格为净流出、绿格为净流入，详情见右侧。预计入账只是当天的变动，不进右侧"可支配"与未来 7 天预算。</p>
            {hasUnmappedBills && <p className="mt-1 text-xs text-ink-3">扣款账户未知的账单列在首个账户下供查看，不计入该账户的余额预测。</p>}
            {hasUnmappedIncomes && <p className="mt-1 text-xs text-ink-3">入账账户未知的固定收入列在首个账户下供查看，不计入该账户的预测。</p>}
          </section>

          {current && <section className={panel + " p-4"} aria-label="资金去留">
            <h2 className="text-lg font-semibold">{dayLabel(current.date)} · 资金去留</h2>
            <dl className="mt-3 grid grid-cols-2 gap-2 text-sm">
              <dt className="text-ink-2">预计日初银行余额</dt><dd className="text-right tabular-nums">{money(current.beforeBills)}</dd>
              <dt className="text-ink-2">当天待付（本账户）</dt><dd className="text-right tabular-nums">{money(current.outgoing)}</dd>
              {current.incomeTotal > 0 && <>
                <dt className="text-ink-2">当天预计入账</dt>
                <dd className="text-right font-medium tabular-nums text-green">+{money(current.incomeTotal)}</dd>
              </>}
              <dt className="text-ink-2">预计日末银行余额</dt><dd className="text-right tabular-nums">{money(current.balance)}</dd>
              <dt className="text-ink-2">仍有本地预留</dt><dd className="text-right tabular-nums">{money(current.reserved)}</dd>
              {current.savingsHeld > 0 && <>
                <dt className="text-ink-2">自动存钱占用（不是预留）</dt>
                <dd className="text-right tabular-nums text-ink-2">{money(current.savingsHeld)}</dd>
              </>}
              {current.pending > 0 && <>
                <dt className="text-ink-2">未确认扣款占用</dt>
                <dd className="text-right tabular-nums text-ink-2">{money(current.pending)}</dd>
              </>}
              <dt className="border-t border-line pt-2 font-medium">预计日末可支配</dt>
              <dd className={`border-t border-line pt-2 text-right font-semibold tabular-nums ${current.spendable < 0 ? "text-red" : ""}`}>{money(current.spendable)}</dd>
              {current.incomeTotal > 0 && <>
                <dt className="text-ink-2">含预计收入（未到账）</dt>
                <dd className="text-right tabular-nums text-ink-2">{money(current.spendableWithIncome)}</dd>
              </>}
            </dl>

            {current.incomes.length > 0 && <>
              <h3 className="mt-5 border-t border-line pt-3 text-sm font-semibold">预计入账</h3>
              {current.incomes.map((income) => <div key={income.id} className="mt-3 text-sm">
                <div className="flex justify-between gap-2 font-medium"><span>{income.name}</span>
                  <span className="font-medium tabular-nums text-green">+{money(cents(income.amount))}</span></div>
                <p className="mt-1 text-xs text-ink-3">
                  {income.source} · 预计入账、未到账{income.projected && " · 按月推算"}
                  {income.account !== account.id && " · 入账账户未知，未计入本账户预算"}
                </p>
              </div>)}
            </>}

            {accountSavingsPlans.filter((plan) => plan.deadline > current.date).length > 0 && <>
              <h3 className="mt-5 border-t border-line pt-3 text-sm font-semibold">自动存钱</h3>
              {accountSavingsPlans.filter((plan) => plan.deadline > current.date).map((plan) => {
                const todayAmount = current.savingToday
                  .filter((item) => item.planId === plan.id)
                  .reduce((total, item) => total + cents(item.amount), 0);
                const ratio = Math.max(0, Math.min(1, Number.isFinite(plan.progress) ? plan.progress : 0));
                return <div key={plan.id} className="mt-3 text-sm">
                  <div className="flex justify-between gap-2 font-medium"><span>{plan.purpose}</span>
                    <span className="tabular-nums text-ink-2">{plan.saved} / {plan.target} 元</span></div>
                  <div className="mt-1.5 flex items-center gap-2">
                    <span className="h-1.5 min-w-0 flex-1 rounded-full bg-sunken" aria-hidden="true">
                      <span className="block h-1.5 rounded-full bg-brand" style={{ width: `${Math.round(ratio * 100)}%` }} />
                    </span>
                    <span className="shrink-0 text-[11.5px] tabular-nums text-ink-3">{Math.round(ratio * 100)}%</span>
                  </div>
                  <p className="mt-1 text-xs text-ink-3">
                    {plan.cadenceDays === 1 ? "每天" : `每 ${plan.cadenceDays} 天`} {plan.perAmount} 元
                    {todayAmount > 0
                      ? ` · 当天这一期 ${money(todayAmount)}（占用，不是花掉）`
                      : current.savingsPlansActive.includes(plan.purpose)
                        ? " · 占用中（当天不再新存）"
                        : ` · 下一期 ${plan.nextDate ? dayLabel(plan.nextDate) : "已存满"}`}
                    {` · ${dayLabel(plan.deadline)} 截止释放`}
                  </p>
                </div>;
              })}
            </>}

            <h3 className="mt-5 border-t border-line pt-3 text-sm font-semibold">账单与本地预留</h3>
            {current.bills.length === 0 && current.reservations.length === 0 && current.released.length === 0 &&
              <p className="mt-2 text-sm text-ink-3">当天暂无待付账单或预留事项。</p>}
            {/* 金额按方向着色：支出红、释放（收入）绿；本地预留只是占用、钱没出去，用中性色不加符号 */}
            {current.bills.map((bill) => <div key={bill.id} className="mt-3 text-sm">
              <div className="flex justify-between gap-2 font-medium"><span>{bill.name}</span>
                <span className="font-medium tabular-nums text-red">−{money(cents(bill.amount))}</span></div>
              <div className="mt-1 flex flex-wrap items-center justify-between gap-2 text-xs text-ink-3">
                <span>{bill.source}{bill.projected && " · 按月推算"}{bill.remindOnly && " · 到点只提醒，确认后才转出"}{bill.account !== account.id && " · 扣款账户未知"}</span>
                {!isDemo && bill.date > data.today && bill.reminderKey &&
                  <button className={action + " bg-brand-soft text-brand-ink disabled:opacity-40"}
                    disabled={chatBusy || bill.reminderSet} onClick={() => requestReminder(bill)}>
                    {bill.reminderSet ? "已设置提醒" : "设置提醒"}
                  </button>}
              </div>
            </div>)}
            {current.reservations.map((entry) => <div key={entry.id} className="mt-3 text-sm">
              <div className="flex justify-between gap-2 font-medium"><span>{entry.name}</span>
                <span className="tabular-nums text-ink-2">{money(cents(entry.amount))}</span></div>
              <p className="mt-1 text-xs text-ink-3">Aurix 本地预留 · {entry.until ? `${dayLabel(entry.until)} 到期释放` : "持续预留"}</p>
            </div>)}
            {current.released.map((entry) => <div key={entry.id} className="mt-3 text-sm">
              <div className="flex justify-between gap-2 font-medium"><span>{entry.name}</span>
                <span className="font-medium tabular-nums text-green">+{money(cents(entry.amount))}</span></div>
              <p className="mt-1 text-xs text-ink-3">Aurix 本地预留 · 已到期释放</p>
            </div>)}
          </section>}
        </div>
      </div>
    </main>
  );
}
