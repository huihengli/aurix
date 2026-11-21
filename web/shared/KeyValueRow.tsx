// 要素行（docs/前端UIUX优化方案v2.md §1.2，参考支付宝的「收款方 / 付款方式 / 备注」）：
// 左标签右值，行距一致。计划卡、结果卡、详情面板共用。值按纯文本渲染。
import type { ReactNode } from "react";

export function KeyValueRow({ k, children }: { k: string; children: ReactNode }) {
  return (
    <div className="flex items-baseline justify-between gap-4 text-[14px]">
      <dt className="shrink-0 text-ink-3">{k}</dt>
      <dd className="m-0 min-w-0 text-right break-words text-ink">{children}</dd>
    </div>
  );
}
