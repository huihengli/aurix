// 计划预览卡片（docs/前端设计.md §5.2、docs/前端UIUX优化方案v2.md §4.4）：
// 一行摘要 + 最高风险色条；有要素时下面是支付宝式的金额 hero + 要素行（只取 plan_view 的 display）。
// 展开后是步骤链缩略与日累计，完整 DAG 在右侧详情面板里看。
// 只读：计划批准是确认窗口里的 plan_approval，这里没有"批准"按钮。
import { AnimatePresence, motion } from "motion/react";
import { useState } from "react";
import { KeyValueRow } from "@shared/KeyValueRow";
import { isTier, TIER_LABEL, TierChip } from "@shared/Tier";
import type { PlanView } from "../api";
import { useChat } from "../store";
import { planFacts } from "../planFacts";
import { PLAN_STATUS, toolLabel } from "../tools";
import { CumulativeBar } from "./CumulativeBar";

const CHAIN: Record<string, string> = {
  green: "bg-green-soft text-green",
  yellow: "bg-yellow-soft text-yellow",
  red: "bg-red-soft text-red",
};

const EDGE: Record<string, string> = {
  green: "before:bg-green",
  yellow: "before:bg-yellow",
  red: "before:bg-red",
};

/** 高度用阻尼更大的弹簧，收放一体、不来回晃；透明度稍快，避免内容长时间发灰 */
const BODY_TRANSITION = {
  height: { type: "spring" as const, stiffness: 340, damping: 38, mass: 0.7 },
  opacity: { duration: 0.18, ease: "easeOut" as const },
};

export function PlanCard({ plan, traceId }: { plan: PlanView; traceId: string }) {
  const [open, setOpen] = useState(false);
  const openReplay = useChat((s) => s.openReplay);
  const openPanel = useChat((s) => s.openPanel);
  const facts = planFacts(plan);
  const chain = plan.order
    .map((id) => plan.nodes.find((n) => n.id === id))
    .filter((n): n is NonNullable<typeof n> => !!n);
  const steps = plan.order.length || plan.nodes.length;
  const tools = plan.order
    .map((id) => plan.nodes.find((n) => n.id === id)?.tool)
    .filter((t): t is string => !!t)
    .map(toolLabel);

  return (
    <div
      className={`relative mt-3 overflow-hidden rounded-card border border-line bg-surface shadow-card before:absolute before:inset-y-0 before:left-0 before:w-1 before:transition-colors before:duration-500 ${EDGE[plan.max_tier]}`}
    >
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        className="flex w-full items-center gap-3 py-3 pr-4 pl-5 text-left"
        aria-expanded={open}
      >
        <div className="min-w-0 flex-1">
          <div className="flex items-center gap-2 text-[13px] font-semibold">
            计划 · {steps} 步
            <span className="font-normal text-ink-3">{PLAN_STATUS[plan.status] ?? plan.status}</span>
          </div>
          <div className="mt-0.5 truncate text-[12px] text-ink-2">{tools.join(" → ")}</div>
        </div>
        <TierChip tier={plan.max_tier} />
        <motion.span
          animate={{ rotate: open ? 180 : 0 }}
          transition={{ duration: 0.22, ease: [0.22, 1, 0.36, 1] }}
          className="grid size-5 shrink-0 place-items-center text-ink-3"
          aria-hidden
        >
          <svg width="16" height="16" viewBox="0 0 16 16" fill="none">
            <path
              d="M4 6.5L8 10.5L12 6.5"
              stroke="currentColor"
              strokeWidth="1.5"
              strokeLinecap="round"
              strokeLinejoin="round"
            />
          </svg>
        </motion.span>
      </button>

      {facts && (
        <div className="border-t border-line px-5 pt-3.5 pb-4">
          {facts.amount && (
            <div className="mb-3">
              <div className="text-[13px] text-ink-3">{facts.action}</div>
              <div className="mt-0.5 text-[26px] leading-tight font-semibold tracking-[-0.02em] tabular-nums">
                ¥{facts.amount}
              </div>
            </div>
          )}
          {facts.rows.length > 0 && (
            <dl className="m-0 space-y-2">
              {!facts.amount && <KeyValueRow k="步骤">{facts.action}</KeyValueRow>}
              {facts.rows.map((r) => (
                <KeyValueRow key={r.k} k={r.k}>
                  {r.v}
                </KeyValueRow>
              ))}
            </dl>
          )}
          {facts.more > 0 && (
            <div className="mt-2.5 text-[12px] text-ink-3">另有 {facts.more} 步的要素，展开或在面板中查看</div>
          )}
        </div>
      )}

      <AnimatePresence initial={false}>
        {open && (
          <motion.div
            key="body"
            initial={{ height: 0, opacity: 0 }}
            animate={{ height: "auto", opacity: 1 }}
            exit={{ height: 0, opacity: 0 }}
            transition={BODY_TRANSITION}
            style={{ overflow: "hidden" }}
          >
            <div className="space-y-4 border-t border-line px-5 pt-4 pb-4">
              <ol className="m-0 flex list-none flex-wrap items-center gap-1.5 p-0 text-[12px]">
                {chain.map((n, i) => (
                  <li key={n.id} className="flex items-center gap-1.5">
                    {i > 0 && <span className="text-ink-3" aria-hidden>→</span>}
                    <span className={`rounded-md px-2 py-0.5 ${isTier(n.tier) ? CHAIN[n.tier] : "bg-sunken text-ink-2"}`}>
                      {toolLabel(n.tool)}
                    </span>
                  </li>
                ))}
              </ol>
              {plan.cumulative && <CumulativeBar c={plan.cumulative} />}
              <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-[11px] text-ink-3">
                <span>最高分级：{TIER_LABEL[plan.max_tier]}</span>
                {plan.needs_plan_approval && <span>多步计划：需在确认窗口里整体批准</span>}
                <button
                  type="button"
                  onClick={() => openPanel("plan")}
                  className="ml-auto text-brand-ink hover:underline"
                >
                  在面板中查看 ›
                </button>
                <button
                  type="button"
                  onClick={() => openReplay(traceId)}
                  className="text-brand-ink hover:underline"
                >
                  查看本轮审计 →
                </button>
              </div>
            </div>
          </motion.div>
        )}
      </AnimatePresence>
    </div>
  );
}
