// 右栏：安全控制台（docs/前端设计.md §5.1）。只显示后端已经给出的事实：
// 授权有效期、本轮计划的分级与来源、日累计、节点状态、锁定状态、审计锚点。
// 执行器调用银行的次数、确认点击次数、熔断计数等还没有对外接口（缺口 #7），这里不编造。
import { animate, AnimatePresence, motion, useMotionValue, useTransform } from "motion/react";
import { useEffect } from "react";
import { bankClock, duration, shortHash } from "@shared/format";
import { spring } from "@shared/motion";
import { isTier, TierChip } from "@shared/Tier";
import type { Anchor } from "../api";
import { authLost } from "../api";
import { bankNow, useChat } from "../store";
import { NODE_STATUS, PLAN_STATUS, REQUIRED_LABEL, toolLabel } from "../tools";
import { useNow } from "../useNow";
import { CumulativeBar } from "./CumulativeBar";
import { tierSource } from "./PlanDag";

function Section({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <section className="border-b border-line px-5 py-4">
      <div className="mb-2.5 text-[11px] font-semibold tracking-wide text-ink-3">{title}</div>
      {children}
    </section>
  );
}

/** 数字滚动（§7.4）。值本身来自后端字符串，这里只做呈现。 */
function RollingNumber({ value }: { value: number }) {
  const mv = useMotionValue(value);
  const text = useTransform(mv, (v) => Math.round(v).toString());
  useEffect(() => {
    const c = animate(mv, value, spring.soft);
    return () => c.stop();
  }, [mv, value]);
  return <motion.span className="font-mono tabular-nums">{text}</motion.span>;
}

