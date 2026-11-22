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
import { AnimatePresence, motion, useMotionValue, useReducedMotion, useTransform } from "motion/react";
import { forwardRef, type KeyboardEvent, useId, useLayoutEffect, useRef, useState } from "react";
import { cents, money } from "@shared/format";
import { Icon } from "@shared/Icon";
import { ease, spring } from "@shared/motion";
import { KeyValueRow } from "@shared/KeyValueRow";
import type { ServiceCard } from "../api";

type Balance = Extract<ServiceCard, { type: "balance" }>;
type Bill = Extract<ServiceCard, { type: "bill" }>;

const FRAME = "rounded-card border border-line bg-surface p-5 shadow-card";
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

const ARROW_STEP: Record<string, number> = { ArrowRight: 1, ArrowLeft: -1 };
/**
 * 拖过 SWIPE_DISTANCE 就翻；距离不够时，快速一甩（速度超过 SWIPE_SPEED）也翻，
 * 但至少要拖出 FLICK_MIN，免得点一下手抖就翻走。其余弹回原位。
 */
const SWIPE_DISTANCE = 80;
const SWIPE_SPEED = 500;
const FLICK_MIN = 40;

/** 松手时该往哪边翻：-1 向左（看下一张）、1 向右（看上一张）、0 弹回 */
export function swipeDirection(offset: number, velocity: number): -1 | 0 | 1 {
  const flick = Math.abs(offset) >= FLICK_MIN && Math.abs(velocity) > SWIPE_SPEED;
  if (Math.abs(offset) <= SWIPE_DISTANCE && !flick) return 0;
  return offset < 0 ? -1 : 1;
}
/** 后面最多露出几层牌边、每层错开多少 px */
const PEEK_LAYERS = 2;
const PEEK_STEP = 10;

/** 顶牌飞出：方向由 AnimatePresence 的 custom 传入（-1 向左、1 向右），飞出时压在新顶牌上面 */
const FLY = {
  fly: (dir: number) => ({
    x: dir * 460,
    rotate: dir * 14,
    opacity: 0,
    zIndex: 3,
    // 透明度先淡掉，飞出途中与新顶牌重叠时不至于两层字叠在一起
    transition: { duration: 0.34, ease: ease.out, opacity: { duration: 0.2 } },
  }),
};

/** 顶上那张：可左右拖，拖动时随位移微微倾斜；松手不够远就弹回原位 */
/**
 * 盯住元素的实际高度（含内边距）。没有 ResizeObserver 的环境（jsdom）返回 null，调用方用 auto。
 */
function useMeasuredHeight<T extends HTMLElement>() {
  const ref = useRef<T>(null);
  const [height, setHeight] = useState<number | null>(null);
  useLayoutEffect(() => {
    const el = ref.current;
    if (!el || typeof ResizeObserver === "undefined") return;
    setHeight(el.offsetHeight);
    const ro = new ResizeObserver(() => setHeight(el.offsetHeight));
    ro.observe(el);
    return () => ro.disconnect();
  }, []);
  return [ref, height] as const;
}

// forwardRef：AnimatePresence 的 popLayout 要拿到 DOM 节点，才能把飞出的牌移出布局
const TopCard = forwardRef<
  HTMLElement,
  { c: Bill; dir: number; reduce: boolean; onSwipe: (dir: number) => void }
>(function TopCard({ c, dir, reduce, onSwipe }, ref) {
  const x = useMotionValue(0);
  const rotate = useTransform(x, [-240, 0, 240], reduce ? [0, 0, 0] : [-6, 0, 6]);
  return (
    <motion.section
      ref={ref}
      aria-label={billLabel(c)}
      custom={dir}
      variants={FLY}
      // 新顶牌从后一层的位置升上来
      initial={reduce ? false : { y: PEEK_STEP, scale: 0.965, opacity: 0.6 }}
      animate={{ y: 0, scale: 1, opacity: 1, transition: spring.snappy }}
      exit={reduce ? { opacity: 0, transition: { duration: 0 } } : "fly"}
      drag="x"
      dragSnapToOrigin
      dragElastic={0.7}
      onDragEnd={(_, info) => {
        const d = swipeDirection(info.offset.x, info.velocity.x);
        if (d !== 0) onSwipe(d);
      }}
      style={{ gridArea: "1 / 1", x, rotate, zIndex: 2 }}
      className={`${FRAME} cursor-grab touch-pan-y select-none active:cursor-grabbing`}
    >
      <BillBody c={c} />
    </motion.section>
  );
});

/**
 * 多张账单卡：叠成一摞，像搓牌一样左右拖动顶牌翻到下一张（向左拖看下一张，向右拖看上一张，
 * 首尾循环）；上方保留账户标签做索引：点标签直接跳，键盘左右 / Home / End（WAI-ARIA tabs）。
 * 只有顶牌有内容，后面几层只是牌边（aria-hidden）。系统开启"减少动态效果"时不飞牌、不倾斜。
 */
