// 回复文本的切分规则（docs/前端设计.md §5.1、§7.2）。一律纯文本：只识别换行、简单列表、
// 小标题、表格（GitHub 风格的竖线表格）、**加粗**、`行内代码`，以及引用编号与尾号标签。这里只产出数据结构，渲染交给 React
// （不拼 HTML，不引入通用 Markdown 渲染器）。

export type Inline =
  | { t: "text"; v: string }
  | { t: "strong"; v: Inline[] }
  | { t: "code"; v: string }
  | { t: "ref"; v: string } // sec_* / ext_*：引用编号，不尝试还原
  | { t: "tail"; v: string }; // 尾号 1234 / ****1234，v 只存四位数字

export type Align = "left" | "center" | "right";

export type Block =
  | { t: "p"; inl: Inline[] }
  | { t: "h"; inl: Inline[] }
  | { t: "li"; inl: Inline[]; mark: string }
  | { t: "table"; head: Inline[][]; rows: Inline[][][]; align: Align[] }
  | { t: "gap" };

// 同一位置按顺序优先：掩码尾号（****1234）要先于 **加粗** 识别。
// 掩码只认三个及以上星号：我们自己渲染的掩码永远是四个（`refs/render.py` 的 `****1001`、
// `6217 **** **** 3457`），而加粗恰好是两个。原来写成 `\*{2,}`，于是 `**2026-11-30**` 里的开标记
// 被当成掩码，页面上凭空长出「尾号 2026」胶囊、收尾的 `**` 还漏进正文（审计 trc_ecb0c8ae42c81802：
// 回复写的是"都会在 **2026-11-30** 触发"，用户看到的是"尾号2026"）。加粗的年份、日期、四位整数
// 金额都走这条，所以只收窄星号个数，不动别的分支。
// 加粗分支也收严：开标记后面、收标记前面都不许再连着星号，否则 `**活期账户（****1001）**` 的
// 加粗会在掩码的前两个星号处提前收尾，把掩码劈成两半。收严后整段是一个加粗，里面的掩码照常出标签。
const INLINE =
  /(?<!\*)\*{3,}(\d{4})(?!\d)|\*\*(?!\*)(.+?)(?<!\*)\*\*(?!\*)|`([^`\n]+)`|\b((?:sec|ext)_[a-z]+_\d{1,4})\b|(尾号\s?\d{4})(?!\d)/g;

export function inlines(line: string, nested = false): Inline[] {
  const out: Inline[] = [];
  let last = 0;
  for (const m of line.matchAll(INLINE)) {
    const i = m.index ?? 0;
    if (m[2] !== undefined && nested) continue; // 加粗里不再套加粗
    if (i > last) out.push({ t: "text", v: line.slice(last, i) });
    if (m[1]) out.push({ t: "tail", v: m[1].replace(/\D/g, "") });
    else if (m[2] !== undefined) out.push({ t: "strong", v: inlines(m[2], true) });
    else if (m[3] !== undefined) out.push({ t: "code", v: m[3] });
    else if (m[4]) out.push({ t: "ref", v: m[4] });
    else out.push({ t: "tail", v: (m[5] ?? "").replace(/\D/g, "") });
    last = i + m[0].length;
  }
  if (last < line.length) out.push({ t: "text", v: line.slice(last) });
  return out;
}

// 符号列表要求空格（"-1500 元"是负数、不是列表项）；数字序号不要求：大模型常写成
// "1.活期账户（尾号1001）"，缺空格时整行退化成段落，序号和正文混在一起、没有缩进对齐
// （实测选项列表）。小数与日期不误判：序号后面紧跟数字就不算（"1.5 元""2026.05.01"）。
// 同一个意思有几种写法（"1." "1、" "1）" "（1）" "①"），都当列表项：序号统一显示成 "1."，
// 与原来的"1、→1."一致。
const BULLET = /^\s*[-•·*]\s+/;
const NUMBERED = /^\s*(?:(\d{1,2})[.、)）]|[（(]\s*(\d{1,2})\s*[)）])(?!\d)\s*/;
const CIRCLED = /^\s*([①②③④⑤⑥⑦⑧⑨⑩])\s*/;
const HEADING = /^\s*#{1,4}\s+/;
const RULE = /^\s*([-*_])\1{2,}\s*$/;

// 表头下的分隔行：| --- | :---: | ---: |（首尾竖线可省）
const TABLE_SEP = /^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*$/;
const MAX_TABLE_COLS = 12;
// 系统注记：后端已经在回复出口去掉（`compose/markers.py`），这里兜住旧历史与任何漏网的一行。
// 整行被〔〕【】包住、内容提到"选项""系统记录"的，或者单独占一行的注记原句，都不显示——
// 它不给用户提供任何信息，只是让气泡看起来像没渲染干净。去掉这一行，其它内容一个字不动。
const MARKER = /^\s*[〔\[【][^〔〕\[\]【】\n]{0,40}(?:选项|系统记录)[^〔〕\[\]【】\n]{0,40}[〕\]】]\s*$/;
const MARKER_LINE = /^\s*给用户的选项[，,、]?\s*用户可以回复编号\s*$/;
// 没写对齐方式时，整列都是金额 / 数字的右对齐，便于对位比较
const NUMERIC = /^[-+]?[¥￥]?\d[\d,]*(\.\d+)?\s?(元|块|笔|次|%|％)?$/;

/** 一行表格切成单元格：去掉首尾竖线；`\|` 是单元格里的竖线本身。 */
export function cells(row: string): string[] {
  const body = row.trim().replace(/^\|/, "").replace(/(?<!\\)\|$/, "");
  return body.split(/(?<!\\)\|/).map((c) => c.trim().replace(/\\\|/g, "|"));
}

function alignOf(sep: string): Align {
  const c = sep.trim();
  if (c.startsWith(":") && c.endsWith(":")) return "center";
  return c.endsWith(":") ? "right" : "left";
}

/** lines[i] 是表头、lines[i+1] 是分隔行时解析出表格，返回表格与下一行的下标；否则 null。 */
function table(lines: string[], i: number): [Block, number] | null {
  const raw = lines[i] ?? "";
  const sep = lines[i + 1];
  if (!raw.includes("|") || sep === undefined || !TABLE_SEP.test(sep)) return null;
  const head = cells(raw);
  const seps = cells(sep);
  if (head.length < 2 || head.length > MAX_TABLE_COLS || seps.length !== head.length) return null;
  const body: string[][] = [];
  let j = i + 2;
  for (; j < lines.length; j++) {
    const line = lines[j] ?? "";
    if (!line.trim() || !line.includes("|")) break;
    // 单元格数与表头对齐：少的补空，多的并入最后一格，不丢内容
    const c = cells(line);
    if (c.length > head.length) c.splice(head.length - 1, c.length, c.slice(head.length - 1).join(" | "));
    while (c.length < head.length) c.push("");
    body.push(c);
  }
  const explicit = sep.includes(":");
  const align = seps.map((x, k): Align => {
    if (explicit) return alignOf(x);
    const col = body.map((r) => r[k] ?? "").filter(Boolean);
    return col.length > 0 && col.every((v) => NUMERIC.test(v)) ? "right" : "left";
  });
  const block: Block = {
    t: "table",
    head: head.map((c) => inlines(c)),
    rows: body.map((r) => r.map((c) => inlines(c))),
    align,
  };
  return [block, j];
}

export function blocks(text: string): Block[] {
  const out: Block[] = [];
  const gap = () => {
    if (out.length && out[out.length - 1]?.t !== "gap") out.push({ t: "gap" });
  };
  const lines = text.replace(/\r\n?/g, "\n").split("\n");
  for (let i = 0; i < lines.length; i++) {
    const tb = table(lines, i);
    if (tb) {
      out.push(tb[0]);
      i = tb[1] - 1;
      continue;
    }
    const raw = lines[i] ?? "";
    if (MARKER.test(raw) || MARKER_LINE.test(raw)) continue; // 系统注记不显示，也不留空行
    if (!raw.trim() || RULE.test(raw)) {
      gap();
      continue;
    }
    const h = HEADING.exec(raw);
    if (h) {
      out.push({ t: "h", inl: inlines(raw.slice(h[0].length)) });
      continue;
    }
    const numbered = NUMBERED.exec(raw);
    const circled = numbered ? null : CIRCLED.exec(raw);
    const hit = numbered ?? circled ?? BULLET.exec(raw);
    if (hit) {
      const mark = numbered
        ? `${numbered[1] ?? numbered[2] ?? ""}.`
        : circled
          ? (circled[1] ?? "")
          : "•";
      out.push({ t: "li", mark, inl: inlines(raw.slice(hit[0].length)) });
    } else out.push({ t: "p", inl: inlines(raw) });
  }
  while (out[out.length - 1]?.t === "gap") out.pop();
  return out;
}

// ---------------- 语义分块（淡入动画的最小单位） ----------------
//
// Claude 式的淡入是"一块一块"出现：块要有意义，不能把"1,500.00 元"拆成两半，也不能让尾号标签
// 抢在前面的字之前出现。规则：
// - 金额连同单位、日期、时间、英文词、行内代码、尾号 / 引用标签各自成一块；
// - 加粗整体成一块（太长时按下面的中文规则在内部再分）；
// - 中文按词切分（Intl.Segmenter），相邻的词合并到约 4 个字一块（"活期账户""可用余额"），
//   不留单字；不超过两个字的引导词并入后面的语义块（"转 1500.00 元"）；
// - 标点与空白跟在前一块后面，开括号、引号跟着后一块。

export type Fmt = "plain" | "strong" | "code";
export type Piece = { t: "text"; v: string; fmt: Fmt } | { t: "ref"; v: string } | { t: "tail"; v: string };
export type Unit = Piece[];

const UNIT_CHARS = 4; // 中文块的目标字数
const UNIT_MAX_CHARS = 6; // 为了不留单字最多延长到的字数
const LEAD_MAX_CHARS = 2; // 不超过这个字数的引导词并入后面的语义块
const STRONG_WHOLE_MAX = 12;

type AtomKind = "sem" | "word" | "punct" | "open" | "space";
type Atom = { kind: AtomKind; v: string };

const ATOM = new RegExp(
  [
    String.raw`(\d{4}[-/年]\d{1,2}[-/月]\d{1,2}日?)`, // 日期
    String.raw`(\d{1,2}:\d{2}(?::\d{2})?)`, // 时间
    // 金额 / 数量，连同单位
    String.raw`([-+]?\d[\d,]*(?:\.\d+)?\s?(?:元|块钱|块|万元|万|笔|次|天|个|张|月|年|日|号|期|份|小时|分钟|秒|%|％)?)`,
    String.raw`([A-Za-z][A-Za-z0-9_.'’-]*)`, // 英文词
    String.raw`(\s+)`,
    String.raw`([（(“"‘'《【\[])`, // 开括号、开引号：跟着后一块
    String.raw`([，。！？；：、,.!?;:）)”’》】\]—…·~～/|])`, // 其余标点：跟着前一块
    String.raw`([^\s\dA-Za-z，。！？；：、,.!?;:（()）“”"‘’'《》【】\[\]—…·~～/|]+)`, // 中文等
  ].join("|"),
  "gu",
);

