// 左栏场景入口：磁贴带风险色点，点击只填输入框；hover 微抬升。
import { motion } from "motion/react";
import { useState } from "react";
import { Icon } from "@shared/Icon";
import { spring } from "@shared/motion";
import { TierChip } from "@shared/Tier";
import { SCENARIOS } from "../scenarios";
import { useChat } from "../store";

const ICON_TONE: Record<string, string> = {
  green: "bg-green-soft text-green",
  yellow: "bg-yellow-soft text-yellow",
  red: "bg-red-soft text-red",
};

export function Scenarios() {
  const setDraft = useChat((s) => s.setDraft);
  const [open, setOpen] = useState<string | null>("transfer");

  return (
    <aside className="flex h-full w-[264px] shrink-0 flex-col border-r border-line bg-surface">
      <div className="px-5 pt-5 pb-3">
        <div className="text-[13px] font-semibold tracking-[-0.01em] text-ink">场景入口</div>
        <div className="mt-0.5 text-xs text-ink-3">点一句话填进输入框，改一改再发</div>
      </div>
      <nav className="flex-1 space-y-1 overflow-y-auto px-3 pb-4">
        {SCENARIOS.map((sc) => {
          const active = open === sc.id;
          return (
            <div
              key={sc.id}
              className={`rounded-xl transition-colors ${active ? "bg-canvas shadow-card" : "hover:bg-canvas/60"}`}
            >
              <button
                type="button"
                onClick={() => setOpen(active ? null : sc.id)}
                className="flex w-full items-center gap-3 px-3 py-2.5 text-left"
                aria-expanded={active}
              >
                <span
                  className={`grid size-8 place-items-center rounded-lg ${
                    ICON_TONE[sc.maxTier] ?? "bg-brand-soft text-brand-ink"
                  }`}
                >
                  <Icon name={sc.icon} size={17} />
                </span>
                <span className="flex-1 text-sm font-medium">{sc.title}</span>
                <TierChip tier={sc.maxTier} short />
              </button>
              {active && (
                <motion.div
                  initial={{ opacity: 0, y: -4 }}
                  animate={{ opacity: 1, y: 0 }}
                  transition={spring.soft}
                  className="space-y-1.5 px-3 pb-3"
                >
                  <div className="text-[11px] leading-relaxed text-ink-3">
                    最高 {sc.maxTier === "red" ? "红色" : sc.maxTier === "yellow" ? "黄色" : "绿色"} · {sc.hint}
                  </div>
                  {sc.examples.map((ex) => (
                    <motion.button
                      key={ex}
                      type="button"
                      whileTap={{ scale: 0.98 }}
                      transition={spring.snappy}
                      onClick={() => setDraft(ex)}
                      className="aurix-glow-host block w-full rounded-lg border border-line bg-surface px-3 py-2 text-left text-[13px] text-ink-2 transition-colors hover:border-brand/40 hover:text-ink"
                    >
                      {ex}
                    </motion.button>
                  ))}
                </motion.div>
              )}
            </div>
          );
        })}
      </nav>
      <div className="border-t border-line px-5 py-3 text-[11px] leading-relaxed text-ink-3">
        银行侧页面（账户、限额、风险测评）请在澜台 App 中操作。
      </div>
    </aside>
  );
}
