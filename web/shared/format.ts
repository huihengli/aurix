// 纯展示用的格式化：不做网络请求，不处理凭据。

/** 澜台金额字符串（最多两位小数）→ "1,234.50"。读不懂就原样返回，不猜。 */
export function money(value: string | null | undefined): string {
  if (value == null) return "—";
  if (!/^-?\d+(\.\d{1,2})?$/.test(value)) return value;
  const [int, frac = ""] = value.replace("-", "").split(".");
  const grouped = (int ?? "0").replace(/\B(?=(\d{3})+(?!\d))/g, ",");
  return `${value.startsWith("-") ? "-" : ""}${grouped}.${frac.padEnd(2, "0")}`;
}

/** 金额字符串 → 分（整数），用于比例计算；不用浮点表示金额本身。 */
export function cents(value: string | null | undefined): number {
  if (value == null || !/^-?\d+(\.\d{1,2})?$/.test(value)) return 0;
  const neg = value.startsWith("-");
  const [int, frac = ""] = value.replace("-", "").split(".");
  const n = Number(int) * 100 + Number(frac.padEnd(2, "0"));
  return neg ? -n : n;
}

/** ISO 时间（带银行时区偏移）→ 按银行时区显示的 "MM-DD HH:mm:ss"，不换成浏览器时区。 */
export function bankClock(iso: string | null | undefined, withDate = true): string {
  if (!iso) return "—";
  const m = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})/.exec(iso);
  if (!m) return iso;
  return withDate ? `${m[2]}-${m[3]} ${m[4]}:${m[5]}:${m[6]}` : `${m[4]}:${m[5]}:${m[6]}`;
}

export function duration(seconds: number): string {
  const s = Math.max(0, Math.floor(seconds));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const r = s % 60;
  if (h > 0) return `${h} 小时 ${m} 分`;
  if (m > 0) return `${m}:${String(r).padStart(2, "0")}`;
  return `${r} 秒`;
}

export function shortHash(h: string | null | undefined, n = 12): string {
  if (!h) return "—";
  return h.length > n ? `${h.slice(0, n)}…` : h;
}
