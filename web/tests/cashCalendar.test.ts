import { describe, expect, it } from "vitest";
import { demoCalendar, forecast, purchaseAmount } from "../chat/src/cashCalendar";

describe("资金日历", () => {
  const data = demoCalendar();

  it("首周显示三笔待支付，并算出首个缺口和对应账单", () => {
    const rows = forecast(data, "demo");
    expect(rows).toHaveLength(30);
    expect(rows.slice(0, 7).flatMap((row) => row.bills)).toHaveLength(3);
    expect(rows.find((row) => row.balance < 0)).toMatchObject({
      date: "2026-12-03", beforeBills: 84_000, balance: -42_000,
      bills: [{ name: "信用卡还款" }],
    });
  });

  it("修改购买日后重新计算，保留原计划", () => {
    const amount = purchaseAmount("今天买个 800 元的耳机");
    const before = forecast(data, "demo");
    const today = forecast(data, "demo", { date: data.today, amount });
    const later = forecast(data, "demo", { date: "2026-12-06", amount });
    expect(today.find((row) => row.date === "2026-12-03")?.balance).toBe(-122_000);
    expect(later.find((row) => row.date === "2026-12-03")?.balance).toBe(-42_000);
    expect(forecast(data, "demo")).toEqual(before);
  });

  it("不把另一账户余额并入扣款账户，也不接受多笔或负数消费", () => {
    const other = { id: "other", name: "其他账户", available: "20000" };
    const rows = forecast({ ...data, accounts: [...data.accounts, other] }, "other");
    expect(rows.every((row) => row.balance === 2_000_000)).toBe(true);
    expect(purchaseAmount("耳机 800 元，运费 10 元")).toBeNaN();
    expect(purchaseAmount("退货 -80 元")).toBeNaN();
  });
});