let segmenter: Intl.Segmenter | null | undefined;
function words(run: string): string[] {
  if (segmenter === undefined) {
    try {
      segmenter = new Intl.Segmenter("zh", { granularity: "word" });
    } catch {
      segmenter = null;
    }
  }
  if (!segmenter) return run.match(/.{1,2}/gsu) ?? [run];
  return Array.from(segmenter.segment(run), (s) => s.segment);
}

function atoms(s: string): Atom[] {
  const out: Atom[] = [];
  for (const m of s.matchAll(ATOM)) {
    if (m[1] || m[2] || m[3] || m[4]) out.push({ kind: "sem", v: m[0] });
    else if (m[5]) out.push({ kind: "space", v: m[0] });
    else if (m[6]) out.push({ kind: "open", v: m[0] });
    else if (m[7]) out.push({ kind: "punct", v: m[0] });
    else for (const w of words(m[0])) out.push({ kind: "word", v: w });
  }
  return out;
}

function strongPieces(xs: Inline[]): Piece[] {
  return xs.flatMap((y): Piece[] => {
    if (y.t === "text") return [{ t: "text", v: y.v, fmt: "strong" }];
    if (y.t === "code") return [{ t: "text", v: y.v, fmt: "code" }];
    if (y.t === "strong") return strongPieces(y.v);
    return [y];
  });
}

