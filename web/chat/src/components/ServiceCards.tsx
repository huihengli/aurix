// 服务卡片（docs/前端UIUX优化方案v2.md §1.2 / §6 P2，参考支付宝的资产与账单卡）：余额卡、账单卡。
// 数字全部来自运行时从本轮工具结果整理的 cards（compose/cards.py），不经大模型；这里只排版和画条形。
// 图形只有单一系列（不需要图例），每根条都有可读的数值（悬停 title + 旁边的文字），颜色只用品牌色一种。
//
// 多张卡片时省纵向空间（一轮里常对每个账户各查一次）：
// - 余额卡矮，两张并排放在正文宽度内；
// - 账单卡高，多张时叠成一摞，左右拖动顶牌像搓牌一样翻到下一张；上方账户标签做索引，
//   点标签或用键盘也能切换。一次只显示一张，默认第一张（正文通常先讲它）；
// - 账单卡的品类默认只列前 3 个，其余点开再看。
// 不做"合计"：合计是前端算出来的数，不是工具结果；正文里的合计由 calc 算出并经过校验。
import { useId, useState } from "react";
import { CardDeck, DECK_FRAME as FRAME, DeckTabs } from "@shared/CardDeck";
import { cents, money } from "@shared/format";
import { Icon } from "@shared/Icon";
import { KeyValueRow } from "@shared/KeyValueRow";
import type { ServiceCard } from "../api";

type Balance = Extract<ServiceCard, { type: "balance" }>;
type Bill = Extract<ServiceCard, { type: "bill" }>;
type Savings = Extract<ServiceCard, { type: "savings" }>;

const CARD = `mt-3 max-w-[520px] ${FRAME}`;
/** 品类默认显示几个，其余折叠 */
export const TOP_CATEGORIES = 3;
const BALANCE_NOTE = "以银行本次查询为准；Aurix 为你预留的资金不在银行余额里单独扣出。";

/** 卡片属于哪个账户：「活期账户 · 尾号 1001」。一轮里常各账户各一张，不标就分不清 */
function accountLabel(c: { account_tail?: string; account_name?: string }): string {
  return [c.account_name, c.account_tail && `尾号 ${c.account_tail}`].filter(Boolean).join(" · ");
}

