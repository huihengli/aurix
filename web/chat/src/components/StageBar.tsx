// 运行中的步骤文案（harness 式）：只在处理中显示，始终只有「当前一步」；
// 下一步到来时用滚轮式替换。细粒度来自运行时 /state 的 progress（审计事件摘要），
// 没有 progress 时回退到粗粒度定时步骤。当前状态徽章在 TaskIsland。
import { AnimatePresence, motion } from "motion/react";
import { useEffect, useRef, useState } from "react";
import { duration } from "@shared/format";
import type { ProgressStep } from "../api";
import { useChat } from "../store";
import { useNow } from "../useNow";

const POLL_MS = 1000;
/** 无 progress 时用短定时演完「已发送 → 理解 → 校验」 */
const EARLY_MS = [450, 1100] as const;

type Step = { key: string; label: string; tone: "brand" | "yellow" | "ink" };

const EVENT_LABEL: Record<string, string> = {
  user_message: "原话",
  ingress: "注入 / 反诈检测",
  llm_call: "大模型推理",
  tool_call: "调用工具",
  plan_submitted: "提交计划",
  plan_validated: "计划校验通过",
  plan_rejected: "计划校验未通过",
  policy_decision: "策略判定",
  confirmation: "确认",
  operation: "执行操作",
  reply: "整理回复",
  reservation: "资金预留",
  memory: "写入记忆",
  trigger: "定时任务",
  notice: "主动消息",
  breaker: "熔断",
  retry_ban: "重试禁令",
  handoff: "人工接管",
  ref_repaired: "引用修正",
};

function stepFromProgress(p: ProgressStep): Step {
  const name = EVENT_LABEL[p.event] ?? p.event;
  const detail = p.detail?.trim();
  const label = detail ? `${name} · ${detail}` : name;
  const tone: Step["tone"] =
    p.event === "confirmation" || p.event === "breaker" || p.event === "handoff"
      ? "yellow"
      : p.event === "user_message"
        ? "ink"
        : "brand";
  return { key: `${p.seq ?? "s"}-${p.event}`, label, tone };
}

function fallbackStep(
  pending: { awaiting: boolean; confirmed: boolean; startedAt: number },
  elapsedMs: number,
): Step {
  const { awaiting, confirmed } = pending;
  if (awaiting) return { key: "wait", label: "等待你确认 · 请在确认窗口核对", tone: "yellow" };
  if (confirmed) return { key: "exec", label: "执行中 · 调用银行接口", tone: "brand" };
  if (elapsedMs < EARLY_MS[0]) return { key: "sent", label: "已发送 · 正在接收需求", tone: "ink" };
  if (elapsedMs < EARLY_MS[1]) return { key: "plan", label: "理解与规划 · 拆解任务", tone: "brand" };
  return { key: "check", label: "校验中 · 分级与参数溯源", tone: "brand" };
}

export function StageBar() {
  const pending = useChat((s) => s.pending);
  const pollPending = useChat((s) => s.pollPending);
  const now = useNow(250);
  const active = !!pending;

  useEffect(() => {
    if (!active) return;
    const t = setInterval(() => void pollPending(), POLL_MS);
    return () => clearInterval(t);
  }, [active, pollPending]);

  const elapsed = pending ? now - pending.startedAt : 0;
  const last = pending?.progress?.length ? pending.progress[pending.progress.length - 1] : null;
  const step = pending ? (last ? stepFromProgress(last) : fallbackStep(pending, elapsed)) : null;

  const lastKey = useRef("");
  const [shown, setShown] = useState<Step | null>(null);
  useEffect(() => {
    if (!step) {
      setShown(null);
      lastKey.current = "";
      return;
    }
    if (step.key !== lastKey.current) {
      lastKey.current = step.key;
      setShown(step);
    }
  }, [step]);

  if (!pending || !shown) return null;

  const toneClass =
    shown.tone === "yellow" ? "text-yellow" : shown.tone === "brand" ? "text-brand-ink" : "text-ink-2";
  const dotClass =
    shown.tone === "yellow" ? "bg-yellow" : shown.tone === "brand" ? "bg-brand" : "bg-ink-3";

  return (
    <motion.div
      initial={{ opacity: 0, y: 4 }}
      animate={{ opacity: 1, y: 0 }}
      exit={{ opacity: 0, y: -4 }}
      transition={{ duration: 0.2, ease: [0.22, 1, 0.36, 1] }}
      className="flex items-center gap-2.5 text-[12px]"
    >
      <span className="relative flex h-4 w-4 shrink-0 items-center justify-center">
        <span className={`absolute size-2 rounded-full ${dotClass} aurix-breathe`} />
        <span className={`absolute size-2 rounded-full ${dotClass} aurix-pulse`} />
      </span>

      {/* 步骤文案像纵向滚轮：旧文案整行上移滚出，新文案同时从下方滚入 */}
      <div className="relative h-5 min-w-0 flex-1 overflow-hidden">
        <AnimatePresence initial={false}>
          <motion.div
            key={shown.key}
            initial={{ y: 22, opacity: 0, filter: "blur(2px)" }}
            animate={{ y: 0, opacity: 1, filter: "blur(0px)" }}
            exit={{ y: -22, opacity: 0, filter: "blur(2px)" }}
            transition={{ duration: 0.32, ease: [0.22, 1, 0.36, 1] }}
            className={`absolute inset-x-0 top-0 flex h-5 items-center gap-2 truncate font-medium ${toneClass}`}
          >
            <span className="truncate">{shown.label}</span>
          </motion.div>
        </AnimatePresence>
      </div>

      <span className="shrink-0 font-mono tabular-nums text-ink-3">{duration(elapsed / 1000)}</span>
    </motion.div>
  );
}