function charCount(s: string): number {
  return Array.from(s.replace(/\s/g, "")).length;
}

/** 把一行的行内元素切成语义块。拼回去与原文的文字逐字相同。 */
export function units(inl: Inline[]): Unit[] {
  const out: Unit[] = [];
  let cur: Unit = [];
  let curChars = 0;
  let curHasWord = false;

  const flush = () => {
    if (cur.length) out.push(cur);
    cur = [];
    curChars = 0;
    curHasWord = false;
  };
  const push = (p: Piece) => {
    const prev = cur[cur.length - 1];
    if (p.t === "text" && prev?.t === "text" && prev.fmt === p.fmt) cur[cur.length - 1] = { ...prev, v: prev.v + p.v };
    else cur.push(p);
  };
  // 标点、空白：挂在前一块末尾（当前块为空时挂到上一块）
  const trail = (v: string, fmt: Fmt) => {
    if (cur.length) return push({ t: "text", v, fmt });
    const last = out[out.length - 1];
    if (!last) return push({ t: "text", v, fmt });
    const tail = last[last.length - 1];
    if (tail?.t === "text" && tail.fmt === fmt) last[last.length - 1] = { ...tail, v: tail.v + v };
    else last.push({ t: "text", v, fmt });
  };
  const own = (pieces: Unit) => {
    // 开括号、引号，或不超过两个字的引导词（"给""转""超过""预计"）并到语义块前面：
    // "转 1500.00 元""给 李四"作为一块出现，不单独闪一下
    if (curChars > LEAD_MAX_CHARS) flush();
    for (const p of pieces) push(p);
    flush();
  };
  const text = (s: string, fmt: Fmt) => {
    const as = atoms(s);
    for (const [i, a] of as.entries()) {
      if (a.kind === "space" || a.kind === "punct") {
        trail(a.v, fmt);
        if (a.kind === "punct") flush();
      } else if (a.kind === "open") {
        if (curHasWord) flush();
        push({ t: "text", v: a.v, fmt });
      } else if (a.kind === "sem") {
        own([{ t: "text", v: a.v, fmt }]);
      } else {
        push({ t: "text", v: a.v, fmt });
        curHasWord = true;
        curChars += charCount(a.v);
        // 够长了就断开，但不留单个字给下一块（"需要验证码"不拆成"需要验证 | 码"）
        const next = as[i + 1];
        const orphan = next?.kind === "word" && charCount(next.v) === 1 && curChars < UNIT_MAX_CHARS;
        if (curChars >= UNIT_CHARS && !orphan) flush();
      }
    }
  };

  for (const x of inl) {
    if (x.t === "text") text(x.v, "plain");
    else if (x.t === "code") own([{ t: "text", v: x.v, fmt: "code" }]);
    else if (x.t === "ref" || x.t === "tail") own([x]);
    else {
      // 加粗：短的整体成一块，长的在内部按同样的规则再分
      const len = x.v.reduce((n, y) => n + (y.t === "text" || y.t === "code" ? charCount(y.v) : 4), 0);
      if (len <= STRONG_WHOLE_MAX) {
        own(strongPieces(x.v));
        continue;
      }
      flush();
      for (const y of x.v) {
        if (y.t === "text") text(y.v, "strong");
        else own(strongPieces([y]));
      }
      flush();
    }
  }
  flush();
  return out.filter((u) => u.some((p) => p.t !== "text" || p.v.length > 0));
}
