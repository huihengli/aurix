// 右侧详情面板（docs/前端UIUX优化方案v2.md §3.2，参考 Claude 的 Artifacts 侧面板）：
// 计划 / 安全 / 审计三个标签，默认关闭。由原安全控制台演化（docs/前端设计.md §5.1），
// 只显示后端已经给出的事实：授权有效期、本轮计划的分级与来源、日累计、节点状态、锁定状态、审计锚点。
// 执行器调用银行的次数、确认点击次数、熔断计数等还没有对外接口（缺口 #7），这里不编造。
import { animate, AnimatePresence, motion, useMotionValue, useTransform } from "motion/react";
import { useEffect } from "react";
import { bankClock, duration, shortHash } from "@shared/format";
import { Icon } from "@shared/Icon";
import { spring } from "@shared/motion";
import { isTier, TierChip } from "@shared/Tier";
import type { Anchor } from "../api";
import { authLost } from "../api";
import { bankNow, type PanelTab, useChat } from "../store";
import { NODE_STATUS, PLAN_STATUS, REQUIRED_LABEL, toolLabel } from "../tools";
import { useNow } from "../useNow";
import { CumulativeBar } from "./CumulativeBar";
import { PlanDag, tierSource } from "./PlanDag";

function Section({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <section className="border-b border-line px-5 py-4">
      <h2 className="m-0 mb-2.5 text-[12px] font-semibold text-ink-3">{title}</h2>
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

const TABS: { id: PanelTab; label: string }[] = [
  { id: "plan", label: "计划" },
  { id: "security", label: "安全" },
  { id: "audit", label: "审计" },
];

const KIND_LABEL: Partial<Record<string, string>> = {
  reply: "回复",
  ask: "追问",
  plan: "计划",
  final: "已办结",
  locked: "熔断",
  auth: "需授权",
  handoff: "转人工",
  error: "出错",
  off_scope: "不在服务范围",
  identity: "身份说明",
};

export function DetailPanel() {
  const {
    consoleOpen,
    toggleConsole,
    panelTab,
    setPanelTab,
    openReplay,
    status,
    statusAt,
    lastPlan,
    locked,
    messages,
    traces,
  } = useChat();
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
          animate={{ width: 360, opacity: 1 }}
          exit={{ width: 0, opacity: 0 }}
          transition={spring.soft}
          className="h-full shrink-0 overflow-hidden border-l border-line bg-surface"
          aria-label="详情面板"
        >
          <div className="flex h-full w-[360px] flex-col">
            <div role="tablist" className="flex h-14 shrink-0 items-center gap-1 border-b border-line px-3">
              {TABS.map((t) => (
                <button
                  key={t.id}
                  type="button"
                  role="tab"
                  aria-selected={panelTab === t.id}
                  onClick={() => setPanelTab(t.id)}
                  className={`h-8 rounded-lg px-3.5 text-[13px] transition-colors ${
                    panelTab === t.id ? "bg-sunken font-semibold text-ink" : "text-ink-2 hover:bg-hover"
                  }`}
                >
                  {t.label}
                  {t.id === "security" && locked && (
                    <span className="ml-1.5 inline-block size-1.5 rounded-full bg-red align-middle" />
                  )}
                </button>
              ))}
              <div className="flex-1" />
              <button
                type="button"
                onClick={toggleConsole}
                aria-label="关闭详情面板"
                className="grid size-8 place-items-center rounded-lg text-ink-3 hover:bg-hover hover:text-ink-2"
              >
                <Icon name="x" size={16} />
              </button>
            </div>
            <div className="scrollbar-none min-h-0 flex-1 overflow-y-auto">
            {panelTab === "security" && (
              <>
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

                <div className="px-5 py-4 text-[12px] leading-relaxed text-ink-3">
                  判定全部由确定性代码完成，大模型不参与放行。确认与验证码只在确认窗口里进行；
                  聊天页拿不到确认框的内容，也点不了它。
                </div>
              </>
            )}

            {panelTab === "plan" && (
              <>
                <Section title="本轮计划">
                  {!lastPlan ? (
                    <div className="text-[12px] text-ink-3">还没有写操作计划。查询类请求不生成计划。</div>
                  ) : (
                    <div className="space-y-3">
                      <PlanDag plan={lastPlan} />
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

                <div className="px-5 py-4 text-[12px] leading-relaxed text-ink-3">
                  实线 = 依赖 · 虚线 = 动用预留。计划只读，批准只能在确认窗口里进行。
                </div>
              </>
            )}

            {panelTab === "audit" && (
              <Section title="本页轮次">
                {traces.length === 0 ? (
                  <div className="text-[12px] text-ink-3">还没有可回放的轮次。</div>
                ) : (
                  <ul className="space-y-1.5">
                    {traces.map((t) => (
                      <li key={t.traceId}>
                        <button
                          type="button"
                          onClick={() => openReplay(t.traceId)}
                          className="flex w-full items-center gap-2 rounded-lg border border-line px-3 py-2 text-left text-[13px] transition-colors hover:border-line-strong hover:bg-hover"
                        >
                          <span className="min-w-0 flex-1 truncate text-ink">{t.userText || "（无原话）"}</span>
                          <span className="shrink-0 text-[12px] text-ink-3">{KIND_LABEL[t.kind] ?? t.kind}</span>
                          {t.plan && <TierChip tier={t.plan.max_tier} short />}
                        </button>
                      </li>
                    ))}
                  </ul>
                )}
                <div className="mt-3 text-[12px] leading-relaxed text-ink-3">
                  点一轮打开审计回放：逐步看这一轮的检测、计划、判定、确认与银行结果。
                </div>
              </Section>
            )}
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
