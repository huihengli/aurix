// 处理中步骤条的文案：进度来自运行时 /state 的 progress（**当前这一轮**的审计摘要）。
// 事件到人话的映射放这里，步骤条与任务岛共用，避免两处各写一份。
import type { ProgressStep } from "./api";

/** 后端没给细节（或旧运行时）时的兜底文案：与「审计回放」的节点一一对应，但说人话 */
export const EVENT_LABEL: Record<string, string> = {
  user_message: "收到你的消息，我来看一下",
  ingress: "正在确认这笔请求是否安全",
  llm_call: "正在读懂你的意思",
  tool_call: "正在查你需要的资料",
  plan_submitted: "正在理清要怎么办",
  plan_validated: "步骤核对过了，正在确认要几级验证",
  plan_rejected: "这条暂时办不了，我换个方式跟你确认",
  policy_decision: "正在判断这一步要怎么做",
  confirmation: "等你在确认框里核对",
  operation: "正在把结果交给银行处理",
  reply: "正在整理话术，马上发给你",
  reservation: "正在处理资金预留",
  memory: "正在记录你这条偏好",
  trigger: "正在设好提醒",
  notice: "有新的提醒",
  breaker: "发现异常，先做安全保护",
  retry_ban: "这个操作暂时不能再试",
  handoff: "正在转人工处理",
  ref_repaired: "正在核对账号信息",
};

/** 一步的展示文案：以运行时给的细节为准（它更具体），没有细节才回退到事件名 */
export function stepText(p: ProgressStep): string {
  const detail = p.detail?.trim();
  return detail || EVENT_LABEL[p.event] || p.event;
}

/** 当前步骤：跳过 user_message——那只是把用户原话再念一遍，不是"正在做什么" */
export function currentStep(steps: readonly ProgressStep[] | undefined): ProgressStep | null {
  if (!steps) return null;
  for (let i = steps.length - 1; i >= 0; i -= 1) {
    const p = steps[i];
    if (p && p.event !== "user_message") return p;
  }
  return null;
}
