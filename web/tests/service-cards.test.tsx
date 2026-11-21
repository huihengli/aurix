// 服务卡片：逐张校验（坏卡片丢掉、不连累整条回复）；渲染只排版运行时给的数字。
import { cleanup, render } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { ChatSchema, type ServiceCard } from "../chat/src/api";
import { ServiceCards } from "../chat/src/components/ServiceCards";

afterEach(cleanup);

const base = { session_id: "s", trace_id: "t", kind: "reply", reply: "见卡片", options: [], notices: [] };

describe("卡片解析", () => {
  it("认不出或不合格的卡片丢掉，其余照常", () => {
    const r = ChatSchema.parse({
      ...base,
      cards: [
        { type: "balance", account_tail: "1001", available: "50800.00" },
        { type: "balance", available: "很多" },
        { type: "weather", temp: "20" },
      ],
    });
    expect(r.cards).toEqual([{ type: "balance", account_tail: "1001", available: "50800.00" }]);
  });

  it("旧运行时没有 cards 字段时为空", () => {
    expect(ChatSchema.parse(base).cards).toEqual([]);
  });
});

describe("卡片渲染", () => {
  it("余额卡：可用余额做 hero，尾号与额度", () => {
    const cards: ServiceCard[] = [
      { type: "balance", account_tail: "1001", balance: "50800.00", available: "50800.00", daily_limit: "100000.00" },
    ];
    const { container } = render(<ServiceCards cards={cards} />);
    const text = container.textContent ?? "";
    expect(text).toContain("¥50,800.00");
    expect(text).toContain("尾号 1001");
    expect(text).toContain("100,000.00 元");
    // 余额与可用相同时不重复列一行
    expect(text).not.toContain("账户余额");
  });

  it("账单卡：收支、环比、品类条与每月柱（含表格视图）", () => {
    const cards: ServiceCard[] = [
      {
        type: "bill",
        period: "2026-10",
        from: "2026-10-01",
        to: "2026-10-12",
        income: "12000.00",
        expense: "3456.70",
        net: "8543.30",
        categories: [
          { label: "餐饮", total: "1200.00", share: "34.7%" },
          { label: "交通", total: "300.00", share: "8.7%" },
        ],
        months: [
          { month: "2026-09", income: "12000.00", expense: "3000.00" },
          { month: "2026-10", income: "12000.00", expense: "3456.70" },
        ],
        previous: { period: "2026-09", expense: "3000.00", change_pct: "15.2%" },
        partial: true,
      },
    ];
    const { container } = render(<ServiceCards cards={cards} />);
    const text = container.textContent ?? "";
    expect(text).toContain("2026 年 10 月账单");
    expect(text).toContain("3,456.70");
    expect(text).toContain("增加 15.2%");
    expect(text).toContain("餐饮");
    expect(text).toContain("统计不完整");
    expect(container.querySelector("table")?.textContent).toContain("2026-09");
  });

  it("同一期间两个账户各一张账单卡，各自标出账户", () => {
    const bill = { type: "bill" as const, period: "2026-10", income: "0.00", categories: [] };
    const cards: ServiceCard[] = [
      { ...bill, account_tail: "1001", account_name: "活期账户", expense: "22365.74" },
      { ...bill, account_tail: "1002", account_name: "储蓄账户", expense: "5.00" },
    ];
    const { getByLabelText } = render(<ServiceCards cards={cards} />);
    expect(getByLabelText("2026 年 10 月账单 · 活期账户 · 尾号 1001").textContent).toContain("22,365.74");
    expect(getByLabelText("2026 年 10 月账单 · 储蓄账户 · 尾号 1002").textContent).toContain("5.00");
  });
});
