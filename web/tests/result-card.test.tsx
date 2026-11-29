// 结果卡：只认运行时给的 effect；字段来自 display 与白名单 result；执行时间按银行时钟显示。
import { cleanup, fireEvent, render, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import type { PlanNodeView, PlanView } from "../chat/src/api";
import { ResultCard, ResultCards, receiptsOf } from "../chat/src/components/ResultCard";
import { toolLabel } from "../chat/src/tools";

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

  it("存钱计划的结果卡写中文名，不暴露 savings_create", () => {
    const [r] = receiptsOf(
      plan([
        {
          tool: "savings_create",
          run: {
            key: "n0",
            status: "DONE",
            display: { amount: "200.00", purpose: "买手机", saving_plan: "2026-11-01 起每天 20.00 元，共 10 期" },
            effect: "changed",
          },
        },
      ]),
    );
    const { container } = render(<ResultCard tool={r!.tool} run={r!.run} />);
    const text = container.textContent ?? "";
    expect(text).toContain("创建存钱计划");
    expect(text).toContain("已生效");
    expect(text).toContain("¥200.00");
    // 要素行：用途与代码算出来的分期安排
    expect(text).toContain("买手机");
    expect(text).toContain("分期安排");
    expect(text).toContain("每天 20.00 元");
    expect(text).not.toContain("savings_create");
    // 三种存钱工具都有自己的名字
    expect(toolLabel("savings_adjust")).toBe("调整存钱计划");
    expect(toolLabel("savings_cancel")).toBe("停用存钱计划");
  });
});

describe("多张结果卡叠成一摞", () => {
  /** 两张都办成了：一笔转账、一次卡片冻结 */
  const two = plan([
    {
      tool: "prepare_transfer",
      run: {
        key: "n0",
        status: "DONE",
        display: { amount: "200.00", payee: "张三（尾号3301）" },
        effect: "executed",
        result: { transaction_id: "txn_5b1e7c6d2f" },
      },
    },
    { tool: "freeze_card", run: { key: "n1", status: "DONE", display: { card: "尾号8821" }, effect: "changed" } },
  ]);

  it("一次只显示顶牌：默认第一张，后面只露牌边", () => {
    const { container, getByRole, getAllByRole, getByText } = render(<ResultCards receipts={receiptsOf(two)} />);
    const panel = getByRole("tabpanel");
    // 只有顶牌有内容；牌边不带内容、对读屏隐藏
    expect(panel.querySelectorAll("section")).toHaveLength(1);
    expect(panel.querySelector("section")?.getAttribute("aria-label")).toBe("转账 · 已执行");
    const peeks = [...panel.children].filter((el) => el.getAttribute("aria-hidden") === "true");
    expect(peeks).toHaveLength(1);
    expect((peeks[0] as HTMLElement).textContent).toBe("");
    expect(panel.textContent).toContain("¥200.00");
    expect(panel.textContent).not.toContain("尾号8821");
    // 两张牌两个圆点，文字说明「第几张 / 共几张」
    expect(getAllByRole("tab").map((t) => t.getAttribute("aria-label"))).toEqual([
      "第 1 张：转账 · 已执行",
      "第 2 张：紧急冻结 · 已生效",
    ]);
    expect(getByText(/1 \/ 2/)).toBeTruthy();
    expect(container.textContent).toContain("左右拖动卡片切换");
  });

  it("点圆点翻到下一张，旧牌去掉、计数跟着走", async () => {
    const { getByRole, getAllByRole, getByText } = render(<ResultCards receipts={receiptsOf(two)} />);
    const panel = getByRole("tabpanel");
    const top = () => panel.querySelectorAll("section");
    fireEvent.click(getAllByRole("tab")[1]!);
    await waitFor(() => expect(top()).toHaveLength(1));
    expect(top()[0]?.getAttribute("aria-label")).toMatch(/冻结/);
    expect(panel.textContent).toContain("尾号8821");
    expect(panel.textContent).not.toContain("¥200.00");
    expect(getByText(/2 \/ 2/)).toBeTruthy();
  });

  it("只有一张时就是一张普通的卡，不出折叠与索引", () => {
    const { container, queryByRole } = render(<ResultCards receipts={receiptsOf(plan([{ tool: "prepare_transfer", run: { key: "n0", status: "DONE", display: {}, effect: "executed" } }]))} />);
    expect(queryByRole("tablist")).toBeNull();
    expect(queryByRole("tabpanel")).toBeNull();
    expect(container.querySelectorAll("section")).toHaveLength(1);
  });

  it("一张都没办成时什么都不出", () => {
    const { container } = render(<ResultCards receipts={[]} />);
    expect(container.textContent).toBe("");
  });
});
