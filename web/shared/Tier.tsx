// 风险分级色块：绿 = 自动执行，黄 = 需要你确认，红 = 需要强验证（验证码）。
export type Tier = "green" | "yellow" | "red";

export const TIER_LABEL: Record<Tier, string> = {
  green: "绿 · 自动执行",
  yellow: "黄 · 需你确认",
  red: "红 · 强验证",
};

const STYLE: Record<Tier, string> = {
  green: "bg-green-soft text-green",
  yellow: "bg-yellow-soft text-yellow",
  red: "bg-red-soft text-red",
};
const DOT: Record<Tier, string> = { green: "bg-green", yellow: "bg-yellow", red: "bg-red" };

export function isTier(v: unknown): v is Tier {
  return v === "green" || v === "yellow" || v === "red";
}

export function TierChip({ tier, short = false }: { tier: Tier; short?: boolean }) {
  return (
    <span
      className={`inline-flex items-center gap-1.5 rounded-chip px-2 py-0.5 text-xs font-medium transition-colors duration-300 ${STYLE[tier]}`}
    >
      <span className={`size-1.5 rounded-full ${DOT[tier]}`} />
      {short ? { green: "绿", yellow: "黄", red: "红" }[tier] : TIER_LABEL[tier]}
    </span>
  );
}

export function tierRank(t: Tier | null | undefined): number {
  return t === "red" ? 3 : t === "yellow" ? 2 : t === "green" ? 1 : 0;
}
