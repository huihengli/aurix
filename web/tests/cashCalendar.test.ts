import { describe, expect, it } from "vitest";
import { demoCalendar, forecast } from "../chat/src/cashCalendar";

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

  it("日期格用的净额是当天支出与预留释放相抵后的结果", () => {
    const rows = forecast(data, "demo");
    // 12-01 只有 3,800 房租支出；12-03 是 1,260 还款 − 200 预留释放
    expect(rows.find((row) => row.date === "2026-12-01")?.net).toBe(-380_000);
    expect(rows.find((row) => row.date === "2026-12-03")).toMatchObject({
      scheduledOut: 126_000, releasedAmount: 20_000, net: -106_000,
    });
    expect(rows.filter((row) => row.net !== 0).map((row) => row.date)).toEqual([
      "2026-12-01", "2026-12-03", "2026-12-05",
    ]);
  });

  it("只从可支配余额扣除预留，并在到期释放日当天释放", () => {
    const rows = forecast(data, "demo");
    expect(rows.find((row) => row.date === "2026-12-01")).toMatchObject({
      balance: 84_000, reserved: 20_000, spendable: 64_000,
    });
    expect(rows.find((row) => row.date === "2026-12-02")?.reserved).toBe(20_000);
    expect(rows.find((row) => row.date === "2026-12-03")).toMatchObject({
      balance: -42_000, reserved: 0, spendable: -42_000,
      released: [{ name: "交通备用金" }],
    });
    // 一笔预留只在一个日期上出现：到期释放日的次日不再有"释放"，也不再占用可支配余额
    expect(rows.find((row) => row.date === "2026-12-04")).toMatchObject({
      released: [], releasedAmount: 0, reserved: 0,
    });
  });

  it("展示扣款账户未知的代扣金额，但不从所选账户扣除", () => {
    const bills = [{ id: "unmapped", account: "", date: "2026-12-01", amount: "25", name: "代扣", source: "澜台代扣" }];
    const day = forecast({ ...data, bills }, "demo").find((row) => row.date === "2026-12-01");
    expect(day).toMatchObject({ scheduledOut: 2500, outgoing: 0, balance: 464_000, bills });
  });

  it("不跨账户合并账单、预留或余额", () => {
    const other = { id: "other", name: "其他账户", available: "20000" };
    const rows = forecast({ ...data, accounts: [...data.accounts, other] }, "other");
    expect(rows.every((row) => row.spendable === 2_000_000)).toBe(true);
  });
});
