export type Bill = {
  id: string; account: string; date: string; amount: string; name: string; source: string;
  reminderKey?: string; reminderSet?: boolean; projected?: boolean;
  /** 定时转账提醒：到点只提醒、不会自动转出（不是预留，也没有扣过款） */
  remindOnly?: boolean;
};
/** 每月固定收入：只作预算日历里的"预计入账"，不参与可支配、预留与任何扣款判断 */
export type Income = {
  id: string; account: string; date: string; amount: string; name: string; source: string;
  projected?: boolean;
};
export type Reservation = { id: string; account: string; name: string; amount: string; until: string | null };
/** 自动存钱计划（小荷包）：每期只在 Aurix 账本里占用额度，钱不离开账户 */
export type SavingsPlan = {
  id: string; account: string; purpose: string; target: string; saved: string;
  perAmount: string; cadenceDays: number; installments: number;
  nextDate: string | null; deadline: string; status: string; progress: number;
};
/** 存钱计划的一期：从 due 那天起占用，到计划截止日当天释放 */
export type SavingInstallment = {
  planId: string; account: string; date: string; amount: string; status: string;
};
export type CashCalendarData = {
  today: string;
  /** pending：无 fund_from 的未终态扣款（已 prepare、等用户在确认框里处理）：占用可支配但不进余额 */
  accounts: { id: string; name: string; available: string; pending?: string }[];
  bills: Bill[];
  /** 预计入账。缺省当空数组：老快照与示例数据没有这一项 */
  incomes?: Income[];
  mandateSummary?: { received: number | null; unusable: number };
  reservations?: Reservation[];
  /** 自动存钱：计划摘要与逐期占用。缺省当空数组（老快照没有这两项） */
  savingsPlans?: SavingsPlan[];
  savings?: SavingInstallment[];
};

export function addDays(day: string, offset: number): string {
  const date = new Date(day + "T00:00:00Z");
  date.setUTCDate(date.getUTCDate() + offset);
  return date.toISOString().slice(0, 10);
}

export function cents(value: string): number {
  const match = /^(-?)(\d+)(?:\.(\d{1,2}))?$/.exec(value);
  if (!match) return NaN;
  const total = Number(match[2]) * 100 + Number((match[3] ?? "").padEnd(2, "0"));
  return Number.isSafeInteger(total) ? total * (match[1] ? -1 : 1) : NaN;
}

/** 可以缺省的金额（老快照没有 `pending` 这类字段）：缺了或读不懂都当 0。 */
function centsOrZero(value: string | undefined): number {
  const total = cents(value ?? "0");
  return Number.isFinite(total) ? total : 0;
}

