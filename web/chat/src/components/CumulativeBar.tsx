// 日累计进度条（docs/前端设计.md §5.2）：本笔之前 / 本计划 / 之后 与 1000 元阈值。
// "本笔之前"与"本计划"用同一色相的浅 / 深两段，中间留一道白缝；浅段有最小宽度，
// 金额很小时也看得出是一段数据，不会被当成轨道的灰色残影。图例色块与两段一一对应。
import { useEffect, useState } from "react";
import { cents, money } from "@shared/format";
import type { PlanView } from "../api";

const MIN_SEGMENT_PX = 6;

export function CumulativeBar({ c }: { c: NonNullable<PlanView["cumulative"]> }) {
  const before = cents(c.before);
  const plan = cents(c.plan);
  const after = cents(c.after);
  const threshold = cents(c.threshold);
  const scale = Math.max(after, threshold) * 1.15 || 1;
  const pct = (n: number) => Math.min(100, (n / scale) * 100);
  const tone = c.red ? "bg-red" : "bg-yellow";

  // 首次出现时从 0 长到目标宽度（CSS 过渡，只动宽度这一个属性）
  const [grown, setGrown] = useState(false);
  useEffect(() => {
    const t = requestAnimationFrame(() => setGrown(true));
    return () => cancelAnimationFrame(t);
  }, []);
  const width = (n: number) => (!grown || n <= 0 ? "0px" : `max(${MIN_SEGMENT_PX}px, ${pct(n)}%)`);

  return (
    <div className="space-y-2">
      <div className="flex flex-wrap items-baseline justify-between gap-x-3 text-[12px]">
        <span className="whitespace-nowrap text-ink-2">今日累计（转出 + 商户支付 + 在途）</span>
        <span className={`whitespace-nowrap font-mono tabular-nums ${c.red ? "text-red" : "text-ink"}`}>
          {money(c.after)} / {money(c.threshold)} 元
        </span>
      </div>
      <div className="relative h-2.5">
        {/* 轨道负责圆角并裁切填充：两端都是圆的 */}
        <div className="absolute inset-0 flex overflow-hidden rounded-full bg-sunken">
          <div
            className={`h-full shrink-0 ${tone} opacity-40 transition-[width] duration-500 ease-out`}
            style={{ width: width(before) }}
          />
          <div
            className={`h-full shrink-0 rounded-r-full ${tone} transition-[width] delay-100 duration-500 ease-out ${
              before > 0 ? "border-l-2 border-surface" : ""
            }`}
            style={{ width: width(plan) }}
          />
        </div>
        <div
          className="absolute -inset-y-1 w-0.5 rounded bg-ink"
          style={{ left: `${pct(threshold)}%` }}
          title={`${money(c.threshold)} 元阈值`}
        />
      </div>
      <div className="flex flex-wrap gap-x-4 gap-y-1 text-[11px] text-ink-3">
        <span className="flex items-center gap-1.5 whitespace-nowrap">
          <i className={`size-2 rounded-sm ${tone} opacity-40`} />
          本笔之前 <b className="font-mono font-medium text-ink-2">{money(c.before)}</b>
        </span>
        <span className="flex items-center gap-1.5 whitespace-nowrap">
          <i className={`size-2 rounded-sm ${tone}`} />
          本计划 <b className="font-mono font-medium text-ink-2">{money(c.plan)}</b>
        </span>
        <span className="whitespace-nowrap">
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
