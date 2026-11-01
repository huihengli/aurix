// 任务岛（澎湃「任务上岛」思路）：处理中 / 待确认 / 熔断时浮在输入框上方。
// 只带状态与固定提示，不带金额、对方、nonce（那些只在确认框里）。
import { AnimatePresence, motion } from "motion/react";
import { duration } from "@shared/format";
import { enter, spring } from "@shared/motion";
import { useChat } from "../store";
import { currentStep, stepText } from "../steps";
import { useNow } from "../useNow";

type IslandTone = {
  bar: string;
  chip: string;
  icon: string;
  action?: { label: string; onClick: () => void };
};

export function TaskIsland() {
  const pending = useChat((s) => s.pending);
  const locked = useChat((s) => s.locked);
  const openConfirmModal = useChat((s) => s.openConfirmModal);
  const now = useNow(500);

  const awaiting = !!pending?.awaiting;
  const working = !!pending && !pending.awaiting;
  const show = awaiting || working || locked;

  // 副标题跟随步骤条：让用户一眼看到"现在具体在干什么"，不再是一句固定的"校验中"
  const step = currentStep(pending?.progress);
  const workingSub = step ? stepText(step) : "正在读懂你的意思";

  let tone: IslandTone = {
    bar: "before:bg-brand",
    chip: "bg-brand-soft text-brand-ink",
    icon: "bg-brand/15 text-brand",
  };
  let title = "正在处理";
  let sub = workingSub;

  if (awaiting) {
    tone = {
      bar: "before:bg-yellow",
      chip: "bg-yellow-soft text-yellow",
      icon: "bg-yellow/15 text-yellow",
      action: { label: "打开确认", onClick: () => openConfirmModal("dialog") },
    };
    title = "等待你确认 · 银行操作";
    sub = `只有你本人可以确认或拒绝${pending ? ` · 剩余计时随确认框更新` : ""}`;
  } else if (locked) {
    tone = {
      bar: "before:bg-red",
      chip: "bg-red-soft text-red",
      icon: "bg-red/15 text-red",
    };
    title = "会话已锁定";
    sub = "熔断生效，请按提示联系人工或重新授权";
  }

  const elapsed = pending ? duration((now - pending.startedAt) / 1000) : null;

  return (
    <AnimatePresence>
      {show && (
        <motion.div
          key="task-island"
          initial={{ opacity: 0, y: 10 }}
          animate={{ opacity: 1, y: 0 }}
          exit={{ opacity: 0, y: 8 }}
          transition={enter.rise}
          className={`aurix-rise relative overflow-hidden rounded-card border border-glass-line bg-glass shadow-card backdrop-blur-md before:absolute before:inset-y-0 before:left-0 before:w-1 ${tone.bar}`}
        >
          <div className="flex items-center gap-3 px-4 py-2.5">
            <div className={`grid size-8 shrink-0 place-items-center rounded-full text-[13px] font-semibold ${tone.icon}`}>
              {awaiting ? "!" : locked ? "×" : "…"}
            </div>
            <div className="min-w-0 flex-1">
              <div className="flex items-center gap-2">
                <span className="truncate text-[13px] font-semibold text-ink">{title}</span>
                <span className={`rounded-chip px-1.5 py-0.5 text-[10px] font-medium ${tone.chip}`}>
                  {awaiting ? "待确认" : locked ? "熔断" : "进行中"}
                </span>
              </div>
              <div className="mt-0.5 truncate text-[11.5px] text-ink-3">{sub}</div>
            </div>
            {elapsed && (
              <span className="shrink-0 font-mono text-[11px] tabular-nums text-ink-3" title="本轮已用时">
                {elapsed}
              </span>
            )}
            {tone.action && (
              <motion.button
                type="button"
                whileTap={{ scale: 0.96 }}
                transition={spring.snappy}
                onClick={tone.action.onClick}
                className="aurix-glow-host shrink-0 rounded-lg bg-ink px-3.5 py-1.5 text-[12.5px] font-medium text-white hover:bg-ink/90"
              >
                {tone.action.label}
              </motion.button>
            )}
          </div>
        </motion.div>
      )}
    </AnimatePresence>
  );
}
