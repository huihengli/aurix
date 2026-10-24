// 阶段条（docs/前端设计.md §7.3）。
// 阶段事件（SSE，缺口 #1）尚未提供：处理中每秒问一次运行时"是否有确认在等你"
// （GET /sessions/{id}/state，只有类型），只有真的在等确认时才显示确认阶段与「待你确认」入口。
// 入口只打开弹窗，不带金额、对方、nonce——那些内容只有执行器的确认框里才有。
import { AnimatePresence, motion } from "motion/react";
import { useEffect } from "react";
import { duration } from "@shared/format";
import { spring } from "@shared/motion";
import { useChat } from "../store";
import { useNow } from "../useNow";

const POLL_MS = 1000;

type Stage = { key: string; label: string; state: "done" | "active" | "todo" };

export function StageBar() {
  const pending = useChat((s) => s.pending);
  const pollPending = useChat((s) => s.pollPending);
  const openConfirmModal = useChat((s) => s.openConfirmModal);
  const now = useNow(500);
  const active = !!pending;

  useEffect(() => {
    if (!active) return;
    const t = setInterval(() => void pollPending(), POLL_MS);
    return () => clearInterval(t);
  }, [active, pollPending]);

  if (!pending) return null;
  const { awaiting, confirmed } = pending;

  const stages: Stage[] = [
    { key: "sent", label: "已发送", state: "done" },
    { key: "work", label: "理解与规划 · 校验", state: confirmed ? "done" : "active" },
  ];
  // 确认阶段只在本轮真的等过确认时出现
  if (confirmed) {
    stages.push({ key: "wait", label: "等待你确认", state: awaiting ? "active" : "done" });
    stages.push({ key: "exec", label: "执行", state: awaiting ? "todo" : "active" });
  }
  stages.push({ key: "done", label: "完成", state: "todo" });

  return (
    <motion.div initial={{ opacity: 0, y: 6 }} animate={{ opacity: 1, y: 0 }} transition={spring.soft} className="space-y-2.5">
      <div className="flex items-center gap-2 text-[12px] text-ink-3">
        {stages.map((s, i) => (
          <motion.div key={s.key} layout transition={spring.soft} className="flex items-center gap-2">
            {i > 0 && <span className="h-px w-6 bg-line-strong" />}
            <span
              className={`flex items-center gap-1.5 ${
                s.state === "active" ? (s.key === "wait" ? "text-yellow" : "text-brand-ink") : s.state === "done" ? "text-ink-2" : ""
              }`}
            >
              <span
                className={`size-2 rounded-full ${
                  s.state === "active"
                    ? `aurix-breathe ${s.key === "wait" ? "bg-yellow" : "bg-brand"}`
                    : s.state === "done"
                      ? "bg-ink-3"
                      : "border border-line-strong"
                }`}
              />
              {s.label}
            </span>
          </motion.div>
        ))}
        <span className="ml-2 font-mono tabular-nums">{duration((now - pending.startedAt) / 1000)}</span>
      </div>

      <AnimatePresence>
        {awaiting && (
          <motion.div
            key="confirm-hint"
            initial={{ opacity: 0, scale: 0.98 }}
            animate={{ opacity: 1, scale: 1 }}
            exit={{ opacity: 0, scale: 0.98 }}
            transition={spring.soft}
            className="flex items-center gap-4 rounded-card border border-yellow/30 bg-yellow-soft/60 px-4 py-3"
          >
            <div className="grid size-9 shrink-0 place-items-center rounded-full bg-yellow/15 text-yellow">!</div>
            <div className="flex-1 text-[13px] leading-relaxed text-ink-2">
              <div className="font-medium text-ink">有一个操作在等你确认</div>
              请在确认弹窗里核对并确认或拒绝；聊天里没有确认按钮，也收不到验证码。
            </div>
            <button
              type="button"
              onClick={() => openConfirmModal("dialog")}
              className="shrink-0 rounded-lg bg-ink px-3.5 py-2 text-[13px] font-medium text-white hover:bg-ink/85"
            >
              打开确认弹窗
            </button>
          </motion.div>
        )}
      </AnimatePresence>
    </motion.div>
  );
}
