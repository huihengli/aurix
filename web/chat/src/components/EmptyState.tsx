// 首屏（docs/前端UIUX优化方案v2.md §4.1）：问候 + 输入框 + 一排场景快捷词（其余在「更多」弹框）+ 一行安全说明。
// 问候按银行时钟（演示里把银行时钟拨到夜间，首屏也跟着变）。预设只填输入框，不发送。
// 上边距固定、不做垂直居中：下方展开示例或分级说明时只往下长，问候和输入框不动。
import { AnimatePresence, motion, useReducedMotion } from "motion/react";
import { useId, useRef, useState } from "react";
import { Icon } from "@shared/Icon";
import { AURIX_LOGO_URL } from "@shared/logo";
import { ease, spring } from "@shared/motion";
import { HOME_SCENARIOS, SCENARIOS } from "../scenarios";
import { useChat } from "../store";
import { useNow } from "../useNow";
import { CashCalendar } from "./CashCalendar";
import { Composer } from "./Composer";
import { PromptLibrary } from "./PromptLibrary";
import { shiftIso } from "./TopBar";

const LEGEND = [
  { tier: "绿", title: "自动执行", desc: "只读查询与低风险操作，无需你额外点击", dot: "bg-green" },
  { tier: "黄", title: "需你确认", desc: "在独立确认窗口核对后由你本人点确认", dot: "bg-yellow" },
  { tier: "红", title: "强验证", desc: "日累计超 1000 元等场景，需验证码", dot: "bg-red" },
] as const;

const CHIP =
  "aurix-glow-host flex h-9 items-center gap-1.5 rounded-chip border px-3.5 text-[13.5px] whitespace-nowrap transition-colors";

const DOT: Record<string, string> = { green: "bg-green", yellow: "bg-yellow", red: "bg-red" };

/** 银行墙上时间的小时 → 问候语。没有银行时间时不猜时段。 */
export function greeting(hour: number | null): string {
  if (hour == null) return "你好，今天想办点什么？";
  if (hour >= 22 || hour < 5) return "夜深了，今天想办点什么？";
  if (hour < 11) return "上午好，今天想办点什么？";
  if (hour < 13) return "中午好，今天想办点什么？";
  if (hour < 18) return "下午好，今天想办点什么？";
  return "晚上好，今天想办点什么？";
}