function BillDeck({ bills }: { bills: Bill[] }) {
  const [{ active, dir }, setView] = useState({ active: 0, dir: -1 });
  const reduce = useReducedMotion() ?? false;
  const base = useId();
  const tabs = useRef<(HTMLButtonElement | null)[]>([]);
  const labels = billTabLabels(bills);
  const n = bills.length;
  const current = bills[active] ?? bills[0]!;
  const peeks = Math.min(PEEK_LAYERS, n - 1);
  const [panelRef, panelHeight] = useMeasuredHeight<HTMLDivElement>();

  /** 翻到第 i 张；d 是顶牌飞出的方向 */
  const show = (i: number, d: number, focus = false) => {
    const next = (i + n) % n;
    if (focus) tabs.current[next]?.focus();
    if (next !== active) setView({ active: next, dir: d });
  };
  const onKey = (e: KeyboardEvent) => {
    let to: [number, number] | undefined;
    // 右键 = 下一张 = 顶牌往左飞，与向左拖一致
    if (e.key in ARROW_STEP) to = [active + ARROW_STEP[e.key]!, -ARROW_STEP[e.key]!];
    else if (e.key === "Home") to = [0, 1];
    else if (e.key === "End") to = [n - 1, -1];
    if (to === undefined) return;
    e.preventDefault();
    show(to[0], to[1], true);
  };

  return (
    <div className="mt-3">
      <div role="tablist" aria-label="切换账户" onKeyDown={onKey} className="flex gap-1 rounded-[10px] bg-sunken p-1">
        {labels.map((t, i) => (
          <button
            key={i}
            ref={(el) => {
              tabs.current[i] = el;
            }}
            type="button"
            role="tab"
            id={`${base}-t${i}`}
            aria-selected={i === active}
            aria-controls={`${base}-p`}
            tabIndex={i === active ? 0 : -1}
            onClick={() => show(i, i > active ? -1 : 1)}
            className={`h-7 min-w-0 flex-1 truncate rounded-[8px] px-2.5 text-[12.5px] ${
              i === active
                ? "bg-surface font-medium text-ink shadow-[0_1px_2px_rgb(20_24_33/0.08)]"
                : "text-ink-3 hover:text-ink-2"
            }`}
          >
            {t}
          </button>
        ))}
      </div>
      {/* 高度过渡：这一摞的实际高度一变（换了高矮不同的牌、品类展开收起），外层高度平滑跟过去，
          下面的内容跟着缓缓移动，而不是一帧里跳过去；时长与新顶牌升起一致 */}
      <motion.div
        className="mt-2.5"
        initial={false}
        animate={{ height: panelHeight ?? "auto" }}
        transition={reduce ? { duration: 0 } : { duration: 0.32, ease: ease.out }}
      >
        <div
          ref={panelRef}
          role="tabpanel"
          id={`${base}-p`}
          aria-labelledby={`${base}-t${active}`}
          className="relative grid"
          style={{ paddingBottom: peeks * PEEK_STEP }}
        >
          {/* 牌边：与顶牌同格叠放，往下错开、略缩小，露出底边 */}
          {Array.from({ length: peeks }, (_, k) => peeks - k).map((depth) => (
            <div
              key={depth}
              aria-hidden
              className={`${FRAME} pointer-events-none`}
              style={{
                gridArea: "1 / 1",
                zIndex: 0,
                transformOrigin: "bottom center",
                transform: `translateY(${depth * PEEK_STEP}px) scale(${1 - depth * 0.035})`,
                opacity: 1 - depth * 0.2,
              }}
            />
          ))}
          {/* popLayout：飞出的牌立刻脱离布局（转为绝对定位继续飞），这一摞的高度马上换成新顶牌的，
              不会等飞出动画结束才把高牌多出来的部分收掉 */}
          <AnimatePresence initial={false} custom={dir} mode="popLayout">
            <TopCard key={active} c={current} dir={dir} reduce={reduce} onSwipe={(d) => show(active - d, d)} />
          </AnimatePresence>
        </div>
      </motion.div>
      <div className="mt-2 text-[12px] text-ink-3">
        左右拖动卡片切换 · {active + 1} / {n}
      </div>
    </div>
  );
}

export function ServiceCards({ cards }: { cards: ServiceCard[] }) {
  const balances = cards.filter((c): c is Balance => c.type === "balance");
  const bills = cards.filter((c): c is Bill => c.type === "bill");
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
      {bills.length === 1 && <BillCard c={bills[0]!} />}
      {bills.length > 1 && <BillDeck bills={bills} />}
    </>
  );
}
