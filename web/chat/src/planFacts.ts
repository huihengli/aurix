// 计划卡的要素（docs/前端UIUX优化方案v2.md §4.4）：只取运行时 plan_view 里节点的 display 字段——
// 那是运行时从已校验的参数渲染出来的（号码已换成尾号），不从回复正文里解析任何数字。
// 字段不存在就不显示，不编造。
import { money } from "@shared/format";
import { tierRank } from "@shared/Tier";
import type { PlanView } from "./api";
import { toolLabel } from "./tools";

/** display 键 → 要素行标签。金额单独做成 hero，不在这里。 */
const LABEL: Record<string, string> = {
  payee: "收款方",
  merchant: "商户",
  card: "卡片",
  product: "产品",
  shares: "份额",
  purpose: "用途",
  schedule: "时间",
  memory: "记住",
  note: "备注",
  // 自动存钱：代码算出来的分期日程（"2026-11-01 起每天 20.00 元，共 10 期"）
  saving_plan: "分期安排",
};
const ORDER = Object.keys(LABEL);

/** display → 要素行（固定顺序，缺的不出），计划卡与结果卡共用 */
export function displayRows(d: Readonly<Record<string, string>>): { k: string; v: string }[] {
  return ORDER.filter((k) => d[k]).map((k) => ({ k: LABEL[k] ?? k, v: d[k] ?? "" }));
}

export type PlanFacts = {
  action: string; // 主步骤的工具名（人话）
  amount: string | null; // 已分组的金额，如 "1,500.00"
  rows: { k: string; v: string }[];
  more: number; // 除主步骤外还有几步也带要素（提示去面板看）
};

/**
 * 选一个"主步骤"展示要素：分级最高、带金额的优先；都没有金额就取分级最高、带任何要素的。
 * 只看每个节点的第一条运行记录（for_each 的多次运行在面板里看）。
 */
export function planFacts(plan: PlanView): PlanFacts | null {
  const withFacts = plan.nodes
    .map((n) => ({ n, d: n.runs[0]?.display ?? {} }))
    .filter(({ d }) => Object.keys(d).length > 0);
  if (!withFacts.length) return null;
  const score = (x: (typeof withFacts)[number]) => (x.d.amount ? 10 : 0) + tierRank(x.n.tier);
  const main = withFacts.reduce((a, b) => (score(b) > score(a) ? b : a));
  const rows = displayRows(main.d);
  return {
    action: toolLabel(main.n.tool),
    amount: main.d.amount ? money(main.d.amount) : null,
    rows,
    more: withFacts.length - 1,
  };
}
