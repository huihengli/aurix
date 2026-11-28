import { useEffect, useState } from "react";
import { addDays, cents, demoCalendar, forecast, purchaseAmount, type Bill, type CashCalendarData } from "../cashCalendar";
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
  const [text, setText] = useState("");
  const [date, setDate] = useState("");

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
  const upcoming = rows.slice(0, 7).flatMap((row) => row.bills);
  const gap = rows.find((row) => row.balance < 0);
  const lastDay = addDays(data.today, 29);
  const purchaseDate = date >= data.today && date <= lastDay ? date : data.today;
  const amount = purchaseAmount(text);
  const preview = amount > 0 ? forecast(data, account.id, { date: purchaseDate, amount }) : undefined;
  const previewByDate = new Map(preview?.map((row) => [row.date, row]));
  const previewGap = preview?.find((row) => row.balance < 0);
  const impacted = preview?.find((row) =>
    row.bills.length > 0 && row.balance < 0 && row.balance < (byDate.get(row.date)?.balance ?? NaN));
  const months = [...new Set(rows.map((row) => row.date.slice(0, 7)))];
  const defaultDay = gap?.date ?? upcoming[0]?.date ?? data.today;
  const month = monthChoice && months.includes(monthChoice) ? monthChoice : defaultDay.slice(0, 7);
  const monthIndex = months.indexOf(month);
  const current = rows.find((row) => row.date === selected && row.date.startsWith(month))
    ?? rows.find((row) => row.date === defaultDay && row.date.startsWith(month))
    ?? rows.find((row) => row.date.startsWith(month));
  const comparison = (current && previewByDate.get(current.date)) ?? previewGap;
  const hasUnmappedBills = data.bills.some((bill) => !data.accounts.some((item) => item.id === bill.account));

  function selectDay(day: string) {
    setMonthChoice(day.slice(0, 7));
    setSelected(day);
  }

  function requestReminder(bill: Bill) {
    onBack();
    void send(`请在 ${bill.date} 提醒我核对「${bill.name}」账单（仅提醒）`);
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
              {dayLabel(gap.date)}预计差 {money(-gap.balance)} <span aria-hidden="true">›</span>
            </button>}
          </div>
          <div className="px-5"><p className="text-xs text-ink-2">当前可用</p>
            <p className="text-2xl font-semibold tabular-nums text-brand-ink">{money(cents(account.available))}</p></div>
          <div className="px-5"><p className="text-xs text-ink-2">未来 7 天可支配预算</p>
            <p className="text-2xl font-semibold tabular-nums text-brand-ink">{money(Math.max(0, rows[6]?.balance ?? NaN))}</p></div>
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
                const firstGap = gap?.date === day;
                const trialGap = previewGap?.date === day && previewGap.date !== gap?.date;
                const total = row?.bills.reduce((sum, bill) => sum + cents(bill.amount), 0) ?? 0;
                return <button key={day} type="button" disabled={!row} aria-pressed={active}
                  aria-label={`${dayLabel(day)}${firstGap ? `，预计差 ${money(-(gap?.balance ?? 0))}` : ""}`}
                  onClick={() => selectDay(day)}
                  className={`min-h-[68px] min-w-0 rounded-lg border px-1.5 py-2 text-left align-top transition-colors disabled:opacity-40 ${active
                    ? "border-brand bg-brand-soft" : "border-line/60 bg-surface enabled:hover:bg-sunken"}`}>
                  <span className="block text-sm font-semibold">{Number(day.slice(8))}{day === data.today && <small className="ml-1 text-brand-ink">今</small>}</span>
                  {firstGap ? <span className="block text-[11px] font-semibold text-red">缺 {money(-(gap?.balance ?? 0))}</span>
                    : trialGap ? <span className="block text-[11px] font-semibold text-red">试算缺口</span>
                      : row?.bills.length ? <span className="block text-[11px] text-brand-ink">• {money(total)}</span> : null}
                </button>;
              })}
            </div>
            <p className="mt-3 text-xs text-ink-3">预测截至 {dayLabel(lastDay)}，基于当前可用余额及已知支付安排。</p>
            {hasUnmappedBills && <p className="mt-1 text-xs text-ink-3">部分支出因扣款账户未知或余额缺失，未纳入预测。</p>}
          </section>

          <div className="grid gap-4">
            {current && <section className={panel + " p-4"} aria-label="支出明细">
              <h2 className="text-lg font-semibold">{dayLabel(current.date)} · 支出明细</h2>
              {current.bills.map((bill) => <div key={bill.id} className="mt-3 border-b border-line pb-3 text-sm">
                <div className="flex items-center justify-between gap-2 font-medium"><span>{bill.name}</span><span>{money(cents(bill.amount))}</span></div>
                <div className="mt-1 flex flex-wrap items-center justify-between gap-2 text-xs text-ink-3">
                  <span>{bill.source}</span>
                  {isDemo ? <span>连接澜台后可设置提醒</span>
                    : bill.date === data.today ? <span>提醒最早可设在明天</span>
                      : <button className={action + " bg-brand-soft text-brand-ink disabled:opacity-40"} disabled={chatBusy}
                        onClick={() => requestReminder(bill)}>设置提醒</button>}
                </div>
              </div>)}
              {current.bills.length === 0 && <p className="mt-3 text-sm text-ink-3">当天暂无已知支出。</p>}
              <dl className="mt-3 grid grid-cols-2 gap-2 text-sm">
                <dt className="text-ink-2">扣款前可用</dt><dd className="text-right tabular-nums">{money(current.beforeBills)}</dd>
                <dt className="text-ink-2">预计日末余额</dt><dd className={`text-right font-semibold tabular-nums ${current.balance < 0 ? "text-red" : ""}`}>{money(current.balance)}</dd>
              </dl>
            </section>}
            <section className={panel + " p-4"} aria-label="消费试算">
              <h2 className="text-lg font-semibold">试算一笔消费</h2>
              <label className="mt-3 block">
                <span className="sr-only">试算一笔消费</span>
                <input className="w-full rounded-lg border border-line bg-surface px-3 py-2 text-sm" value={text}
                  placeholder="今天买个 800 元的耳机" onChange={(event) => setText(event.target.value)} />
              </label>
              <label className="mt-2 flex flex-wrap items-center justify-between gap-2 text-sm">购买日期
                <input type="date" className="rounded-lg border border-line bg-surface px-3 py-2" min={data.today} max={lastDay}
                  value={purchaseDate} onChange={(event) => setDate(event.target.value)} />
              </label>
              {text && !preview && <p className="mt-3 text-sm text-ink-2">请输入一笔大于 0 的金额，例如 800 元。</p>}
              {comparison && <div className="mt-4">
                <p className="mb-2 text-sm font-medium">{dayLabel(comparison.date)}预计余额</p>
                <div className="grid grid-cols-2 gap-2">
                  <div className="rounded-xl bg-sunken p-3"><p className="text-xs text-ink-2">原计划</p><p className="text-lg font-semibold tabular-nums">{money(byDate.get(comparison.date)?.balance ?? NaN)}</p></div>
                  <div className={`rounded-xl p-3 ${comparison.balance < 0 ? "bg-red/10 text-red" : "bg-brand-soft text-brand-ink"}`}>
                    <p className="text-xs">试算后</p><p className="text-lg font-semibold tabular-nums">{money(comparison.balance)}</p>
                  </div>
                </div>
              </div>}
              {preview && <div className="mt-3 text-sm text-ink-2" aria-live="polite">
                {previewGap ? <button className="text-left text-red hover:underline" onClick={() => selectDay(previewGap.date)}>
                  试算后首次缺口：{dayLabel(previewGap.date)}差 {money(-previewGap.balance)}
                </button> : <p>试算后 30 天内预计无缺口。</p>}
                {impacted && <p className="mt-1">首个受影响的账单日：{dayLabel(impacted.date)}（{impacted.bills.map((bill) => bill.name).join("、")}）</p>}
                <button className="mt-2 text-xs text-brand-ink hover:underline" onClick={() => { setText(""); setDate(""); }}>清除试算</button>
              </div>}
            </section>
          </div>
        </div>
      </div>
    </main>
  );
}
