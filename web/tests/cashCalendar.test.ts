import { describe, expect, it } from "vitest";
import { demoCalendar, forecast } from "../chat/src/cashCalendar";

describe("预算日历", () => {
  const data = demoCalendar();
  // 只看预留的用例：把示例里的自动存钱摘掉，断言才是"只有预留"的口径
  const noSavings = { ...data, savingsPlans: [], savings: [] };

  it("首周显示三笔待支付，并算出首个缺口和对应账单", () => {
    const rows = forecast(data, "demo");
    expect(rows).toHaveLength(30);
    expect(rows.slice(0, 7).flatMap((row) => row.bills)).toHaveLength(3);
    expect(rows.find((row) => row.balance < 0)).toMatchObject({
      date: "2026-12-03", beforeBills: 84_000, balance: -42_000,
      bills: [{ name: "信用卡还款" }],
    });
  });

  it("日期格的净额 = 预计入账 + 预留释放 − 预计支出", () => {
    const rows = forecast(data, "demo");
    // 12-01 只有 3,800 房租支出；12-03 是 1,260 还款 − 200 预留释放；12-10 是 8,000 工资入账
    expect(rows.find((row) => row.date === "2026-12-01")?.net).toBe(-380_000);
    expect(rows.find((row) => row.date === "2026-12-03")).toMatchObject({
      scheduledOut: 126_000, releasedAmount: 20_000, net: -106_000,
    });
    expect(rows.find((row) => row.date === "2026-12-10")).toMatchObject({
      incomeTotal: 800_000, scheduledOut: 0, net: 800_000,
    });
    expect(rows.filter((row) => row.net !== 0).map((row) => row.date)).toEqual([
      "2026-12-01", "2026-12-03", "2026-12-05", "2026-12-10",
    ]);
  });

  it("只从可支配余额扣除预留，并在到期释放日当天释放", () => {
    const rows = forecast(noSavings, "demo");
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

  it("未确认扣款占用可支配，但不改银行余额", () => {
    const withPending = {
      ...noSavings,
      accounts: [{ id: "demo", name: "示例账户", available: "4640", pending: "500" }],
    };
    const day = forecast(withPending, "demo").find((row) => row.date === data.today);
    // 464,000 − 20,000 预留 − 50,000 未确认扣款
    expect(day).toMatchObject({ pending: 50_000, spendable: 394_000, balance: 464_000 });
    // 老快照没有 pending 字段：按 0 处理，行为与之前一致
    expect(forecast(noSavings, "demo").find((row) => row.date === data.today)?.spendable).toBe(444_000);
  });

  it("不跨账户合并账单、预留或余额", () => {
    const other = { id: "other", name: "其他账户", available: "20000" };
    const rows = forecast({ ...data, accounts: [...data.accounts, other] }, "other");
    expect(rows.every((row) => row.spendable === 2_000_000)).toBe(true);
  });

  it("预计入账计入当天净额，但不进余额与可支配", () => {
    const day = forecast(data, "demo").find((row) => row.date === "2026-12-10");
    const bare = forecast({ ...data, incomes: [] }, "demo").find((row) => row.date === "2026-12-10");
    expect(day?.incomeTotal).toBe(800_000);
    expect(day?.incomes.map((income) => income.name)).toEqual(["工资"]);
    // 日历格：当天净额含预计入账（8,000 全额），与转出用同一个数字口径
    expect(bare?.net).toBe(0);
    expect(day?.net).toBe(800_000);
    // 安全口径：预计余额与可支配都和不设固定收入时完全一样
    expect(day).toMatchObject({ balance: bare?.balance, spendable: bare?.spendable });
    // 展示口径单独算，界面上要分开标注
    expect(day?.balanceWithIncome).toBe((day?.balance ?? 0) + 800_000);
    expect(day?.spendableWithIncome).toBe((day?.spendable ?? 0) + 800_000);
    // 收入之后的日子也不会因为"预计到账"而提前多出钱
    const after = forecast(data, "demo").find((row) => row.date === "2026-12-11");
    const bareAfter = forecast({ ...data, incomes: [] }, "demo").find((row) => row.date === "2026-12-11");
    expect(after?.balance).toBe(bareAfter?.balance);
    expect(after?.spendable).toBe(bareAfter?.spendable);
  });

  it("入账账户未知的固定收入列在首个账户下，但不计入该账户的预测", () => {
    const unknown = {
      id: "reimburse", account: "", date: "2026-12-02", amount: "100", name: "报销", source: "Aurix 固定收入",
    };
    const row = forecast({ ...data, incomes: [unknown] }, "demo").find((item) => item.date === "2026-12-02");
    expect(row?.incomes.map((income) => income.name)).toEqual(["报销"]);
    expect(row?.incomeTotal).toBe(0);
    expect(row?.spendableWithIncome).toBe(row?.spendable);
  });

  describe("自动存钱", () => {
    it("每期从当天起占用可支配，到截止日当天整体释放", () => {
      const rows = forecast(data, "demo");
      const first = rows.find((row) => row.date === "2026-11-29");
      // 示例：每期 30 元，从今天起一天一期，截止 12-19
      expect(first).toMatchObject({ savingsToday: 3_000, savingsHeld: 3_000 });
      expect(rows.find((row) => row.date === "2026-11-30")?.savingsHeld).toBe(6_000);
      // 12-18 是最后一期，合计 20 期 × 30 元
      expect(rows.find((row) => row.date === "2026-12-18")?.savingsHeld).toBe(60_000);
      // 截止日（12-19）当天释放
      expect(rows.find((row) => row.date === "2026-12-19")?.savingsHeld).toBe(0);
      expect(rows.find((row) => row.date === "2026-12-19")?.savingsToday).toBe(0);
    });

    it("存钱不进当天净额、不改银行余额，只减可支配", () => {
      const rows = forecast(data, "demo");
      const bare = forecast(noSavings, "demo");
      const day = rows.find((row) => row.date === "2026-12-01")!;
      const plain = bare.find((row) => row.date === "2026-12-01")!;
      // 不是花掉：余额与净额都不变（只有红色那条支出）
      expect(day.balance).toBe(plain.balance);
      expect(day.net).toBe(plain.net);
      // 3 期（11-29 / 11-30 / 12-01）× 30 元 从可支配里扣
      expect(day.savingsHeld).toBe(9_000);
      expect(day.spendable).toBe(plain.spendable - 9_000);
      expect(day.spendableWithIncome).toBe(plain.spendableWithIncome - 9_000);
    });

    it("已经到期、仍在占用期的期次也计入（后端不限起始日）", () => {
      // 计划从 11-27 开始、每天 30 元，今天之前已经占了两期：今天仍然占着
      const data2 = {
        ...data,
        savingsPlans: [{
          id: "svp_1", account: "demo", purpose: "买手机", target: "600", saved: "90",
          perAmount: "30", cadenceDays: 1, installments: 20, nextDate: "2026-11-30",
          deadline: "2026-12-17", status: "active", progress: 0.15,
        }],
        savings: ["2026-11-27", "2026-11-28", "2026-11-29"].map((date) => ({
          planId: "svp_1", account: "demo", date, amount: "30", status: "held",
        })),
      };
      const day = forecast(data2, "demo").find((row) => row.date === "2026-11-29")!;
      expect(day.savingsToday).toBe(3_000); // 只有今天这一期是"新开始占用"
      expect(day.savingsHeld).toBe(9_000); // 三期一起占着
    });

    it("不跨账户合并存钱占用", () => {
      const other = { id: "other", name: "其他账户", available: "20000" };
      const rows = forecast({ ...data, accounts: [...data.accounts, other] }, "other");
      expect(rows.every((row) => row.savingsHeld === 0 && row.spendable === 2_000_000)).toBe(true);
    });

    it("老快照没有 savings 字段：按没有存钱计划处理", () => {
      const { savingsPlans: _plans, savings: _items, ...legacy } = data;
      const rows = forecast(legacy, "demo");
      expect(rows.every((row) => row.savingsHeld === 0 && row.savingsToday === 0)).toBe(true);
    });
  });
});
