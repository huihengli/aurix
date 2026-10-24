// 阶段条（docs/前端设计.md §7.3、docs/前端UIUX设计方案.md §5.5）。
// 阶段事件（SSE，缺口 #1）尚未提供：处理中每秒问一次运行时"是否有确认在等你"
// （GET /sessions/{id}/state，只有类型），只有真的在等确认时才显示确认阶段与「待你确认」入口。
// 入口只打开弹窗，不带金额、对方、nonce——那些内容只有执行器的确认框里才有。
import { AnimatePresence, motion } from "motion/react";
import { useEffect, useState } from "react";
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
  const [pulseKey, setPulseKey] = useState(0);

  useEffect(() => {
    if (!active) return;
    const t = setInterval(() => void pollPending(), POLL_MS);
    return () => clearInterval(t);
  }, [active, pollPending]);

  // 状态切换时给当前节点一次短促光晕
  const stageSig = pending ? `${pending.awaiting}-${pending.confirmed}` : "";
  useEffect(() => {
    if (stageSig) setPulseKey((k) => k + 1);
  }, [stageSig]);

  if (!pending) return null;
  const { awaiting, confirmed } = pending;

  const stages: Stage[] = [
    { key: "sent", label: "已发送", state: "done" },
    { key: "work", label: "理解与规划 · 校验", state: confirmed ? "done" : "active" },
  ];
  if (confirmed) {
    stages.push({ key: "wait", label: "等待你确认", state: awaiting ? "active" : "done" });
    stages.push({ key: "exec", label: "执行", state: awaiting ? "todo" : "active" });
  }
  stages.push({ key: "done", label: "完成", state: "todo" });

  return (
    <motion.div initial={{ opacity: 0, y: 6 }} animate={{ opacity: 1, y: 0 }} transition={spring.soft} className="space-y-2.5">
      <div className="flex items-center gap-2 text-[12px] text-ink-3">
        {stages.map((s, i) => {
          const isActive = s.state === "active";
          const isWait = s.key === "wait";
          return (
            <motion.div key={s.key} layout transition={spring.soft} className="flex items-center gap-2">
              {i > 0 && (
                <span
                  className={`h-px w-6 transition-colors duration-300 ${
                    s.state === "todo" ? "bg-line-strong" : isWait ? "bg-yellow/50" : "bg-brand/40"
                  }`}
                />
              )}
              <span
                className={`flex items-center gap-1.5 ${
                  isActive ? (isWait ? "text-yellow" : "text-brand-ink") : s.state === "done" ? "text-ink-2" : ""
                }`}
              >
                <span
                  key={isActive ? `active-${pulseKey}` : s.key}
                  className={`size-2 rounded-full ${
                    isActive
                      ? `aurix-breathe ${isWait ? "bg-yellow" : "bg-brand aurix-pulse"}`
                      : s.state === "done"
                        ? "bg-ink-3"
                        : "border border-line-strong"
                  }`}
                />
                {s.label}
              </span>
            </motion.div>
          );
        })}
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
              className="aurix-glow-host shrink-0 rounded-lg bg-ink px-3.5 py-2 text-[13px] font-medium text-white hover:bg-ink/85"
            >
              打开确认弹窗
            </button>
          </motion.div>
        )}
      </AnimatePresence>
    </motion.div>
  );
}
