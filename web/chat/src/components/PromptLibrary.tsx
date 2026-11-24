// 预设提示词弹框（docs/前端UIUX优化方案v2.md §4.1）：左侧场景分类，右侧该场景的全部预设。
// 首屏的「更多」和底部输入框的「场景」都打开它。点一条只填进输入框，不发送。
import { motion } from "motion/react";
import { type KeyboardEvent, useEffect, useId, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { Icon } from "@shared/Icon";
import { ease, enter } from "@shared/motion";
import { TierChip } from "@shared/Tier";
import { allPrompts, SCENARIOS } from "../scenarios";

export function PromptLibrary({
  initial,
  onPick,
  onClose,
}: {
  initial?: string | undefined;
  onPick: (text: string) => void;
  onClose: () => void;
}) {
  const [active, setActive] = useState(() => Math.max(0, SCENARIOS.findIndex((s) => s.id === initial)));
  const base = useId();
  const box = useRef<HTMLDivElement>(null);
  const tabs = useRef<(HTMLButtonElement | null)[]>([]);
  const scene = SCENARIOS[active]!;

  useEffect(() => {
    tabs.current[active]?.focus();
    // 只在打开时把焦点放到当前分类上；之后由键盘与点击自己移动
  }, []);

  const onTabKey = (e: KeyboardEvent) => {
    const n = SCENARIOS.length;
    let next: number | undefined;
    if (e.key === "ArrowDown") next = (active + 1) % n;
    else if (e.key === "ArrowUp") next = (active - 1 + n) % n;
    else if (e.key === "Home") next = 0;
    else if (e.key === "End") next = n - 1;
    if (next === undefined) return;
    e.preventDefault();
    setActive(next);
    tabs.current[next]?.focus();
  };

  /** Esc 关闭；Tab 在弹框内循环，焦点不跑到遮罩后面的页面上 */
  const onBoxKey = (e: KeyboardEvent) => {
    if (e.key === "Escape") {
      e.stopPropagation();
      onClose();
      return;
    }
    if (e.key !== "Tab") return;
    const items = [...(box.current?.querySelectorAll<HTMLElement>("button") ?? [])].filter((b) => b.tabIndex >= 0);
    const first = items[0];
    const last = items[items.length - 1];
    if (e.shiftKey && document.activeElement === first) {
      e.preventDefault();
      last?.focus();
    } else if (!e.shiftKey && document.activeElement === last) {
      e.preventDefault();
      first?.focus();
    }
  };

  return createPortal(
    <motion.div
      className="fixed inset-0 z-40 flex items-center justify-center bg-ink/25 p-4"
      initial={{ opacity: 0 }}
      animate={{ opacity: 1 }}
      exit={{ opacity: 0 }}
      transition={{ duration: 0.16, ease: ease.out }}
      onMouseDown={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <motion.div
        ref={box}
        role="dialog"
        aria-modal="true"
        aria-label="预设提示词"
        onKeyDown={onBoxKey}
        initial={{ opacity: 0, y: 10, scale: 0.985 }}
        animate={{ opacity: 1, y: 0, scale: 1 }}
        exit={{ opacity: 0, y: 8, scale: 0.985 }}
        transition={enter.rise}
        className="flex h-[min(480px,calc(100vh-32px))] w-[760px] max-w-full overflow-hidden rounded-[18px] border border-line bg-surface shadow-pop"
      >
        <nav className="flex w-[196px] shrink-0 flex-col bg-sunken p-3">
          <div className="px-2 pt-1 pb-2.5 text-[15px] font-semibold text-ink">你可以这样说</div>
          <div
            role="tablist"
            aria-label="场景分类"
            aria-orientation="vertical"
            onKeyDown={onTabKey}
            className="scrollbar-none min-h-0 flex-1 space-y-0.5 overflow-y-auto"
          >
            {SCENARIOS.map((s, i) => (
              <button
                key={s.id}
                ref={(el) => {
                  tabs.current[i] = el;
                }}
                type="button"
                role="tab"
                id={`${base}-t${i}`}
                aria-selected={i === active}
                aria-controls={`${base}-p`}
                tabIndex={i === active ? 0 : -1}
                onClick={() => setActive(i)}
                className={`flex h-9 w-full items-center gap-2.5 rounded-[10px] px-2.5 text-left text-[13.5px] transition-colors ${
                  i === active ? "bg-surface font-medium text-ink shadow-card" : "text-ink-2 hover:bg-hover hover:text-ink"
                }`}
              >
                <Icon name={s.icon} size={16} />
                {s.title}
              </button>
            ))}
          </div>
        </nav>

        <div
          role="tabpanel"
          id={`${base}-p`}
          aria-labelledby={`${base}-t${active}`}
          className="flex min-w-0 flex-1 flex-col"
        >
          <header className="flex shrink-0 items-start gap-3 px-5 pt-4 pb-3">
            <div className="min-w-0 flex-1">
              <div className="flex items-center gap-2">
                <span className="text-[15px] font-semibold text-ink">{scene.title}</span>
                <span title="该场景最高风险级别">
                  <TierChip tier={scene.maxTier} short />
                </span>
              </div>
              <div className="mt-0.5 text-[12.5px] text-ink-3">{scene.hint}</div>
            </div>
            <button
              type="button"
              onClick={onClose}
              aria-label="关闭"
              className="-mt-1 -mr-1.5 grid size-8 shrink-0 place-items-center rounded-lg text-ink-3 hover:bg-hover hover:text-ink"
            >
              <Icon name="x" size={16} strokeWidth={1.75} />
            </button>
          </header>
          {/* key：换分类时列表回到顶部 */}
          <div key={scene.id} className="min-h-0 flex-1 overflow-y-auto px-5 pb-4">
            <div className="grid grid-cols-2 gap-2">
              {allPrompts(scene).map((p) => (
                <button
                  key={p}
                  type="button"
                  onClick={() => onPick(p)}
                  className="min-h-[60px] rounded-xl border border-line px-3.5 py-2.5 text-left text-[13.5px] leading-snug text-ink-2 transition-colors hover:border-line-strong hover:bg-hover hover:text-ink"
                >
                  {p}
                </button>
              ))}
            </div>
          </div>
          <footer className="shrink-0 border-t border-line px-5 py-2.5 text-[12px] text-ink-3">
            点一条只会填进输入框，你可以改完再发送
          </footer>
        </div>
      </motion.div>
    </motion.div>,
    document.body,
  );
}
