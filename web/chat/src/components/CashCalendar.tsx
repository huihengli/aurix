import { useEffect, useState } from "react";
import { addDays, cents, demoCalendar, forecast, type Bill, type CashCalendarData } from "../cashCalendar";
import { useChat } from "../store";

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
  const heading = (
    <header className="mb-5 flex flex-wrap items-center justify-between gap-3">
      <div className="flex items-center gap-3">
        <h1 className="text-2xl font-semibold tracking-tight">资金日历</h1>
        {isDemo && <span className="rounded-full bg-brand-soft px-2.5 py-1 text-xs text-brand-ink">示例数据</span>}
      </div>
      <button type="button" className={action} onClick={onBack}>返回对话</button>
    </header>
  );

  if (!data || !account) return (
    <main className="min-h-0 flex-1 overflow-auto px-6 py-5">
      {heading}
      <section className={panel + " p-6"} aria-label="资金日历数据">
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

  const mandates = data.bills.filter((bill) => bill.source === "澜台代扣")
    .sort((left, right) => left.date.localeCompare(right.date));
  const mandateSummary = data.mandateSummary;
  const mandateCount = mandateSummary?.received;
  const unpaidMandateMessage = mandateCount === null ? "澜台代扣返回格式无法识别。"
    : mandateCount === 0 ? "澜台没有返回有效代扣协议。"
      : mandateCount !== undefined && !mandates.length ? "未来 30 天内没有可排期的银行代扣。" : "";

  function selectDay(day: string) {
    setMonthChoice(day.slice(0, 7));
    setSelected(day);
  }

  function requestReminder(bill: Bill) {
    if (!bill.reminderKey || bill.reminderSet || useChat.getState().pending) return;
    void send(`请在 ${bill.date} 提醒我核对「${bill.name}」账单（仅提醒，日历编号 ${bill.reminderKey}）`);
    onBack();
  }

  return (
    <main className="min-h-0 flex-1 overflow-auto bg-sunken/40 px-6 py-5">
      <div className="mx-auto max-w-[1340px]">
        {heading}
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
          <section className={panel + " p-4"} aria-label="30 天资金日历">
            <header className="mb-4 flex flex-wrap items-center justify-between gap-3">
              <div className="flex items-center gap-2">
                <button className={action + " disabled:opacity-30"} aria-label="上个月" disabled={monthIndex <= 0}
                  onClick={() => setMonthChoice(months[monthIndex - 1])}>‹</button>
                <h2 className="text-lg font-semibold">{month.slice(0, 4)} 年 {Number(month.slice(5))} 月</h2>
                <button className={action + " disabled:opacity-30"} aria-label="下个月" disabled={monthIndex >= months.length - 1}
                  onClick={() => setMonthChoice(months[monthIndex + 1])}>›</button>
              </div>
              <div className="flex items-center gap-3 text-xs text-ink-2">
                {data.accounts.length > 1 && <label className="flex items-center gap-1">扣款账户
                  <select className="rounded-lg border border-line bg-surface p-1" value={account.id}
                    onChange={(event) => { setAccountId(event.target.value); setSelected(undefined); setMonthChoice(undefined); }}>
                    {data.accounts.map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}
                  </select>
                </label>}
                {!isDemo && <button className="font-medium text-brand-ink" onClick={refresh}>刷新</button>}
              </div>
            </header>
            <div className="grid grid-cols-7 gap-1" aria-label={`${month} 日历`}>
              {weekdays.map((day) => <div key={day} className="py-2 text-center text-xs font-medium text-ink-2">{day}</div>)}
              {monthGrid(month).map((day, index) => {
                if (!day) return <div key={`empty-${index}`} />;
                const row = byDate.get(day);
                const active = current?.date === day;
                return <button key={day} type="button" disabled={!row} aria-pressed={active}
                  aria-label={row ? `${dayLabel(day)}${row.scheduledOut ? `，预计支出 ${money(row.scheduledOut)}` : ""}${row.releasedAmount ? `，预留释放 ${money(row.releasedAmount)}` : ""}` : dayLabel(day)}
                  onClick={() => selectDay(day)}
                  className={`flex min-h-[70px] min-w-0 flex-col items-center justify-center gap-1 rounded-lg border px-1 py-2 transition-colors disabled:opacity-40 ${active
                    ? "border-brand bg-brand-soft" : "border-line/60 bg-surface enabled:hover:bg-sunken"}`}>
                  <span className="text-sm font-semibold">{Number(day.slice(8))}{day === data.today && <small className="ml-1 text-brand-ink">今</small>}</span>
                  {row && row.scheduledOut > 0 && <span className="text-xs font-medium tabular-nums text-red">
                    −{money(row.scheduledOut)}
                  </span>}
                  {row && row.releasedAmount > 0 && <span className="text-xs font-medium tabular-nums text-green">
                    +{money(row.releasedAmount)}
                  </span>}
                  {row && !row.scheduledOut && !row.releasedAmount && <span aria-hidden="true" className="text-xs text-ink-3">—</span>}
                </button>;
              })}
            </div>
            <p className="mt-3 text-xs text-ink-3">预测截至 {dayLabel(lastDay)}，红色为预计支出，绿色为本地预留到期释放。</p>
            {!isDemo && (mandates.length > 0 || unpaidMandateMessage || Boolean(mandateSummary?.unusable)) &&
              <div className="mt-3 border-t border-line pt-3 text-xs" aria-label="银行代扣索引">
                <p className="font-semibold">银行代扣{mandates.length > 0 && ` · ${mandates.length} 笔`}</p>
                {unpaidMandateMessage && <p className="mt-1 text-ink-3">{unpaidMandateMessage}</p>}
                {Boolean(mandateSummary?.unusable) && <p className="mt-1 text-ink-3">{mandateSummary?.unusable} 笔协议缺少可用编号、日期或金额。</p>}
                {mandates.map((bill) => <button key={`${bill.id}:${bill.date}`} type="button"
                  className="mt-1 mr-2 rounded-lg border border-line px-2 py-1 text-brand-ink hover:bg-brand-soft"
                  onClick={() => {
                    setAccountId(data.accounts.find((item) => item.id === bill.account)?.id ?? data.accounts[0]?.id ?? "");
                    selectDay(bill.date);
                  }}>
                  {dayLabel(bill.date)} {bill.name} {money(cents(bill.amount))}
                </button>)}
              </div>}
            {hasUnmappedBills && <p className="mt-1 text-xs text-ink-3">扣款账户未知的账单列在首个账户下供查看，不计入该账户的余额预测。</p>}
          </section>

          {current && <section className={panel + " p-4"} aria-label="资金去留">
            <h2 className="text-lg font-semibold">{dayLabel(current.date)} · 资金去留</h2>
            <dl className="mt-3 grid grid-cols-2 gap-2 text-sm">
              <dt className="text-ink-2">预计日初银行余额</dt><dd className="text-right tabular-nums">{money(current.beforeBills)}</dd>
              <dt className="text-ink-2">当天待付（本账户）</dt><dd className="text-right tabular-nums">{money(current.outgoing)}</dd>
              <dt className="text-ink-2">预计日末银行余额</dt><dd className="text-right tabular-nums">{money(current.balance)}</dd>
              <dt className="text-ink-2">仍有本地预留</dt><dd className="text-right tabular-nums">{money(current.reserved)}</dd>
              <dt className="border-t border-line pt-2 font-medium">预计日末可支配</dt>
              <dd className={`border-t border-line pt-2 text-right font-semibold tabular-nums ${current.spendable < 0 ? "text-red" : ""}`}>{money(current.spendable)}</dd>
            </dl>

            <h3 className="mt-5 border-t border-line pt-3 text-sm font-semibold">账单与本地预留</h3>
            {current.bills.length === 0 && current.reservations.length === 0 && current.released.length === 0 &&
              <p className="mt-2 text-sm text-ink-3">当天暂无待付账单或预留事项。</p>}
            {current.bills.map((bill) => <div key={bill.id} className="mt-3 text-sm">
              <div className="flex justify-between gap-2 font-medium"><span>{bill.name}</span><span className="tabular-nums">{money(cents(bill.amount))}</span></div>
              <div className="mt-1 flex flex-wrap items-center justify-between gap-2 text-xs text-ink-3">
                <span>{bill.source}{bill.projected && " · 按月推算"}{bill.account !== account.id && " · 扣款账户未知"}</span>
                {!isDemo && bill.date > data.today && bill.reminderKey &&
                  <button className={action + " bg-brand-soft text-brand-ink disabled:opacity-40"}
                    disabled={chatBusy || bill.reminderSet} onClick={() => requestReminder(bill)}>
                    {bill.reminderSet ? "已设置提醒" : "设置提醒"}
                  </button>}
              </div>
            </div>)}
            {current.reservations.map((entry) => <div key={entry.id} className="mt-3 text-sm">
              <div className="flex justify-between gap-2 font-medium"><span>{entry.name}</span><span className="tabular-nums">{money(cents(entry.amount))}</span></div>
              <p className="mt-1 text-xs text-ink-3">Aurix 本地预留 · {entry.until ? `${dayLabel(entry.until)} 到期释放` : "持续预留"}</p>
            </div>)}
            {current.released.map((entry) => <p key={entry.id} className="mt-2 text-sm text-ink-2">
              {entry.name} · 到期释放 {money(cents(entry.amount))}
            </p>)}
          </section>}
        </div>
      </div>
    </main>
  );
}