/** 余额卡；compact 用于并排（字号略小，免责说明挪到整排下方只写一次） */
function BalanceCard({ c, compact = false }: { c: Balance; compact?: boolean }) {
  const hero = c.available ?? c.balance;
  const label = accountLabel(c);
  return (
    <section aria-label={label ? `余额 · ${label}` : "余额"} className={compact ? `min-w-0 ${FRAME}` : CARD}>
      <div className="truncate text-[13px] text-ink-3">
        可用余额{label && ` · ${label}`}
      </div>
      {hero && (
        <div
          className={`mt-1 leading-tight font-semibold tracking-[-0.02em] tabular-nums ${compact ? "text-[24px]" : "text-[28px]"}`}
        >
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
      {!compact && <div className="mt-3 text-[12px] leading-relaxed text-ink-3">{BALANCE_NOTE}</div>}
    </section>
  );
}

function periodTitle(c: Bill): string {
  if (/^\d{4}-\d{2}$/.test(c.period)) return `${c.period.slice(0, 4)} 年 ${Number(c.period.slice(5))} 月账单`;
  if (/^\d{4}$/.test(c.period)) return `${c.period} 年账单`;
  return `${c.period}账单`;
}

/** 品类占比：横向条（单一色相，条长 = 金额 / 最大品类金额），数值标在右侧；超过 3 个时其余折叠 */
function Categories({ items }: { items: Bill["categories"] }) {
  const [all, setAll] = useState(false);
  const listId = useId();
  const max = Math.max(...items.map((i) => cents(i.total)), 1);
  const hidden = items.length - TOP_CATEGORIES;
  const shown = all || hidden <= 0 ? items : items.slice(0, TOP_CATEGORIES);
  return (
    <>
      <ul id={listId} className="m-0 list-none space-y-2.5 p-0">
        {shown.map((i) => (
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
      {hidden > 0 && (
        <button
          type="button"
          onClick={() => setAll((v) => !v)}
          aria-expanded={all}
          aria-controls={listId}
          className="mt-2 -ml-1.5 flex h-7 items-center gap-1 rounded-lg px-1.5 text-[12.5px] text-ink-3 hover:bg-hover hover:text-ink-2"
        >
          {all ? "收起" : `其余 ${hidden} 类`}
          <Icon name="chevronDown" size={14} strokeWidth={2} className={all ? "rotate-180" : undefined} />
        </button>
      )}
    </>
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

function billLabel(c: Bill): string {
  return [periodTitle(c), accountLabel(c)].filter(Boolean).join(" · ");
}

function BillCard({ c }: { c: Bill }) {
  return (
    <section aria-label={billLabel(c)} className={CARD}>
      <BillBody c={c} />
    </section>
  );
}

/** 账单卡内容（单张时装进卡框，多张时装进切换卡的面板） */
function BillBody({ c }: { c: Bill }) {
  return (
    <>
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
    </>
  );
}

/**
 * 切换标签的文字：优先账户（「活期账户 · 1001」），没有账户信息时用期间；
 * 仍有重名（同账户不同期间）就两样都带上，保证每个标签分得清。
 */
export function billTabLabels(bills: Bill[]): string[] {
  const short = (c: Bill) =>
    c.account_name ? [c.account_name, c.account_tail].filter(Boolean).join(" · ") : c.account_tail ? `尾号 ${c.account_tail}` : "";
  const first = bills.map((c) => short(c) || periodTitle(c));
  return first.map((t, i) => {
    if (first.indexOf(t) === first.lastIndexOf(t)) return t;
    const c = bills[i]!;
    return [periodTitle(c), short(c)].filter(Boolean).join(" · ");
  });
}

/**
 * 多张账单卡：叠成一摞，像搓牌一样左右拖动顶牌翻到下一张（向左拖看下一张，向右拖看上一张，
 * 首尾循环）；上方保留账户标签做索引：点标签直接跳，键盘左右 / Home / End（WAI-ARIA tabs）。
 * 叠放与拖动的手势在 `shared/CardDeck`（结果卡共用）。
 */
function BillDeck({ bills }: { bills: Bill[] }) {
  return (
    <CardDeck
      className="mt-3"
      cardClassName={FRAME}
      items={bills.map((c, i) => ({ key: String(i), label: billLabel(c), body: <BillBody c={c} /> }))}
      header={(api) => <DeckTabs label="切换账户" tabs={billTabLabels(bills)} api={api} />}
    />
  );
}

/** 存钱计划卡：不进表格、不给动作，只把账本里的进度摆出来；钱一直在账户里（docs/自动存钱设计.md §7） */
const SAVINGS_NOTE = "存钱计划只占 Aurix 账本里的额度，钱仍在你账户里，不是银行冻结；到截止日释放。";
const SAVINGS_STATUS: Record<string, string> = {
  active: "攒钱中",
  at_risk: "已暂停，等你决定",
  completed: "已攒满，等到期释放",
};

function SavingsCard({ c }: { c: Savings }) {
  const target = cents(c.target);
  const saved = cents(c.saved);
  const ratio = target > 0 ? Math.max(0, Math.min(1, saved / target)) : 0;
  const title = c.purpose ?? "存钱计划";
  return (
    <section aria-label={`存钱计划 · ${title}`} className={CARD}>
      <div className="flex items-baseline gap-2">
        <span className="text-[14px] font-semibold text-ink">{title}</span>
        {c.status && <span className="text-[12px] text-ink-3">{SAVINGS_STATUS[c.status] ?? ""}</span>}
      </div>
      {accountLabel(c) && <div className="mt-0.5 text-[12.5px] text-ink-2">{accountLabel(c)}</div>}
      <div className="mt-3 flex items-baseline gap-1.5">
        <span className="text-[24px] leading-tight font-semibold tracking-[-0.02em] tabular-nums">
          ¥{money(c.saved)}
        </span>
        <span className="text-[13px] text-ink-3">/ {money(c.target)} 元</span>
      </div>
      <div className="mt-2 flex items-center gap-2" title={`已攒 ${money(c.saved)} 元，目标 ${money(c.target)} 元`}>
        <span className="h-2 min-w-0 flex-1 rounded-full bg-sunken" aria-hidden="true">
          <span className="block h-2 rounded-full bg-brand" style={{ width: `${Math.round(ratio * 100)}%` }} />
        </span>
        <span className="shrink-0 text-[12px] tabular-nums text-ink-3">{Math.round(ratio * 100)}%</span>
      </div>
      <dl className="m-0 mt-4 space-y-2 border-t border-line pt-4">
        {c.per_amount && (
          <KeyValueRow k="每期">{`${c.cadence_days === 1 ? "每天" : c.cadence_days ? `每 ${c.cadence_days} 天` : "每期"} ${money(c.per_amount)} 元`}</KeyValueRow>
        )}
        {c.installments && <KeyValueRow k="共几期">{`${c.installments} 期`}</KeyValueRow>}
        {c.next_date && <KeyValueRow k="下一期">{c.next_date}</KeyValueRow>}
        {c.deadline && <KeyValueRow k="截止日">{`${c.deadline} 释放`}</KeyValueRow>}
      </dl>
      <div className="mt-3 text-[12px] leading-relaxed text-ink-3">{SAVINGS_NOTE}</div>
    </section>
  );
}

export function ServiceCards({ cards }: { cards: ServiceCard[] }) {
  const balances = cards.filter((c): c is Balance => c.type === "balance");
  const bills = cards.filter((c): c is Bill => c.type === "bill");
  const savings = cards.filter((c): c is Savings => c.type === "savings");
  return (
    <>
      {balances.length === 1 && <BalanceCard c={balances[0]!} />}
      {balances.length > 1 && (
        <div className="mt-3">
          <div className="grid grid-cols-2 gap-3">
            {balances.map((c, i) => (
              <BalanceCard key={i} c={c} compact />
            ))}
          </div>
          <div className="mt-2 text-[12px] leading-relaxed text-ink-3">{BALANCE_NOTE}</div>
        </div>
      )}
      {savings.map((c, i) => <SavingsCard key={i} c={c} />)}
      {bills.length === 1 && <BillCard c={bills[0]!} />}
      {bills.length > 1 && <BillDeck bills={bills} />}
    </>
  );
}