export function forecast(data: CashCalendarData, account: string) {
  const opening = data.accounts.find((item) => item.id === account);
  let balance = opening ? cents(opening.available) : NaN;
  // 未终态扣款：钱还没出去（余额里不减），但这笔钱已经不能再去花（可支配里要减，§17.3）
  const pending = opening ? centsOrZero(opening.pending) : 0;
  const accountBills = data.bills.filter((bill) => bill.account === account);
  const accountIncomes = (data.incomes ?? []).filter((income) => income.account === account);
  const accountReservations = (data.reservations ?? []).filter((entry) => entry.account === account);
  // 自动存钱：期次从 due 那天起占用，到计划截止日当天释放（与后端口径一致）。
  // 服务端已经把"截止日 <= 今天"的计划剔掉了，这里按 deadline 判断即可。
  const plans = new Map((data.savingsPlans ?? []).map((plan) => [plan.id, plan]));
  const accountSavings = (data.savings ?? []).filter((item) => item.account === account);
  return Array.from({ length: 30 }, (_, offset) => {
    const date = addDays(data.today, offset);
    const bills = accountBills.filter((bill) => bill.date === date);
    const unmappedBills = account === data.accounts[0]?.id
      ? data.bills.filter((bill) => bill.date === date && !data.accounts.some((item) => item.id === bill.account))
      : [];
    const incomes = accountIncomes.filter((income) => income.date === date);
    const unmappedIncomes = account === data.accounts[0]?.id
      ? (data.incomes ?? []).filter((income) =>
        income.date === date && !data.accounts.some((item) => item.id === income.account))
      : [];
    const scheduledOut = [...bills, ...unmappedBills].reduce((total, bill) => total + cents(bill.amount), 0);
    const outgoing = bills.reduce((total, bill) => total + cents(bill.amount), 0);
    // until 是到期释放日：这一天当天释放。占用的最后一天是 until 的前一天，
    // 一笔预留只在一个日期上出现（之前是"仍有预留"，到期当天是"释放"）。
    const reservations = accountReservations.filter((entry) => !entry.until || entry.until > date);
    const released = accountReservations.filter((entry) => entry.until === date);
    const releasedAmount = released.reduce((total, entry) => total + cents(entry.amount), 0);
    const reserved = reservations.reduce((total, entry) => total + cents(entry.amount), 0);
    // 存钱占用：已经到期的那几期只要还没到截止日就算占着；当天刚开始占的单独标出来画「存」。
    // 它只占可支配、不进余额，也不进当天净额（不是花掉，是自己的钱挪进信封）。
    const saving = accountSavings.filter((item) => {
      const plan = plans.get(item.planId);
      return item.date <= date && (!plan || plan.deadline > date);
    });
    const savingToday = saving.filter((item) => item.date === date);
    const savingsHeld = saving.reduce((total, item) => total + cents(item.amount), 0);
    const savingsToday = savingToday.reduce((total, item) => total + cents(item.amount), 0);
    // 当天在占用期的计划名（详情里列出来）；占用期不等于"当天新存"，格子上的标记要分得开
    const savingsPlansActive = [...new Set(saving.map((item) => plans.get(item.planId)?.purpose ?? "存钱计划"))];
    // 预计收入只算本账户的：它只用于"预计入账"的展示口径，绝不参与下面 balance / spendable
    const incomeTotal = incomes.reduce((total, income) => total + cents(income.amount), 0);
    const beforeBills = balance;
    balance -= outgoing;
    return {
      date, bills: [...bills, ...unmappedBills], outgoing, scheduledOut, reservations, released, releasedAmount,
      incomes: [...incomes, ...unmappedIncomes], incomeTotal,
      reserved, pending, beforeBills, balance,
      // 存钱计划：当天开始的期次（界面上标出金额）与此前各期累计的占用
      savingToday, savingsToday, savingsHeld, savingsPlansActive,
      // 安全口径：可支配不含预计收入（没到账的钱不能当成能花的），也不含已 prepare、等确认的扣款
      spendable: balance - reserved - savingsHeld - pending,
      // 展示口径：含预计收入，界面上必须与上面分开标注
      balanceWithIncome: balance + incomeTotal,
      spendableWithIncome: balance + incomeTotal - reserved - savingsHeld - pending,
      // 日历格子只显示当天净额：预计入账与预计支出、预留到期释放一样计一个方向
      // （收入为正、支出为负），格子按净额方向整格变色。注意它只是当天的"gross 变动"，
      // 不是可用余额：没到账的收入不进 balance / spendable；存钱也不是支出，不进净额。
      net: releasedAmount + incomeTotal - scheduledOut,
    };
  });
}
export function demoCalendar(): CashCalendarData {
  const today = "2026-11-29";
  // 自动存钱示例：20 天攒 600 元、每天 30 元，钱一直留在账户里，只占可支配
  const savingsDays = 20;
  return {
    today,
    accounts: [{ id: "demo", name: "示例账户", available: "4640" }],
    reservations: [{ id: "travel", account: "demo", name: "交通备用金", amount: "200", until: "2026-12-03" }],
    savingsPlans: [
      {
        id: "svp_demo", account: "demo", purpose: "买手机", target: "600", saved: "30",
        perAmount: "30", cadenceDays: 1, installments: savingsDays,
        nextDate: addDays(today, 1), deadline: addDays(today, savingsDays),
        status: "active", progress: 0.05,
      },
    ],
    savings: Array.from({ length: savingsDays }, (_, index) => ({
      planId: "svp_demo", account: "demo", date: addDays(today, index), amount: "30",
      status: index === 0 ? "held" : "pending",
    })),
    incomes: [
      { id: "salary", account: "demo", date: "2026-12-10", amount: "8000", name: "工资", source: "Aurix 固定收入" },
    ],
    bills: [
      { id: "rent", date: "2026-12-01", name: "房租", amount: "3800" },
      { id: "card", date: "2026-12-03", name: "信用卡还款", amount: "1260" },
      { id: "subscription", date: "2026-12-05", name: "会员续费", amount: "68" },
    ].map((bill) => ({ ...bill, account: "demo", source: "示例支付安排" })),
  };
}
