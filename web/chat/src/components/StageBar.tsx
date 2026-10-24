// 阶段条（docs/前端设计.md §7.3）。
// 运行时的阶段事件（SSE，缺口 #1）尚未提供：现在只区分"已发送 / 处理中 / 可能在等你确认"，
// 不假装知道后端走到了哪一步。等确认的提示只给链接，不带金额、对方、nonce。
import { motion } from "motion/react";
import { spring } from "@shared/motion";
import { duration } from "@shared/format";
import { EXECUTOR_URL } from "../api";
import { useChat } from "../store";
import { useNow } from "../useNow";

const CONFIRM_HINT_AFTER_MS = 4000;

export function StageBar() {
  const pending = useChat((s) => s.pending);
  const now = useNow(500);
  if (!pending) return null;
  const elapsed = now - pending.startedAt;
  const maybeConfirm = elapsed > CONFIRM_HINT_AFTER_MS;

  const stages = [
    { key: "sent", label: "已发送", done: true },
    { key: "work", label: "理解与规划 · 校验", done: false, active: !maybeConfirm },
    { key: "wait", label: "确认 / 执行", done: false, active: maybeConfirm },
    { key: "done", label: "完成", done: false },
  ];

  return (
    <motion.div initial={{ opacity: 0, y: 6 }} animate={{ opacity: 1, y: 0 }} transition={spring.soft} className="space-y-2.5">
      <div className="flex items-center gap-2 text-[12px] text-ink-3">
        {stages.map((s, i) => (
          <div key={s.key} className="flex items-center gap-2">
            {i > 0 && <span className="h-px w-6 bg-line-strong" />}
            <span
              className={`flex items-center gap-1.5 ${s.active ? "text-brand-ink" : s.done ? "text-ink-2" : ""}`}
            >
              <span
                className={`size-2 rounded-full ${s.active ? "aurix-breathe bg-brand" : s.done ? "bg-ink-3" : "border border-line-strong"}`}
              />
              {s.label}
            </span>
          </div>
        ))}
        <span className="ml-2 font-mono tabular-nums">{duration(elapsed / 1000)}</span>
      </div>

      {maybeConfirm && (
        <motion.div
          initial={{ opacity: 0, scale: 0.98 }}
          animate={{ opacity: 1, scale: 1 }}
          transition={spring.soft}
          className="flex items-center gap-4 rounded-card border border-yellow/30 bg-yellow-soft/60 px-4 py-3"
        >
          <div className="grid size-9 shrink-0 place-items-center rounded-full bg-yellow/15 text-yellow">!</div>
          <div className="flex-1 text-[13px] leading-relaxed text-ink-2">
            <div className="font-medium text-ink">如果助手发起了需要你确认的操作</div>
            确认只能在独立的确认窗口里由你本人完成，聊天页里没有确认按钮。
          </div>
          <a
            href={EXECUTOR_URL}
            target="aurix-confirm"
            rel="noopener noreferrer"
            className="shrink-0 rounded-lg bg-ink px-3.5 py-2 text-[13px] font-medium text-white hover:bg-ink/85"
          >
            打开确认窗口
          </a>
        </motion.div>
      )}
    </motion.div>
  );
}