export function EmptyState() {
  const setDraft = useChat((s) => s.setDraft);
  const status = useChat((s) => s.status);
  const statusAt = useChat((s) => s.statusAt);
  const now = useNow(30_000);
  const [picked, setPicked] = useState<string | null>(null);
  const [library, setLibrary] = useState(false);
  const [legend, setLegend] = useState(false);
  const moreRef = useRef<HTMLButtonElement>(null);
  const panelId = useId();
  const reduce = useReducedMotion() ?? false;

  const bankIso = status ? shiftIso(status.bank_time, now - statusAt) : null;
  const hour = bankIso ? Number(bankIso.slice(11, 13)) : null;
  const scene = SCENARIOS.find((s) => s.id === picked) ?? null;

  return (
    <div className="mx-auto flex max-w-[720px] flex-col gap-7 pt-[clamp(24px,6vh,72px)] pb-10">
      <div className="flex items-center justify-center gap-3.5">
        <img src={AURIX_LOGO_URL} alt="" width={40} height={40} className="size-10 rounded-xl" />
        <h1 className="m-0 text-[28px] font-semibold tracking-[-0.02em] text-ink">
          {greeting(Number.isNaN(hour) ? null : hour)}
        </h1>
      </div>

      <CashCalendar />

      <Composer variant="hero" />

      <div>
        <div className="flex flex-wrap justify-center gap-2">
          {SCENARIOS.slice(0, HOME_SCENARIOS).map((sc, i) => (
            <motion.button
              key={sc.id}
              type="button"
              initial={{ opacity: 0, y: 12 }}
              animate={{ opacity: 1, y: 0 }}
              transition={{ ...spring.soft, delay: i * 0.04 }}
              whileTap={{ scale: 0.97 }}
              aria-expanded={picked === sc.id}
              aria-controls={panelId}
              onClick={() => setPicked((v) => (v === sc.id ? null : sc.id))}
              className={`${CHIP} ${
                picked === sc.id
                  ? "border-brand/30 bg-brand-soft text-brand-ink"
                  : "border-line bg-surface text-ink-2 hover:border-line-strong hover:text-ink"
              }`}
            >
              <Icon name={sc.icon} size={16} />
              {sc.title}
              <span className={`size-1.5 rounded-full ${DOT[sc.maxTier] ?? "bg-ink-3"}`} title="该场景最高风险级别" />
            </motion.button>
          ))}
          <motion.button
            ref={moreRef}
            type="button"
            initial={{ opacity: 0, y: 12 }}
            animate={{ opacity: 1, y: 0 }}
            transition={{ ...spring.soft, delay: HOME_SCENARIOS * 0.04 }}
            whileTap={{ scale: 0.97 }}
            aria-haspopup="dialog"
            aria-expanded={library}
            onClick={() => setLibrary(true)}
            className={`${CHIP} border-line bg-surface text-ink-2 hover:border-line-strong hover:text-ink`}
          >
            <Icon name="grid" size={16} />
            更多
          </motion.button>
        </div>

        <div id={panelId}>
          <AnimatePresence initial={false}>
            {scene && (
              <motion.div
                // 换场景时不重新收展，只换内容
                key="examples"
                initial={{ height: 0, opacity: 0 }}
                animate={{ height: "auto", opacity: 1 }}
                exit={{ height: 0, opacity: 0 }}
                transition={reduce ? { duration: 0 } : { duration: 0.24, ease: ease.out }}
                className="overflow-hidden"
              >
                <div className="mt-3 flex flex-col gap-1 rounded-card bg-sunken/60 p-2">
                  <div className="px-2 pt-1 text-[12px] text-ink-3">{scene.hint}</div>
                  {scene.examples.map((ex) => (
                    <button
                      key={ex}
                      type="button"
                      onClick={() => setDraft(ex)}
                      className="rounded-lg px-2 py-1.5 text-left text-[13.5px] text-ink-2 hover:bg-surface hover:text-ink"
                    >
                      {ex}
                    </button>
                  ))}
                </div>
              </motion.div>
            )}
          </AnimatePresence>
        </div>
      </div>

      <AnimatePresence>
        {library && (
          <PromptLibrary
            key="library"
            initial={picked ?? undefined}
            onClose={() => {
              setLibrary(false);
              moreRef.current?.focus();
            }}
            onPick={(t) => {
              setLibrary(false);
              setDraft(t);
            }}
          />
        )}
      </AnimatePresence>

      <div className="relative flex flex-wrap items-center justify-center gap-2 text-[13px] text-ink-3">
        <Icon name="shieldCheck" size={16} strokeWidth={1.75} className="text-green" />
        <span>查询自动办理 · 动钱的操作只给方案，由你在独立确认窗口本人确认</span>
        <button
          type="button"
          onClick={() => setLegend((v) => !v)}
          aria-expanded={legend}
          className="font-medium text-brand-ink hover:underline"
        >
          了解分级 ›
        </button>
        {legend && (
          <div className="mt-2 grid w-full grid-cols-3 gap-2 text-left">
            {LEGEND.map((l) => (
              <div key={l.tier} className="rounded-xl border border-line bg-surface px-3 py-2">
                <div className="flex items-center gap-1.5 text-[12.5px] font-semibold text-ink">
                  <span className={`size-1.5 rounded-full ${l.dot}`} />
                  {l.tier} · {l.title}
                </div>
                <div className="mt-0.5 text-[12px] leading-snug text-ink-3">{l.desc}</div>
              </div>
            ))}
          </div>
        )}
      </div>
    </div>
  );
}
