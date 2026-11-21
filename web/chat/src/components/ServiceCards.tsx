// 服务卡片（docs/前端UIUX优化方案v2.md §1.2 / §6 P2，参考支付宝的资产与账单卡）：余额卡、账单卡。
// 数字全部来自运行时从本轮工具结果整理的 cards（compose/cards.py），不经大模型；这里只排版和画条形。
// 图形只有单一系列（不需要图例），每根条都有可读的数值（悬停 title + 旁边的文字），颜色只用品牌色一种。
import { cents, money } from "@shared/format";
import { KeyValueRow } from "@shared/KeyValueRow";
import type { ServiceCard } from "../api";

type Balance = Extract<ServiceCard, { type: "balance" }>;
type Bill = Extract<ServiceCard, { type: "bill" }>;

const CARD = "mt-3 max-w-[520px] rounded-card border border-line bg-surface p-5 shadow-card";

/** 卡片属于哪个账户：「活期账户 · 尾号 1001」。一轮里常各账户各一张，不标就分不清 */
function accountLabel(c: { account_tail?: string; account_name?: string }): string {
  return [c.account_name, c.account_tail && `尾号 ${c.account_tail}`].filter(Boolean).join(" · ");
}

function BalanceCard({ c }: { c: Balance }) {
  const hero = c.available ?? c.balance;
  return (
    <section aria-label="余额" className={CARD}>
      <div className="text-[13px] text-ink-3">
        可用余额{accountLabel(c) && ` · ${accountLabel(c)}`}
      </div>
      {hero && (
        <div className="mt-1 text-[28px] leading-tight font-semibold tracking-[-0.02em] tabular-nums">
          ¥{money(hero)}
        </div>
      )}
      <dl className="m-0 mt-4 space-y-2 border-t border-line pt-4">
        {c.balance && c.available && c.balance !== c.available && (
          <KeyValueRow k="账户余额">{money(c.balance)} 元</KeyValueRow>
        )}
        {c.today_transferred_out && <KeyValueRow k="今日已转出">{money(c.today_transferred_out)} 元</KeyValueRow>}
        {c.daily_remaining && <KeyValueRow k="今日剩余额度（参考）">{money(c.daily_remaining)} 元</KeyValueRow>}
        {c.daily_limit && <KeyValueRow k="单日限额">{money(c.daily_limit)} 元</KeyValueRow>}
      </dl>
      <div className="mt-3 text-[12px] leading-relaxed text-ink-3">
        以银行本次查询为准；Aurix 为你预留的资金不在银行余额里单独扣出。
      </div>
    </section>
  );
}

function periodTitle(c: Bill): string {
  if (/^\d{4}-\d{2}$/.test(c.period)) return `${c.period.slice(0, 4)} 年 ${Number(c.period.slice(5))} 月账单`;
  if (/^\d{4}$/.test(c.period)) return `${c.period} 年账单`;
  return `${c.period}账单`;
}

/** 品类占比：横向条（单一色相，条长 = 金额 / 最大品类金额），数值标在右侧 */
function Categories({ items }: { items: Bill["categories"] }) {
  const max = Math.max(...items.map((i) => cents(i.total)), 1);
  return (
    <ul className="m-0 list-none space-y-2.5 p-0">
      {items.map((i) => (
        <li key={i.label} className="grid grid-cols-[72px_1fr_auto] items-center gap-3 text-[13px]">
          <span className="truncate text-ink-2">{i.label}</span>
          <span className="h-2 rounded-full bg-sunken" title={`${i.label} ${money(i.total)} 元`}>
            <span
              className="block h-2 rounded-full bg-brand"
              style={{ width: `${Math.max(2, (cents(i.total) / max) * 100)}%` }}
            />
          </span>
          <span className="text-right tabular-nums text-ink">
            {money(i.total)}
            {i.share && <span className="ml-1.5 text-[12px] text-ink-3">{i.share}</span>}
          </span>
        </li>
      ))}
    </ul>
  );
}

