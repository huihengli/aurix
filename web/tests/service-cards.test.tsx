// 服务卡片：逐张校验（坏卡片丢掉、不连累整条回复）；渲染只排版运行时给的数字。
import { cleanup, fireEvent, render, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { ChatSchema, type ServiceCard } from "../chat/src/api";
import { billTabLabels, ServiceCards } from "../chat/src/components/ServiceCards";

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
  it("存钱计划卡：已攒 / 目标、进度、每期与截止日，并写明钱没被转走", () => {
    const cards: ServiceCard[] = [
      {
        type: "savings",
        account_tail: "1001",
        account_name: "活期账户",
        purpose: "买手机",
        target: "600.00",
        saved: "200.00",
        per_amount: "200.00",
        installments: 3,
        cadence_days: 1,
        next_date: "2026-12-02",
        deadline: "2026-12-04",
        status: "active",
      },
    ];
    const { container } = render(<ServiceCards cards={cards} />);
    const text = container.textContent ?? "";
    expect(text).toContain("买手机");
    expect(text).toContain("¥200.00");
    expect(text).toContain("/ 600.00 元");
    expect(text).toContain("33%");
    expect(text).toContain("每天 200.00 元");
    expect(text).toContain("3 期");
    expect(text).toContain("2026-12-02");
    expect(text).toContain("2026-12-04 释放");
    expect(text).toContain("攒钱中");
    // 边界要写在卡片上：钱一直在账户里，不是银行冻结
    expect(text).toContain("不是银行冻结");
  });
});

type Bill = Extract<ServiceCard, { type: "bill" }>;
const bill: Bill = { type: "bill", period: "2026-10", income: "0.00", expense: "0.00", categories: [] };

describe("多张卡片省纵向空间", () => {
  const twoAccounts: ServiceCard[] = [
    { ...bill, account_tail: "1001", account_name: "活期账户", expense: "22365.74" },
    { ...bill, account_tail: "1002", account_name: "储蓄账户", expense: "5.00" },
  ];

  it("两个账户的账单叠成一摞，顶牌是第一张；点标签翻到另一张", async () => {
    const { getAllByRole, getByRole, getByText } = render(<ServiceCards cards={twoAccounts} />);
    const tabs = getAllByRole("tab");
    expect(tabs.map((t) => t.textContent)).toEqual(["活期账户 · 1001", "储蓄账户 · 1002"]);
    expect(tabs[0]?.getAttribute("aria-selected")).toBe("true");
    const panel = getByRole("tabpanel");
    // 只有顶牌有内容；后面的牌边不带内容、对读屏隐藏
    const top = () => panel.querySelectorAll("section");
    expect(top()).toHaveLength(1);
    expect(top()[0]?.getAttribute("aria-label")).toBe("2026 年 10 月账单 · 活期账户 · 尾号 1001");
    expect(panel.querySelectorAll("[aria-hidden]")).toHaveLength(1);
    expect(getByText(/1 \/ 2/)).toBeTruthy();

    fireEvent.click(tabs[1]!);
    expect(tabs[1]?.getAttribute("aria-selected")).toBe("true");
    // 旧顶牌飞出后移除，只剩新顶牌
    await waitFor(() => expect(top()).toHaveLength(1));
    expect(top()[0]?.getAttribute("aria-label")).toBe("2026 年 10 月账单 · 储蓄账户 · 尾号 1002");
    expect(panel.textContent).not.toContain("22,365.74");
    expect(getByText(/2 \/ 2/)).toBeTruthy();
  });

  it("左右键与 Home / End 切换标签，焦点跟着走", () => {
    const three: ServiceCard[] = [...twoAccounts, { ...bill, account_tail: "1003", expense: "1.00" }];
    const { getAllByRole } = render(<ServiceCards cards={three} />);
    const tabs = getAllByRole("tab");
    tabs[0]!.focus();
    fireEvent.keyDown(tabs[0]!, { key: "ArrowRight" });
    expect(document.activeElement).toBe(tabs[1]);
    expect(tabs[1]?.getAttribute("aria-selected")).toBe("true");
    fireEvent.keyDown(tabs[1]!, { key: "End" });
    expect(document.activeElement).toBe(tabs[2]);
    fireEvent.keyDown(tabs[2]!, { key: "ArrowRight" }); // 末尾再往右回到第一张
    expect(document.activeElement).toBe(tabs[0]);
    fireEvent.keyDown(tabs[0]!, { key: "ArrowLeft" });
    expect(document.activeElement).toBe(tabs[2]);
    // 只有当前标签在 Tab 键顺序里
    expect(tabs.map((t) => t.tabIndex)).toEqual([-1, -1, 0]);
  });

  it("标签文字：没有账户时用期间，重名时两样都带上", () => {
    expect(billTabLabels([{ ...bill, period: "2026-09" }, bill])).toEqual(["2026 年 9 月账单", "2026 年 10 月账单"]);
    expect(
      billTabLabels([
        { ...bill, period: "2026-09", account_tail: "1001" },
        { ...bill, account_tail: "1001" },
      ]),
    ).toEqual(["2026 年 9 月账单 · 尾号 1001", "2026 年 10 月账单 · 尾号 1001"]);
    // 没有账户名时标签写「尾号 xxxx」，不只是四个数字
    expect(billTabLabels([{ ...bill, account_tail: "1001" }, { ...bill, account_tail: "1002" }])).toEqual([
      "尾号 1001",
      "尾号 1002",
    ]);
  });

  it("只有一张账单时不出标签", () => {
    const { queryByRole } = render(<ServiceCards cards={[twoAccounts[0]!]} />);
    expect(queryByRole("tablist")).toBeNull();
  });

  it("多张余额卡并排，免责说明只写一次", () => {
    const { container } = render(
      <ServiceCards
        cards={[
          { type: "balance", account_tail: "1001", account_name: "活期账户", available: "50800.00" },
          { type: "balance", account_tail: "1002", account_name: "储蓄账户", available: "120000.00" },
        ]}
      />,
    );
    expect(container.querySelector(".grid-cols-2")?.children).toHaveLength(2);
    expect(container.textContent?.match(/以银行本次查询为准/g)).toHaveLength(1);
    expect(container.textContent).toContain("¥120,000.00");
  });

  it("品类超过 3 个时其余折叠，点开看全部", () => {
    const cats = ["餐饮", "交通", "购物", "日用", "娱乐"].map((label) => ({ label, total: "10.00" }));
    const { container, getByRole } = render(<ServiceCards cards={[{ ...bill, categories: cats }]} />);
    expect(container.querySelectorAll("li")).toHaveLength(3);
    const more = getByRole("button", { name: /其余 2 类/ });
    expect(more.getAttribute("aria-expanded")).toBe("false");
    fireEvent.click(more);
    expect(container.querySelectorAll("li")).toHaveLength(5);
    expect(getByRole("button", { name: /收起/ }).getAttribute("aria-expanded")).toBe("true");
  });
});
