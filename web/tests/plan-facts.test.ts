// 计划卡要素：只取 plan_view 节点的 display，不编造；主步骤选分级最高、带金额的。
import { describe, expect, it } from "vitest";
import type { PlanNodeView, PlanView } from "../chat/src/api";
import { planFacts } from "../chat/src/planFacts";

function node(id: string, tool: string, tier: PlanNodeView["tier"], display: Record<string, string> | null): PlanNodeView {
  return {
    id,
    tool,
    depends_on: [],
    fund_from: null,
    for_each: false,
    tier,
    required: null,
    step_up: null,
    confirm: null,
    irreversible: false,
    runs: display ? [{ key: id, status: "PENDING", display }] : [],
  };
}

function plan(nodes: PlanNodeView[]): PlanView {
  return {
    plan_id: "p",
    status: "awaiting_confirmation",
    max_tier: "red",
    needs_plan_approval: false,
    order: nodes.map((n) => n.id),
    nodes,
    cumulative: null,
  };
}

describe("计划卡要素", () => {
  it("选带金额、分级最高的步骤作主步骤，金额分组显示，要素按固定顺序", () => {
    const f = planFacts(
      plan([
        node("n1", "list_payees", "green", { payee: "李四（尾号6612）" }),
        node("n2", "prepare_transfer", "red", { note: "午饭", amount: "1500.00", payee: "李四（尾号6612）" }),
      ]),
    );
    expect(f).not.toBeNull();
    expect(f?.amount).toBe("1,500.00");
    expect(f?.rows).toEqual([
      { k: "收款方", v: "李四（尾号6612）" },
      { k: "备注", v: "午饭" },
    ]);
    expect(f?.more).toBe(1);
  });

  it("没有任何 display 时不显示要素（不从正文里猜）", () => {
    expect(planFacts(plan([node("n1", "prepare_transfer", "red", null)]))).toBeNull();
    expect(planFacts(plan([node("n1", "prepare_transfer", "red", {})]))).toBeNull();
  });

  it("没有金额时不出 hero，只有要素行", () => {
    const f = planFacts(plan([node("n1", "freeze_card", "yellow", { card: "尾号8821" })]));
    expect(f?.amount).toBeNull();
    expect(f?.rows).toEqual([{ k: "卡片", v: "尾号8821" }]);
  });
});
