// 日累计进度条（docs/前端设计.md §5.2）：本笔之前 / 本计划 / 之后 与 1000 元阈值。
import { motion } from "motion/react";
import { cents, money } from "@shared/format";
import { spring } from "@shared/motion";
import type { PlanView } from "../api";

export function CumulativeBar({ c }: { c: NonNullable<PlanView["cumulative"]> }) {
  const before = cents(c.before);
  const plan = cents(c.plan);
  const after = cents(c.after);
  const threshold = cents(c.threshold);
  const scale = Math.max(after, threshold) * 1.15 || 1;
  const pct = (n: number) => `${Math.min(100, (n / scale) * 100)}%`;

  return (
    <div className="space-y-2">
      <div className="flex items-baseline justify-between text-[12px]">
        <span className="text-ink-2">今日累计（转出 + 商户支付 + 在途）</span>
        <span className={`font-mono tabular-nums ${c.red ? "text-red" : "text-ink"}`}>
          {money(c.after)} / {money(c.threshold)} 元
        </span>
      </div>
      <div className="relative h-2.5">
        {/* 轨道负责圆角并裁切两段填充：两端都是圆的，不依赖每段自己的圆角 */}
        <div className="absolute inset-0 overflow-hidden rounded-full bg-sunken">
          <motion.div
            className="absolute inset-y-0 left-0 bg-ink-3/50"
            initial={{ width: 0 }}
            animate={{ width: pct(before) }}
            transition={spring.soft}
          />
          <motion.div
            className={`absolute inset-y-0 rounded-r-full ${c.red ? "bg-red" : "bg-yellow"}`}
            style={{ left: pct(before) }}
            initial={{ width: 0 }}
            animate={{ width: pct(plan) }}
            transition={{ ...spring.soft, delay: 0.1 }}
          />
        </div>
        <div
          className="absolute -inset-y-1 w-0.5 rounded bg-ink"
          style={{ left: pct(threshold) }}
          title={`${money(c.threshold)} 元阈值`}
        />
      </div>
      <div className="flex gap-4 text-[11px] text-ink-3">
        <span>
          本笔之前 <b className="font-mono font-medium text-ink-2">{money(c.before)}</b>
        </span>
        <span>
          本计划 <b className="font-mono font-medium text-ink-2">{money(c.plan)}</b>
        </span>
        <span>
          之后 <b className="font-mono font-medium text-ink-2">{money(c.after)}</b>
        </span>
      </div>
      {c.red && (
        <div className="rounded-lg bg-red-soft px-3 py-2 text-[12px] text-red">
          日累计超过 {money(c.threshold)} 元，因此计入日累计的操作升为红色，需要验证码。
        </div>
      )}
    </div>
  );
}
