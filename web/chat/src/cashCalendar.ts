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
export type CashCalendarData = {
  today: string;
  /** pending：无 fund_from 的未终态扣款（已 prepare、等用户在确认框里处理）：占用可支配但不进余额 */
  accounts: { id: string; name: string; available: string; pending?: string }[];
  bills: Bill[];
  /** 预计入账。缺省当空数组：老快照与示例数据没有这一项 */
  incomes?: Income[];
  mandateSummary?: { received: number | null; unusable: number };
  reservations?: Reservation[];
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
    // 预计收入只算本账户的：它只用于"预计入账"的展示口径，绝不参与下面 balance / spendable
    const incomeTotal = incomes.reduce((total, income) => total + cents(income.amount), 0);
    const beforeBills = balance;
    balance -= outgoing;
    return {
      date, bills: [...bills, ...unmappedBills], outgoing, scheduledOut, reservations, released, releasedAmount,
      incomes: [...incomes, ...unmappedIncomes], incomeTotal,
      reserved, pending, beforeBills, balance,
      // 安全口径：可支配不含预计收入（没到账的钱不能当成能花的），也不含已 prepare、等确认的扣款
      spendable: balance - reserved - pending,
      // 展示口径：含预计收入，界面上必须与上面分开标注
      balanceWithIncome: balance + incomeTotal,
      spendableWithIncome: balance + incomeTotal - reserved - pending,
      // 日历格子只显示当天净额：预计入账与预计支出、预留到期释放一样计一个方向
      // （收入为正、支出为负），格子按净额方向整格变色。注意它只是当天的"gross 变动"，
      // 不是可用余额：没到账的收入不进 balance / spendable。
      net: releasedAmount + incomeTotal - scheduledOut,
    };
  });
}

export function demoCalendar(): CashCalendarData {
  const today = "2026-11-29";
  return {
    today,
    accounts: [{ id: "demo", name: "示例账户", available: "4640" }],
    reservations: [{ id: "travel", account: "demo", name: "交通备用金", amount: "200", until: "2026-12-03" }],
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
