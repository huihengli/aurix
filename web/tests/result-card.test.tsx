// 结果卡：只认运行时给的 effect；字段来自 display 与白名单 result；执行时间按银行时钟显示。
import { cleanup, render } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import type { PlanNodeView, PlanView } from "../chat/src/api";
import { ResultCard, receiptsOf } from "../chat/src/components/ResultCard";

afterEach(cleanup);

type Run = PlanNodeView["runs"][number];

function plan(runs: { tool: string; run: Run }[]): PlanView {
  return {
    plan_id: "p",
    status: "done",
    max_tier: "yellow",
    needs_plan_approval: false,
    order: runs.map((_, i) => `n${i}`),
    nodes: runs.map(({ tool, run }, i) => ({
      id: `n${i}`,
      tool,
      depends_on: [],
      fund_from: null,
      for_each: false,
      tier: "yellow",
      required: null,
      step_up: null,
      confirm: null,
      irreversible: false,
      runs: [run],
    })),
    cumulative: null,
  };
}

describe("结果卡", () => {
  it("只为带 effect 的运行出卡：没办成的、等确认的都不出", () => {
    const p = plan([
      { tool: "prepare_transfer", run: { key: "n0", status: "DONE", display: {}, effect: "executed" } },
      { tool: "prepare_transfer", run: { key: "n1", status: "CONFIRMING", display: { amount: "1.00" } } },
      { tool: "prepare_transfer", run: { key: "n2", status: "DONE", display: {} } },
    ]);
    expect(receiptsOf(p).map((r) => r.id)).toEqual(["n0"]);
  });

  it("已执行的转账：金额 hero、收款方、流水号、银行时间", () => {
    const [r] = receiptsOf(
      plan([
        {
          tool: "prepare_transfer",
          run: {
            key: "n0",
            status: "DONE",
            display: { amount: "200.00", payee: "张三（尾号3301）", note: "午饭" },
            effect: "executed",
            result: { transaction_id: "txn_5b1e7c6d2f", fee: "0.00", executed_at: "2026-10-09T14:05:07+01:00" },
          },
        },
      ]),
    );
    const { container } = render(<ResultCard tool={r!.tool} run={r!.run} />);
    const text = container.textContent ?? "";
    expect(text).toContain("已执行");
    expect(text).toContain("¥200.00");
    expect(text).toContain("张三（尾号3301）");
    expect(text).toContain("txn_5b1e7c6d2f");
    // 银行墙上时间，不换算到浏览器时区
    expect(text).toContain("10-09 14:05:07");
    expect(text).toContain("0.00 元");
  });

  it("直接生效接口原本就是目标状态：说无需变更，不说已生效", () => {
    const [r] = receiptsOf(
      plan([{ tool: "freeze_card", run: { key: "n0", status: "DONE", display: { card: "尾号8821" }, effect: "unchanged" } }]),
    );
    const { container } = render(<ResultCard tool={r!.tool} run={r!.run} />);
    expect(container.textContent).toContain("无需变更");
    expect(container.textContent).not.toContain("已生效");
    expect(container.textContent).not.toContain("已执行");
  });

  it("到期日原样显示，不当作时间戳", () => {
    const [r] = receiptsOf(
      plan([
        {
          tool: "prepare_deposit",
          run: { key: "n0", status: "DONE", display: {}, effect: "executed", result: { maturity_date: "2027-10-09" } },
        },
      ]),
    );
    const { container } = render(<ResultCard tool={r!.tool} run={r!.run} />);
    expect(container.textContent).toContain("2027-10-09");
  });
});
