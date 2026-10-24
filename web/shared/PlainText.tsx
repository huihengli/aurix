// 纯文本渲染（docs/前端设计.md §5.1、§7.2）。不用 innerHTML、不解析通用 Markdown、链接不可点。
// animate 时按语义块依次淡入（透明度 + 轻微模糊散开）：尾号标签、加粗、金额都是块，
// 按原文顺序出现。文字已完整在 DOM 里，动画只是呈现，可随时跳过。
import { useMemo } from "react";
import { blocks, units, type Piece, type Unit } from "./text";

const UNIT_MS = 380; // 单块淡入时长（与 tokens.css 的 .aurix-unit 一致）
const STEP_MAX_MS = 55; // 块与块的最大间隔：短回复也不显得急
const STEP_MIN_MS = 10;
const TOTAL_MAX_MS = 1600; // 再长的回复也在这个时间内呈现完

function stepFor(n: number): number {
  return Math.max(STEP_MIN_MS, Math.min(STEP_MAX_MS, (TOTAL_MAX_MS - UNIT_MS) / Math.max(1, n)));
}

function PieceView({ p }: { p: Piece }) {
  if (p.t === "ref")
    return (
      <span
        className="mx-0.5 inline-flex items-center rounded-md bg-sunken px-1.5 py-px align-baseline font-mono text-[0.8em] text-ink-2"
        title="引用编号（号码不在聊天页显示）"
      >
        引用
      </span>
    );
  if (p.t === "tail")
    return (
      <span className="mx-0.5 inline-flex items-center gap-1 rounded-md border border-line bg-surface px-1.5 py-px align-baseline text-[0.85em] text-ink-2">
        <span className="text-ink-3">尾号</span>
        <span className="font-mono tabular-nums">{p.v}</span>
      </span>
    );
  if (p.fmt === "strong") return <strong className="font-semibold">{p.v}</strong>;
  if (p.fmt === "code") return <code className="rounded bg-sunken px-1 py-px font-mono text-[0.9em]">{p.v}</code>;
  return <>{p.v}</>;
}

function UnitView({ u, delay }: { u: Unit; delay: number | null }) {
  const body = u.map((p, i) => <PieceView key={i} p={p} />);
  if (delay === null) return <>{body}</>;
  return (
    <span className="aurix-unit" style={{ animationDelay: `${delay}ms` }}>
      {body}
    </span>
  );
}

export function PlainText({ text, animate = false }: { text: string; animate?: boolean }) {
  const laid = useMemo(() => {
    const bs = blocks(text).map((b) => (b.t === "gap" ? b : { ...b, us: units(b.inl) }));
    const n = bs.reduce((k, b) => k + ("us" in b ? b.us.length : 0), 0);
    return { bs, step: stepFor(n) };
  }, [text]);

  let i = 0;
  const delay = () => (animate ? Math.round(i++ * laid.step) : null);
  // 下一块的延迟（不占位）：列表序号与本行第一块一起淡入，不先于文字出现
  const peek = () => (animate ? Math.round(i * laid.step) : null);
  const line = (us: Unit[]) => us.map((u, j) => <UnitView key={j} u={u} delay={delay()} />);

  return (
    <div className="space-y-1.5 leading-relaxed break-words">
      {laid.bs.map((b, k) => {
        if (b.t === "gap" || !("us" in b)) return <div key={k} className="h-1" />;
        if (b.t === "li") {
          const d = peek();
          return (
            <div key={k} className="flex gap-2 pl-1">
              <span
                className={`shrink-0 text-ink-3 tabular-nums ${d === null ? "" : "aurix-unit"}`}
                style={d === null ? undefined : { animationDelay: `${d}ms` }}
              >
                {b.mark}
              </span>
              <span className="whitespace-pre-wrap">{line(b.us)}</span>
            </div>
          );
        }
        if (b.t === "h")
          return (
            <p key={k} className="m-0 pt-1 font-semibold whitespace-pre-wrap">
              {line(b.us)}
            </p>
          );
        return (
          <p key={k} className="m-0 whitespace-pre-wrap">
            {line(b.us)}
          </p>
        );
      })}
    </div>
  );
}

/** 动画的总时长（毫秒），用于决定何时撤掉"跳过"按钮、标记已呈现。 */
export function animationSpan(text: string): number {
  const n = blocks(text).reduce((k, b) => k + (b.t === "gap" ? 0 : units(b.inl).length), 0);
  return Math.round((n - 1) * stepFor(n)) + UNIT_MS;
}