/** 每月支出：小柱状图（单一系列），悬停看具体金额；最高的一根标数值 */
function Months({ months }: { months: NonNullable<Bill["months"]> }) {
  const max = Math.max(...months.map((m) => cents(m.expense)), 1);
  const peak = months.reduce((a, b) => (cents(b.expense) > cents(a.expense) ? b : a), months[0]!);
  return (
    <figure className="m-0">
      <figcaption className="mb-2 text-[12px] text-ink-3">每月支出</figcaption>
      <div className="flex h-24 items-end gap-0.5" role="img" aria-label="每月支出柱状图">
        {months.map((m) => (
          <div key={m.month} className="flex h-full min-w-0 flex-1 flex-col justify-end" title={`${m.month} 支出 ${money(m.expense)} 元`}>
            {m === peak && (
              <div className="mb-1 truncate text-center text-[10.5px] tabular-nums text-ink-2">{money(m.expense)}</div>
            )}
            <div
              className="rounded-t-[4px] bg-brand"
              style={{ height: `${Math.max(2, (cents(m.expense) / max) * 72)}px` }}
            />
          </div>
        ))}
      </div>
      <div className="mt-1 flex justify-between text-[10.5px] text-ink-3">
        <span>{months[0]?.month}</span>
        <span>{months[months.length - 1]?.month}</span>
      </div>
      {/* 表格视图：读屏与需要精确数字时用 */}
      <table className="sr-only">
        <caption>每月收支</caption>
        <thead>
          <tr>
            <th>月份</th>
            <th>收入</th>
            <th>支出</th>
          </tr>
        </thead>
        <tbody>
          {months.map((m) => (
            <tr key={m.month}>
              <td>{m.month}</td>
              <td>{money(m.income)}</td>
              <td>{money(m.expense)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </figure>
  );
}

function BillCard({ c }: { c: Bill }) {
  return (
    <section aria-label={[periodTitle(c), accountLabel(c)].filter(Boolean).join(" · ")} className={CARD}>
      <div className="flex items-baseline gap-2">
        <span className="text-[14px] font-semibold text-ink">{periodTitle(c)}</span>
        {c.from && c.to && (
          <span className="text-[12px] text-ink-3">
            {c.from} ~ {c.to}
          </span>
        )}
      </div>
      {accountLabel(c) && <div className="mt-0.5 text-[12.5px] text-ink-2">{accountLabel(c)}</div>}
      <div className="mt-3 grid grid-cols-3 gap-3">
        <div>
          <div className="text-[12px] text-ink-3">支出</div>
          <div className="text-[22px] leading-tight font-semibold tracking-[-0.02em] tabular-nums">{money(c.expense)}</div>
        </div>
        <div>
          <div className="text-[12px] text-ink-3">收入</div>
          <div className="text-[22px] leading-tight font-semibold tracking-[-0.02em] tabular-nums">{money(c.income)}</div>
        </div>
        {c.net && (
          <div>
            <div className="text-[12px] text-ink-3">结余</div>
            <div className="text-[22px] leading-tight font-semibold tracking-[-0.02em] tabular-nums">{money(c.net)}</div>
          </div>
        )}
      </div>
      {c.previous && (
        <div className="mt-2 text-[12.5px] text-ink-2">
          上月（{c.previous.period}）支出 {money(c.previous.expense)} 元
          {c.previous.change_pct && <>，本期{c.previous.change_pct.startsWith("-") ? "减少" : "增加"} {c.previous.change_pct.replace("-", "")}</>}
        </div>
      )}
      {c.categories.length > 0 && (
        <div className="mt-4 border-t border-line pt-4">
          <div className="mb-2.5 text-[12px] text-ink-3">支出构成（按商户品类）</div>
          <Categories items={c.categories} />
        </div>
      )}
      {c.months && c.months.length > 1 && (
        <div className="mt-4 border-t border-line pt-4">
          <Months months={c.months} />
        </div>
      )}
      {c.partial && <div className="mt-3 text-[12px] text-ink-3">统计不完整：本期尚未结束，或流水过多只统计了一部分。</div>}
    </section>
  );
}

export function ServiceCards({ cards }: { cards: ServiceCard[] }) {
  return (
    <>
      {cards.map((c, i) =>
        c.type === "balance" ? <BalanceCard key={`b${i}`} c={c} /> : <BillCard key={`l${i}`} c={c} />,
      )}
    </>
  );
}
