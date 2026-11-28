// 卡片一摞（docs/前端UIUX优化方案v2.md §1.2 账单卡、§4.5 结果卡共用）：
// 多张同类卡片占纵向空间太多，于是叠成一摞——只渲染顶牌的内容，后面露出两条牌边；
// 左右拖动顶牌像搓牌一样翻到下一张（首尾循环），松手不够远就弹回。
// 索引控件由调用方给：账单卡在上方放账户标签（同一账户不会出现两张账单，标签分得清），
// 结果卡在下方放圆点（同一笔计划里可能是同一个工具跑了好几次，标签会重名）。
// 只动 opacity / transform，牌边不含任何内容（aria-hidden），"减少动态效果"时不飞牌、不倾斜。
import { AnimatePresence, motion, useMotionValue, useReducedMotion, useTransform } from "motion/react";
import {
  forwardRef,
  type KeyboardEvent,
  type ReactNode,
  useId,
  useLayoutEffect,
  useRef,
  useState,
} from "react";
import { ease, spring } from "./motion";

/** 卡片外框（牌边也用同一个类，尺寸才与顶牌一致） */
export const DECK_FRAME = "rounded-card border border-line bg-surface p-5 shadow-card";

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

/** 一摞里的一张：key 决定翻牌时谁来演动画，label 给读屏（如「转账 · 已执行」） */
export type DeckItem = { key: string; label: string; body: ReactNode };

/** 给调用方的索引控件用：翻到第几张、飞哪个方向、tab 与面板的 id */
export type DeckApi = {
  active: number;
  total: number;
  show: (i: number, dir: number) => void;
  tabId: (i: number) => string;
  /** 面板（那一摞本身）的 id，索引控件用 aria-controls 指过去 */
  panelId: string;
};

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

// forwardRef：AnimatePresence 的 popLayout 要拿到 DOM 节点，才能把飞出的牌移出布局
const TopCard = forwardRef<
  HTMLElement,
  { item: DeckItem; dir: number; reduce: boolean; className: string; onSwipe: (dir: number) => void }
>(function TopCard({ item, dir, reduce, className, onSwipe }, ref) {
  const x = useMotionValue(0);
  const rotate = useTransform(x, [-240, 0, 240], reduce ? [0, 0, 0] : [-6, 0, 6]);
  return (
    <motion.section
      ref={ref}
      aria-label={item.label}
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
      className={`${className} cursor-grab touch-pan-y select-none active:cursor-grabbing`}
    >
      {item.body}
    </motion.section>
  );
});

/**
 * 卡片一摞。`header` / `footer` 拿到 DeckApi，用来画索引控件（拖动之外的辅助入口，
 * 键盘也能切换）：header 放上方（如账单卡的账户标签），footer 放在底部提示行的前面（如结果卡的圆点）。
 * 两处都可省——省了就只能拖动。底部提示行由这里统一写，两种卡片口径一致。
 */
