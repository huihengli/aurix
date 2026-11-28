import { useEffect, useRef, useState } from "react";
import { addDays, cents, demoCalendar, forecast, purchaseAmount, type Bill, type CashCalendarData } from "../cashCalendar";
import { useChat } from "../store";

const money = (amount: number) =>
  Number.isFinite(amount) ? new Intl.NumberFormat("zh-CN", {
    style: "currency", currency: "CNY", minimumFractionDigits: amount % 100 === 0 ? 0 : 2,
  }).format(amount / 100) : "—";
const dayLabel = (date: string) => `${Number(date.slice(5, 7))} 月 ${Number(date.slice(8))} 日`;
const action = "rounded-lg border border-line px-3 py-2 text-sm font-medium hover:bg-sunken";
const balanceColor = (balance: number) => balance < 0 ? "font-semibold text-red" : "";

export function CashCalendar() {
  const grant = useChat((s) => s.status?.authorized ? s.status.grant_id : null);
  const bankDay = useChat((s) => s.status?.bank_time.slice(0, 10));
  const send = useChat((s) => s.send);
  const chatBusy = useChat((s) => Boolean(s.pending || s.locked));
  const [snapshot, setSnapshot] = useState<{ grant: string; data: CashCalendarData | null }>();
  const [retry, setRetry] = useState(0);
  const [demo, setDemo] = useState(false);
  const [accountId, setAccountId] = useState("");
  const [selected, setSelected] = useState<string>();
  const [reminder, setReminder] = useState(false);
  const [text, setText] = useState("");
  const [date, setDate] = useState("");
  const modal = useRef<HTMLDialogElement>(null);
  const input = useRef<HTMLInputElement>(null);
  const detail = useRef<HTMLElement>(null);

  useEffect(() => {
    if (selected && modal.current?.open) detail.current?.scrollIntoView?.({ block: "nearest" });
  }, [selected]);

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
  if (!data || !account) return (
    <section className="rounded-card border border-line bg-surface p-5" aria-label="资金日历">
      <h2 className="text-lg font-semibold">资金日历</h2>
      <p className="my-2 text-sm text-ink-2">
        {!grant ? "连接澜台后查看未来支出和预计余额。" :
          live === undefined ? "正在读取资金安排…" :
          live === null ? "暂时无法读取资金安排。" : "暂无可用于预测的账户余额。"}
      </p>
      {grant && <button className={action} onClick={() => setRetry((value) => value + 1)}>刷新</button>}
      <button className={action + " ml-2"} onClick={() => setDemo(true)}>查看示例</button>
    </section>
  );

  const rows = forecast(data, account.id);
  const upcoming = rows.slice(0, 7).flatMap((row) => row.bills);
  const gap = rows.find((row) => row.balance < 0);
  const amount = purchaseAmount(text);
  const lastDay = addDays(data.today, 29);
  const purchaseDate = date >= data.today && date <= lastDay ? date : data.today;
  const preview = amount > 0 ? forecast(data, account.id, { date: purchaseDate, amount }) : undefined;
  const previewGap = preview?.find((row) => row.balance < 0);
  const impacted = preview?.find((row, index) =>
    row.bills.length > 0 && row.balance < 0 && row.balance < (rows[index]?.balance ?? NaN));
  const nextReminder = upcoming.find((bill) => bill.date > data.today);
  const current = rows.find((row) => row.date === selected);

  function open(day?: string, focusPurchase = false, focusReminder = false) {
    setSelected(day);
    setReminder(focusReminder);
    modal.current?.showModal();
    if (focusPurchase) input.current?.focus();
  }

  function requestReminder(bill: Bill) {
    modal.current?.close();
    void send(`请在 ${bill.date} 提醒我核对「${bill.name}」账单（仅提醒）`);
  }

  return (
    <section className="rounded-card border border-line bg-surface p-5" aria-label="资金日历">
      <header className="flex flex-wrap items-center justify-between gap-2">
        <h2 className="text-lg font-semibold">资金日历 {isDemo && <small className="text-ink-3">示例数据</small>}</h2>
        <div className="flex gap-2">
          {!isDemo && <button className={action} onClick={() => setRetry((value) => value + 1)}>刷新</button>}
          <button className={action} onClick={() => open()}>查看 30 天日历</button>
        </div>
      </header>
      <div className="my-2 flex flex-wrap items-center gap-x-4 gap-y-1 text-sm text-ink-2">
        {data.accounts.length > 1 && <label>扣款账户 <select value={account.id} onChange={(event) => {
          setAccountId(event.target.value);
          setSelected(undefined);
        }}>
          {data.accounts.map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}
        </select></label>}
        <span>当前可用 {money(cents(account.available))}</span>
        <span>未来 7 天可支配预算 {money(Math.max(0, rows[6]?.balance ?? NaN))}</span>
      </div>
      <p className="my-2 font-medium">未来 7 天 · {upcoming.length} 笔待支付</p>
      <ul>
        {upcoming.slice(0, 3).map((bill) => <li key={bill.id}>
          <button className="flex w-full items-center gap-3 rounded-lg px-2 py-1.5 text-left hover:bg-sunken"
            onClick={() => open(bill.date)}>
            <span className="text-sm text-ink-3">{dayLabel(bill.date)}</span>
            <span className="flex-1">{bill.name}</span><span>{money(cents(bill.amount))}</span>
          </button>
        </li>)}
      </ul>
      {gap && <p className="my-3 font-semibold text-red">按当前安排，{dayLabel(gap.date)}预计差 {money(-gap.balance)}</p>}
      <div className="mt-3 flex flex-wrap gap-2">
        {gap && <button className={action} onClick={() => open(gap.date)}>查看缺口原因</button>}
        <button className={action + " bg-brand-soft text-brand-ink"} onClick={() => open(undefined, true)}>试算一笔消费</button>
        {nextReminder && <button className={action} onClick={() => open(nextReminder.date, false, true)}>设置提醒</button>}
      </div>

      <dialog ref={modal} className="m-auto max-h-[90vh] w-[min(860px,94vw)] overflow-auto rounded-card border border-line bg-surface p-6 text-ink backdrop:bg-black/40" aria-label="30 天资金日历">
        <header className="flex items-center justify-between gap-3">
          <h2 className="text-xl font-semibold">30 天资金日历 {isDemo && <small className="text-ink-3">示例数据</small>}</h2>
          <button className={action} onClick={() => modal.current?.close()}>关闭</button>
        </header>
        <p className="my-2 text-sm text-ink-3">按当前可用余额、已知代扣及定时转账计划估算，未计未来收入和其他支出。</p>
        {data.bills.some((bill) => !data.accounts.some((item) => item.id === bill.account)) &&
          <p className="text-sm text-ink-3">部分支出因扣款账户未知或余额缺失，未纳入预测。</p>}

        <div className="my-4 flex flex-wrap items-end gap-3 rounded-card bg-sunken p-4">
          <label className="flex flex-1 flex-col gap-1 text-sm">试算一笔消费
            <input ref={input} className="rounded-lg border border-line bg-surface px-3 py-2" value={text}
              placeholder="今天买个 800 元的耳机" onChange={(event) => setText(event.target.value)} />
          </label>
          <label className="flex flex-col gap-1 text-sm">购买日期
            <input type="date" className="rounded-lg border border-line bg-surface px-3 py-2" min={data.today} max={lastDay}
              value={purchaseDate} onChange={(event) => setDate(event.target.value)} />
          </label>
          {text && <button className={action} onClick={() => { setText(""); setDate(""); }}>清除试算</button>}
          {text && !preview && <p className="basis-full text-sm">请输入一笔大于 0 的金额，例如 800 元。</p>}
          {preview && <p className="basis-full text-sm" aria-live="polite">
            {previewGap ? `试算后首次缺口：${dayLabel(previewGap.date)}差 ${money(-previewGap.balance)}。` : "试算后 30 天内预计无缺口。"}
            {impacted && ` 首个受影响的账单日：${dayLabel(impacted.date)}（${impacted.bills.map((bill) => bill.name).join("、")}）。`}
          </p>}
        </div>

        {current && <section ref={detail} className="mb-4 rounded-card border border-line p-4" aria-label="支出明细">
          <h3 className="font-semibold">{dayLabel(current.date)} · {reminder ? "选择要提醒的账单" : "余额与支出明细"}</h3>
          <p className="my-1 text-sm">日初可用 {money(current.beforeBills)} · 支出后 {money(current.balance)}
            {current.balance < 0 && ` · 预计缺口 ${money(-current.balance)}`}
          </p>
          {current.bills.map((bill) => <div key={bill.id} className="flex flex-wrap items-center justify-between gap-2 border-t border-line py-2 text-sm">
            <span>{bill.name} · {money(cents(bill.amount))} · {bill.source}</span>
            {isDemo ? <span className="text-ink-3">连接澜台后可设置提醒</span> :
              bill.date === data.today ? <span className="text-ink-3">提醒最早可设在明天</span> :
              <button className={action} disabled={chatBusy} onClick={() => requestReminder(bill)}>设置到期提醒</button>}
          </div>)}
          {current.bills.length === 0 && <p className="text-sm text-ink-3">当天暂无已知支出。</p>}
        </section>}

        <table className="w-full text-left text-sm">
          <thead><tr className="border-b border-line">
            <th scope="col" className="py-2">日期</th><th scope="col">支付安排</th>
            <th scope="col">原计划余额</th>{preview && <th scope="col">试算后余额</th>}
          </tr></thead>
          <tbody>{rows.map((row, index) => (
            <tr key={row.date} className="border-b border-line">
              <th scope="row" className="py-2 font-normal">{dayLabel(row.date)}</th>
              <td>{row.bills.length ? <button className="text-brand-ink underline" onClick={() => {
                setSelected(row.date); setReminder(false);
              }}>{row.bills.map((bill) => bill.name).join("、")}</button> : "—"}</td>
              <td className={balanceColor(row.balance)}>{money(row.balance)}</td>
              {preview && <td className={balanceColor(preview[index]?.balance ?? NaN)}>{money(preview[index]?.balance ?? NaN)}</td>}
            </tr>
          ))}</tbody>
        </table>
      </dialog>
    </section>
  );
}
