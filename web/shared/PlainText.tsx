// 纯文本渲染（docs/前端设计.md §5.1、§7.2）。不用 innerHTML、不解析 Markdown、链接不可点。
// animate 时按 2–4 字分块淡入：文字已完整在 DOM 里，动画只是呈现，可随时跳过。
import { Fragment, useMemo } from "react";
import { blocks, chunks, type Inline } from "./text";

const MAX_TOTAL_MS = 1500;
const CHUNK_MS = 160;
const STEP_MS = 16;

function InlineView({ inl, next }: { inl: Inline[]; next: (() => number) | null }) {
  return (
    <>
      {inl.map((x, i) => {
        if (x.t === "ref")
          return (
            <span key={i} className="mx-0.5 inline-flex items-center rounded-md bg-sunken px-1.5 py-px font-mono text-[0.8em] text-ink-2" title="引用编号（号码不在聊天页显示）">
              引用
            </span>
          );
        if (x.t === "tail")
          return (
            <span key={i} className="mx-0.5 inline-flex items-center gap-1 rounded-md border border-line bg-surface px-1.5 py-px text-[0.85em] text-ink-2">
              <span className="text-ink-3">尾号</span>
              <span className="font-mono tabular-nums">{x.v}</span>
            </span>
          );
        if (!next) return <Fragment key={i}>{x.v}</Fragment>;
        return (
          <Fragment key={i}>
            {chunks(x.v).map((c, j) => (
              <span key={j} className="aurix-chunk" style={{ animationDelay: `${next()}ms` }}>
                {c}
              </span>
            ))}
          </Fragment>
        );
      })}
    </>
  );
}

export function PlainText({ text, animate = false }: { text: string; animate?: boolean }) {
  const bs = useMemo(() => blocks(text), [text]);
  const next = useMemo(() => {
    if (!animate) return null;
    const total = bs.reduce(
      (n, b) => n + (b.t === "gap" ? 0 : b.inl.reduce((k, x) => k + (x.t === "text" ? chunks(x.v).length : 0), 0)),
      0,
    );
    const step = Math.min(STEP_MS, (MAX_TOTAL_MS - CHUNK_MS) / Math.max(1, total));
    let i = 0;
    return () => Math.round(i++ * step);
  }, [bs, animate]);

  return (
    <div className="space-y-1.5 leading-relaxed break-words">
      {bs.map((b, i) => {
        if (b.t === "gap") return <div key={i} className="h-1" />;
        if (b.t === "li")
          return (
            <div key={i} className="flex gap-2 pl-1">
              <span className="shrink-0 text-ink-3 tabular-nums">{b.mark}</span>
              <span>
                <InlineView inl={b.inl} next={next} />
              </span>
            </div>
          );
        return (
          <p key={i} className="m-0 whitespace-pre-wrap">
            <InlineView inl={b.inl} next={next} />
          </p>
        );
      })}
    </div>
  );
}

/** 动画的总时长（毫秒），用于决定何时撤掉"跳过"按钮。 */
export function animationSpan(text: string): number {
  const n = blocks(text).reduce(
    (k, b) => k + (b.t === "gap" ? 0 : b.inl.reduce((m, x) => m + (x.t === "text" ? chunks(x.v).length : 0), 0)),
    0,
  );
  return Math.min(MAX_TOTAL_MS, n * STEP_MS + CHUNK_MS);
}