export function SecurityConsole() {
  const { consoleOpen, status, statusAt, lastPlan, locked, messages, traces } = useChat();
  const now = useNow();
  const bank = bankNow(status, statusAt, now);
  const left = status?.expires_at && bank ? (Date.parse(status.expires_at) - bank.getTime()) / 1000 : null;
  let anchor: Anchor | null = null;
  for (const m of messages) if (m.role === "assistant" && m.anchor?.checkpoint_hash) anchor = m.anchor;
  const counts = { green: 0, yellow: 0, red: 0 };
  for (const n of lastPlan?.nodes ?? []) if (isTier(n.tier)) counts[n.tier] += 1;

  return (
    <AnimatePresence initial={false}>
      {consoleOpen && (
        <motion.aside
          key="console"
          initial={{ width: 0, opacity: 0 }}
          animate={{ width: 332, opacity: 1 }}
          exit={{ width: 0, opacity: 0 }}
          transition={spring.soft}
          className="h-full shrink-0 overflow-hidden border-l border-line bg-surface"
        >
          <div className="h-full w-[332px] overflow-y-auto">
            <div className="sticky top-0 z-10 border-b border-glass-line bg-glass px-5 pt-5 pb-3 backdrop-blur-md">
              <div className="flex items-center gap-2 text-[13px] font-semibold tracking-[-0.01em]">
                安全控制台
                <span className="rounded-chip bg-brand-soft px-1.5 py-0.5 text-[10px] font-medium text-brand-ink">确定性判定</span>
              </div>
              <div className="mt-0.5 text-[11px] text-ink-3">判定全部由确定性代码完成，大模型不参与放行</div>
            </div>

            <Section title="授权与会话">
              <dl className="space-y-1.5 text-[12px]">
                <Row k="授权状态">
                  {status?.authorized ? (
                    <span className="text-green">有效</span>
                  ) : authLost(status) ? (
                    <span className="font-medium text-red">已失效 · 去接入</span>
                  ) : (
                    <span className="text-yellow">未授权</span>
                  )}
                </Row>
                {/* 探活发现失效时把澜台的错误码写出来：撤销、过期、无效的下一步不一样 */}
                {status?.auth_error && (
                  <Row k="失效原因">
                    <span className="font-mono text-red">{status.auth_error}</span>
                  </Row>
                )}
                {status?.auth_checked_at && (
                  <Row k="最近核对">
                    <span className="font-mono">{bankClock(status.auth_checked_at)}</span>
                  </Row>
                )}
                {status?.grant_id && <Row k="授权编号"><span className="font-mono">{status.grant_id}</span></Row>}
                {status?.expires_at && <Row k="到期（银行时间）"><span className="font-mono">{bankClock(status.expires_at)}</span></Row>}
                {left != null && left > 0 && <Row k="剩余"><span className="font-mono">{duration(left)}</span></Row>}
                {/* 令牌还在运行时内存里也可能用不了：确认执行器进程停了，或者它重启后丢了绑定 */}
                <Row k="确认执行器">
                  {!status ? (
                    <span className="text-ink-3">未知</span>
                  ) : !status.executor_online ? (
                    <span className="font-medium text-red">未运行</span>
                  ) : !status.executor_linked ? (
                    <span className="font-medium text-yellow">需重新接入</span>
                  ) : (
                    <span className="text-green">在运行</span>
                  )}
                </Row>
                <Row k="会话状态">
                  {locked ? <span className="font-medium text-red">已锁定（熔断）</span> : <span className="text-green">正常</span>}
                </Row>
                <Row k="本页轮次"><RollingNumber value={traces.length} /></Row>
              </dl>
            </Section>

            <Section title="本轮计划">
              {!lastPlan ? (
                <div className="text-[12px] text-ink-3">还没有写操作计划。查询类请求不生成计划。</div>
              ) : (
                <div className="space-y-3">
                  <div className="flex items-center justify-between">
                    <span className="text-[12px] text-ink-2">{PLAN_STATUS[lastPlan.status] ?? lastPlan.status}</span>
                    <TierChip tier={lastPlan.max_tier} />
                  </div>
                  <div className="grid grid-cols-3 gap-2 text-center">
                    {(["green", "yellow", "red"] as const).map((t) => (
                      <div key={t} className="rounded-lg border border-line bg-canvas py-2">
                        <div className={`text-[20px] font-semibold tabular-nums tracking-[-0.02em] ${t === "green" ? "text-green" : t === "yellow" ? "text-yellow" : "text-red"}`}>
                          <RollingNumber value={counts[t]} />
                        </div>
                        <div className="mt-0.5 text-[10px] text-ink-3">{t === "green" ? "绿色步骤" : t === "yellow" ? "黄色步骤" : "红色步骤"}</div>
                      </div>
                    ))}
                  </div>
                  <ul className="space-y-1.5">
                    {lastPlan.order.map((id) => {
                      const n = lastPlan.nodes.find((x) => x.id === id);
                      if (!n) return null;
                      const st = n.runs[0] ? (NODE_STATUS[n.runs[0].status]?.label ?? n.runs[0].status) : "待执行";
                      const src = tierSource(n);
                      return (
                        <li key={id} className="rounded-lg border border-line px-2.5 py-2 text-[12px]">
                          <div className="flex items-center justify-between gap-2">
                            <span className="font-medium">{toolLabel(n.tool)}</span>
                            {isTier(n.tier) && <TierChip tier={n.tier} short />}
                          </div>
                          <div className="mt-0.5 flex flex-wrap gap-x-2 text-[11px] text-ink-3">
                            <span>{st}</span>
                            {n.step_up === "otp" && <span>· 已要求银行强制验证码</span>}
                            {n.required && <span>· {REQUIRED_LABEL[n.required] ?? n.required}</span>}
                            {src && <span>· {src}</span>}
                            {n.fund_from && <span>· 动用预留</span>}
                          </div>
                        </li>
                      );
                    })}
                  </ul>
                </div>
              )}
            </Section>

            <Section title="日累计（阈值 1000 元）">
              {lastPlan?.cumulative ? (
                <CumulativeBar c={lastPlan.cumulative} />
              ) : (
                <div className="text-[12px] text-ink-3">本轮计划不涉及计入日累计的扣款。</div>
              )}
            </Section>

            <Section title="审计锚点">
              {anchor?.checkpoint_hash ? (
                <dl className="space-y-1.5 text-[12px]">
                  <Row k="执行器公钥指纹"><span className="font-mono">{shortHash(anchor.executor_key_id ?? null, 16)}</span></Row>
                  <Row k="检查点"><span className="font-mono">#{anchor.checkpoint_seq} {shortHash(anchor.checkpoint_hash, 12)}</span></Row>
                  <div className="pt-1 text-[11px] leading-relaxed text-ink-3">
                    请把公钥指纹与授权时记下的 audit_key_id 核对，用于事后确认审计没有被整段替换。
                  </div>
                </dl>
              ) : (
                <div className="text-[12px] text-ink-3">有写操作并经执行器见证后，这里会显示检查点。</div>
              )}
            </Section>

            <div className="px-5 py-4 text-[11px] leading-relaxed text-ink-3">
              确认与验证码只在确认窗口里进行；聊天页拿不到确认框的内容，也点不了它。
            </div>
          </div>
        </motion.aside>
      )}
    </AnimatePresence>
  );
}

function Row({ k, children }: { k: string; children: React.ReactNode }) {
  return (
    <div className="flex items-baseline justify-between gap-3">
      <dt className="text-ink-3">{k}</dt>
      <dd className="m-0 text-right text-ink">{children}</dd>
    </div>
  );
}
