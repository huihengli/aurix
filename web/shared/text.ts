// 回复文本的切分规则（docs/前端设计.md §5.1）：一律纯文本，只识别换行与简单列表；
// 引用编号与尾号识别成标签。这里只产出数据结构，渲染交给 React（不拼 HTML）。

export type Inline =
  | { t: "text"; v: string }
  | { t: "ref"; v: string } // sec_* / ext_*：引用编号，不尝试还原
  | { t: "tail"; v: string }; // 尾号 1234 / ****1234，v 只存四位数字

export type Block =
  | { t: "p"; inl: Inline[] }
  | { t: "li"; inl: Inline[]; mark: string }
  | { t: "gap" };

const INLINE = /\b((?:sec|ext)_[a-z]+_\d{1,4})\b|(尾号\s?\d{4})|(\*{2,}\d{4})/g;

export function inlines(line: string): Inline[] {
  const out: Inline[] = [];
  let last = 0;
  for (const m of line.matchAll(INLINE)) {
    const i = m.index ?? 0;
    if (i > last) out.push({ t: "text", v: line.slice(last, i) });
    if (m[1]) out.push({ t: "ref", v: m[1] });
    else out.push({ t: "tail", v: (m[2] ?? m[3] ?? "").replace(/\D/g, "") });
    last = i + m[0].length;
  }
  if (last < line.length) out.push({ t: "text", v: line.slice(last) });
  return out;
}

const LIST = /^\s*([-•·*]|\d{1,2}[.、)）])\s+/;

export function blocks(text: string): Block[] {
  const out: Block[] = [];
  for (const raw of text.replace(/\r\n?/g, "\n").split("\n")) {
    if (!raw.trim()) {
      if (out.length && out[out.length - 1]?.t !== "gap") out.push({ t: "gap" });
      continue;
    }
    const m = LIST.exec(raw);
    if (m) {
      const mark = /\d/.test(m[1] ?? "") ? (m[1] ?? "").replace(/[、)）]/, ".") : "•";
      out.push({ t: "li", mark, inl: inlines(raw.slice(m[0].length)) });
    } else out.push({ t: "p", inl: inlines(raw) });
  }
  while (out[out.length - 1]?.t === "gap") out.pop();
  return out;
}

/** 中文 2–4 字一块、英文按词切分，供淡入动画使用。拼回去与原文逐字相同。 */
export function chunks(s: string): string[] {
  const parts = s.match(/[A-Za-z0-9_.,%:/+-]+\s*|\s+|[^\sA-Za-z0-9_.,%:/+-]{1,3}/g);
  return parts ?? [s];
}
