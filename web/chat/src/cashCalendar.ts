export type Bill = { id: string; account: string; date: string; amount: string; name: string; source: string };
export type CashCalendarData = {
  today: string;
  accounts: { id: string; name: string; available: string }[];
  bills: Bill[];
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

export function purchaseAmount(text: string): number {
  const input = text.trim();
  if (/^\d+(?:\.\d{1,2})?$/.test(input)) return cents(input);
  const matches = [...input.matchAll(/(\d+(?:\.\d{1,2})?)\s*元/g)];
  const [match] = matches;
  if (matches.length !== 1 || !match?.[1] || /[\d.,，+\-−]/.test(input[(match.index ?? 0) - 1] ?? "")) return NaN;
  return cents(match[1]);
}

export function forecast(data: CashCalendarData, account: string, purchase?: { date: string; amount: number }) {
  const opening = data.accounts.find((a) => a.id === account);
  let balance = opening ? cents(opening.available) : NaN;
  return Array.from({ length: 30 }, (_, offset) => {
    const date = addDays(data.today, offset);
    if (purchase?.date === date) balance -= purchase.amount;
    const bills = data.bills.filter((b) => b.account === account && b.date === date);
    const amount = bills.reduce((total, bill) => total + cents(bill.amount), 0);
    const beforeBills = balance;
    balance -= amount;
    return { date, bills, beforeBills, balance };
  });
}

export function demoCalendar(): CashCalendarData {
  const today = "2026-11-29";
  return {
    today,
    accounts: [{ id: "demo", name: "示例账户", available: "4640" }],
    bills: [
      { id: "rent", date: "2026-12-01", name: "房租", amount: "3800" },
      { id: "card", date: "2026-12-03", name: "信用卡还款", amount: "1260" },
      { id: "subscription", date: "2026-12-05", name: "会员续费", amount: "68" },
    ].map((bill) => ({ ...bill, account: "demo", source: "示例支付安排" })),
  };
}