export function CardDeck({
  items,
  cardClassName,
  className,
  header,
  footer,
}: {
  items: DeckItem[];
  /** 顶牌外框（含宽度上限），牌边沿用同一个类 */
  cardClassName: string;
  className?: string;
  header?: (api: DeckApi) => ReactNode;
  footer?: (api: DeckApi) => ReactNode;
}) {
  const [{ active, dir }, setView] = useState({ active: 0, dir: -1 });
  const reduce = useReducedMotion() ?? false;
  const base = useId();
  const n = items.length;
  // 计划还在跑时可能多出一张牌，先夹一下，别取到空
  const current = items[Math.min(active, n - 1)];
  const peeks = Math.min(PEEK_LAYERS, n - 1);
  const [panelRef, panelHeight] = useMeasuredHeight<HTMLDivElement>();
  if (!current) return null;

  const show = (i: number, d: number) => {
    const next = ((i % n) + n) % n;
    if (next !== active) setView({ active: next, dir: d });
  };
  const api: DeckApi = {
    active,
    total: n,
    show,
    tabId: (i) => `${base}-t${i}`,
    panelId: `${base}-p`,
  };

  return (
    <div className={className}>
      {header?.(api)}
      {/* 高度过渡：这一摞的实际高度一变（换了高矮不同的牌），外层高度平滑跟过去，
          下面的内容跟着缓缓移动，而不是一帧里跳过去；时长与新顶牌升起一致 */}
      <motion.div
        className={header ? "mt-2.5" : undefined}
        initial={false}
        animate={{ height: panelHeight ?? "auto" }}
        transition={reduce ? { duration: 0 } : { duration: 0.32, ease: ease.out }}
      >
        <div
          ref={panelRef}
          role="tabpanel"
          id={api.panelId}
          aria-labelledby={api.tabId(active)}
          className="relative grid"
          style={{ paddingBottom: peeks * PEEK_STEP }}
        >
          {/* 牌边：与顶牌同格叠放，往下错开、略缩小，露出底边 */}
          {Array.from({ length: peeks }, (_, k) => peeks - k).map((depth) => (
            <div
              key={depth}
              aria-hidden
              className={`${cardClassName} pointer-events-none`}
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
            <TopCard
              key={current.key}
              item={current}
              dir={dir}
              reduce={reduce}
              className={cardClassName}
              onSwipe={(d) => show(active - d, d)}
            />
          </AnimatePresence>
        </div>
      </motion.div>
      <div className="mt-2 flex items-center gap-2 text-[12px] text-ink-3">
        {footer?.(api)}
        <span>
          左右拖动卡片切换 · {active + 1} / {n}
        </span>
      </div>
    </div>
  );
}

/** 键盘：左右方向键翻一张（首尾循环），Home / End 到头尾；返回翻到第几张与飞牌方向 */
function stepKey(
  e: KeyboardEvent<HTMLElement>,
  active: number,
  total: number,
): [number, number] | undefined {
  // 右键 = 下一张 = 顶牌往左飞，与向左拖一致
  if (e.key in ARROW_STEP) return [active + ARROW_STEP[e.key]!, -ARROW_STEP[e.key]!];
  if (e.key === "Home") return [0, 1];
  if (e.key === "End") return [total - 1, -1];
  return undefined;
}

/**
 * 上方索引：一排文字标签（WAI-ARIA tabs）。标签重名时由调用方把它们区分开；
 * 点标签直接跳，只有当前标签在 Tab 键顺序里。
 */
export function DeckTabs({
  label,
  tabs,
  api,
}: {
  label: string;
  tabs: string[];
  api: DeckApi;
}) {
  const refs = useRef<(HTMLButtonElement | null)[]>([]);
  const { active, total, show, tabId, panelId } = api;
  const go = (i: number, dir: number, focus = false) => {
    const next = (i + total) % total;
    if (focus) refs.current[next]?.focus();
    if (next !== active) show(next, dir);
  };
  const onKey = (e: KeyboardEvent<HTMLElement>) => {
    const to = stepKey(e, active, total);
    if (!to) return;
    e.preventDefault();
    go(to[0], to[1], true);
  };
  return (
    <div role="tablist" aria-label={label} onKeyDown={onKey} className="flex gap-1 rounded-[10px] bg-sunken p-1">
      {tabs.map((t, i) => (
        <button
          key={i}
          ref={(el) => {
            refs.current[i] = el;
          }}
          type="button"
          role="tab"
          id={tabId(i)}
          aria-selected={i === active}
          aria-controls={panelId}
          tabIndex={i === active ? 0 : -1}
          onClick={() => go(i, i > active ? -1 : 1)}
          className={`h-7 min-w-0 flex-1 truncate rounded-[8px] px-2.5 text-[12.5px] ${
            i === active ? "bg-surface font-medium text-ink shadow-[0_1px_2px_rgb(20_24_33/0.08)]" : "text-ink-3 hover:text-ink-2"
          }`}
        >
          {t}
        </button>
      ))}
    </div>
  );
}

/**
 * 下方索引：圆点。同样按 tabs 语义（圆点没有可见文字，名字由 aria-label 给）。
 * 圆点比一排文字标签省地方，适合内容相近、标签会重名的一摞（如同一计划的多张结果卡）。
 * 放在 CardDeck 的 footer 里，与「第几张 / 共几张」同一行。
 */
export function DeckDots({ label, items, api }: { label: string; items: DeckItem[]; api: DeckApi }) {
  const refs = useRef<(HTMLButtonElement | null)[]>([]);
  const { active, total, show, tabId, panelId } = api;
  const go = (i: number, dir: number, focus = false) => {
    const next = (i + total) % total;
    if (focus) refs.current[next]?.focus();
    if (next !== active) show(next, dir);
  };
  const onKey = (e: KeyboardEvent<HTMLElement>) => {
    const to = stepKey(e, active, total);
    if (!to) return;
    e.preventDefault();
    go(to[0], to[1], true);
  };
  return (
    <div role="tablist" aria-label={label} onKeyDown={onKey} className="-ml-1 flex items-center">
      {items.map((it, i) => (
        <button
          key={it.key}
          ref={(el) => {
            refs.current[i] = el;
          }}
          type="button"
          role="tab"
          id={tabId(i)}
          aria-selected={i === active}
          aria-label={`第 ${i + 1} 张：${it.label}`}
          aria-controls={panelId}
          tabIndex={i === active ? 0 : -1}
          onClick={() => go(i, i > active ? -1 : 1)}
          className="grid size-5 place-items-center rounded-full"
        >
          <span
            className={`size-1.5 rounded-full transition-colors ${i === active ? "bg-brand" : "bg-line-strong"}`}
          />
        </button>
      ))}
    </div>
  );
}
