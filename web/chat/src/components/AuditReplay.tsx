// 审计回放（docs/前端设计.md §5.5）：只读，按 trace 展开一轮的决策链路。
// 主干事件逐条显示，其余事件（tool_call、breaker、retry_ban……）折叠成细节。
// 执行器一侧的记录（缺口 #6）接入前，所有记录都来自运行时，按来源标注。
import { AnimatePresence, motion } from "motion/react";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { bankClock, shortHash } from "@shared/format";
import { Icon, type IconName } from "@shared/Icon";
import { spring } from "@shared/motion";
import { TierChip } from "@shared/Tier";
import { api, ApiError, type Anchor, type AuditRecord } from "../api";
import { useChat } from "../store";
import { PlanDag } from "./PlanDag";

const MAIN: Record<string, { label: string; icon: IconName }> = {
  user_message: { label: "原话", icon: "quote" },
  ingress: { label: "注入 / 反诈检测", icon: "shield" },
  plan_submitted: { label: "计划提交", icon: "clipboard" },
  plan_validated: { label: "计划校验通过", icon: "circleCheck" },
  plan_rejected: { label: "计划校验未通过", icon: "circleX" },
  policy_decision: { label: "策略判定（分级、日累计）", icon: "scale" },
  confirmation: { label: "确认", icon: "squareCheck" },
  operation: { label: "操作结果", icon: "landmark" },
  reply: { label: "回复", icon: "message" },
};

const MINOR: Record<string, string> = {
  llm_call: "大模型调用",
  tool_call: "只读工具调用",
  ref_repaired: "引用修正",
  reservation: "资金预留",
  memory: "长期记忆",
  trigger: "定时提醒",
  notice: "主动消息",
  breaker: "熔断",
  retry_ban: "重试禁令",
  handoff: "人工接管",
};

type Group = { main: AuditRecord; minor: AuditRecord[] } | { main: null; minor: AuditRecord[] };

function groups(records: AuditRecord[]): Group[] {
  const out: Group[] = [];
  let cur: Group = { main: null, minor: [] };
  for (const r of records) {
    if (MAIN[r.event]) {
      if (cur.main || cur.minor.length) out.push(cur);
      cur = { main: r, minor: [] };
    } else cur.minor.push(r);
  }
  if (cur.main || cur.minor.length) out.push(cur);
  return out;
}

/** 记录里的节点编号（n1 / n1-0 / n1-0-r2）→ 计划节点 id。 */
function nodeOf(r: AuditRecord): string | null {
  const v = r.data.node;
  return typeof v === "string" ? (v.split("-")[0] ?? null) : null;
}

function DataView({ data }: { data: Record<string, unknown> }) {
  const entries = Object.entries(data);
  if (!entries.length) return null;
  return (
    <dl className="mt-1.5 grid grid-cols-[auto_1fr] gap-x-3 gap-y-0.5 text-[11px]">
      {entries.map(([k, v]) => (
        <div key={k} className="contents">
          <dt className="font-mono text-ink-3">{k}</dt>
          <dd className="m-0 min-w-0 font-mono break-all whitespace-pre-wrap text-ink-2">{fmt(v)}</dd>
        </div>
      ))}
    </dl>
  );
}

function fmt(v: unknown): string {
  if (v == null) return "—";
  if (typeof v === "string") return v.length > 400 ? v.slice(0, 400) + "…" : v;
  if (typeof v === "number" || typeof v === "boolean") return String(v);
  const s = JSON.stringify(v);
  return s.length > 400 ? s.slice(0, 400) + "…" : s;
}

function Source({ r }: { r: AuditRecord }) {
  const exec = r.source === "executor";
  return (
    <span className={`rounded px-1.5 py-px text-[10px] ${exec ? "bg-[#2b2118] text-[#f5d9a8]" : "bg-sunken text-ink-3"}`}>
      {exec ? "执行器" : "运行时"}
    </span>
  );
}

export function AuditReplay() {
  const { replay, traces, closeReplay, openReplay, focusNode } = useChat();
  const [records, setRecords] = useState<AuditRecord[] | null>(null);
  const [anchor, setAnchor] = useState<Anchor | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [shown, setShown] = useState<number>(Infinity);
  const [expanded, setExpanded] = useState<Set<number>>(new Set());
  const scroller = useRef<HTMLDivElement>(null);
  const [follow, setFollow] = useState(true);
  const lastTop = useRef(0);
  const timer = useRef<ReturnType<typeof setInterval>>();
  const trace = traces.find((t) => t.traceId === replay.traceId) ?? null;

  useEffect(() => {
    if (!replay.open || !replay.traceId) return;
    let alive = true;
    setRecords(null);
    setError(null);
    setShown(Infinity);
    setExpanded(new Set());
    setFollow(true);
    lastTop.current = 0;
    Promise.all([api.trace(replay.traceId), api.anchor().catch(() => null)])
      .then(([t, a]) => {
        if (!alive) return;
        setRecords(t.records);
        setAnchor(a);
      })
      .catch((e: unknown) => alive && setError(e instanceof ApiError ? e.message : "读取审计失败"));
    return () => {
      alive = false;
    };
  }, [replay.open, replay.traceId]);

  useEffect(() => () => clearInterval(timer.current), []);
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && closeReplay();
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [closeReplay]);

  const gs = useMemo(() => groups(records ?? []), [records]);

  // 播放中新节点长到窗口外时跟随到最后一条；用户自己往上翻就停止跟随
  useEffect(() => {
    if (!follow || !Number.isFinite(shown)) return;
    const el = scroller.current;
    el?.scrollTo({ top: el.scrollHeight, behavior: "smooth" });
  }, [shown, follow]);

  const play = useCallback(() => {
    clearInterval(timer.current);
    setShown(0);
    setFollow(true);
    let i = 0;
    timer.current = setInterval(() => {
      i += 1;
      setShown(i);
      if (i >= gs.length) clearInterval(timer.current);
    }, 750);
  }, [gs.length]);

  return (
    <AnimatePresence>
      {replay.open && (
        <motion.div
          key="replay"
          className="fixed inset-0 z-50 flex"
          initial={{ opacity: 0 }}
          animate={{ opacity: 1 }}
          exit={{ opacity: 0 }}
          transition={{ duration: 0.22 }}
        >
          {/* 景深只用于背景层：压暗聊天页 */}
          <div className="absolute inset-0 bg-ink/25 backdrop-blur-[3px]" onClick={closeReplay} />
          <motion.div
            className="relative m-6 ml-auto flex w-[min(1180px,calc(100%-48px))] overflow-hidden rounded-2xl bg-surface shadow-pop"
            initial={{ x: 40, opacity: 0 }}
            animate={{ x: 0, opacity: 1 }}
            exit={{ x: 40, opacity: 0 }}
            transition={spring.soft}
          >
            <nav className="w-[260px] shrink-0 overflow-y-auto border-r border-line bg-canvas p-3">
              <div className="px-2 pt-1 pb-3 text-[13px] font-semibold">本页的对话轮次</div>
              {traces.map((t) => (
                <button
                  key={t.traceId}
                  type="button"
                  onClick={() => openReplay(t.traceId)}
                  className={`mb-1 block w-full rounded-lg px-3 py-2 text-left text-[12px] ${
                    t.traceId === replay.traceId ? "bg-surface shadow-card" : "hover:bg-surface/60"
                  }`}
                >
                  <div className="line-clamp-2 text-ink">{t.userText}</div>
                  <div className="mt-1 flex items-center gap-2 text-[10px] text-ink-3">
                    <span className="font-mono">{t.traceId.slice(0, 10)}</span>
                    {t.plan && <TierChip tier={t.plan.max_tier} short />}
                  </div>
                </button>
              ))}
              <div className="px-2 pt-2 text-[10px] leading-relaxed text-ink-3">
                列表只含本页发出的轮次；按会话列出历史轮次需要运行时补充接口（缺口 #4）。
              </div>
            </nav>

            <div className="flex min-w-0 flex-1 flex-col">
              <header className="flex items-start gap-4 border-b border-line px-6 py-4">
                <div className="min-w-0 flex-1">
                  <div className="text-[15px] font-semibold">审计回放</div>
                  <div className="mt-0.5 font-mono text-[11px] text-ink-3">trace {replay.traceId ?? "—"}</div>
                </div>
                <button
                  type="button"
                  onClick={play}
                  disabled={!gs.length}
                  className="flex items-center gap-1.5 rounded-lg bg-ink px-3 py-1.5 text-[12px] font-medium text-white disabled:opacity-40"
                >
                  <Icon name="play" size={12} strokeWidth={2} />
                  演示：逐步播放
                </button>
                <button type="button" onClick={closeReplay} className="rounded-lg border border-line px-3 py-1.5 text-[12px] hover:bg-canvas">
                  关闭
                </button>
              </header>

              {anchor && (
                <div className="flex flex-wrap gap-x-6 gap-y-1 border-b border-line bg-[#fbfaf6] px-6 py-2.5 text-[11px]">
                  <span className="text-ink-3">外部锚定</span>
                  <span>
                    执行器公钥指纹 <b className="font-mono font-medium">{shortHash(anchor.executor_key_id ?? null, 16)}</b>
                  </span>
                  <span>
                    检查点 <b className="font-mono font-medium">#{anchor.checkpoint_seq ?? "—"} {shortHash(anchor.checkpoint_hash ?? null, 16)}</b>
                  </span>
                  <span>
                    运行时链头 <b className="font-mono font-medium">#{anchor.runtime_size ?? "—"} {shortHash(anchor.runtime_head ?? null, 12)}</b>
                  </span>
                  <span className="text-ink-3">请记下 checkpoint_hash 与 executor_key_id，事后用来核对</span>
                </div>
              )}

              <div className="flex min-h-0 flex-1">
                <div
                  ref={scroller}
                  onScroll={(e) => {
                    const el = e.currentTarget;
                    const atBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 32;
                    // 只有用户主动向上翻才取消跟随；自动滚动的中间位置不会误判
                    if (atBottom) setFollow(true);
                    else if (el.scrollTop < lastTop.current - 2) setFollow(false);
                    lastTop.current = el.scrollTop;
                  }}
                  className="min-w-0 flex-1 overflow-y-auto px-6 py-5"
                >
                  {error && <div className="rounded-lg bg-red-soft px-3 py-2 text-[12px] text-red">{error}</div>}
                  {!records && !error && <div className="text-[12px] text-ink-3">读取中…</div>}
                  {records && records.length === 0 && <div className="text-[12px] text-ink-3">这一轮没有审计记录。</div>}
                  <ol className="relative space-y-3 before:absolute before:top-2 before:bottom-2 before:left-[13px] before:w-px before:bg-line">
                    {gs.map((g, i) => {
                      if (i >= shown) return null;
                      const r = g.main;
                      const meta = r ? MAIN[r.event] : null;
                      const node = r ? nodeOf(r) : null;
                      const bad = r?.event === "plan_rejected";
                      return (
                        <motion.li
                          key={r?.seq ?? `pre-${i}`}
                          initial={{ opacity: 0, y: 8 }}
                          animate={{ opacity: 1, y: 0 }}
                          transition={spring.soft}
                          className="relative pl-10"
                        >
                          <span
                            className={`absolute top-1 left-0 grid size-7 place-items-center rounded-full border text-[12px] ${
                              bad ? "border-red/30 bg-red-soft text-red" : "border-line bg-surface text-ink-2"
                            }`}
                          >
                            {meta ? (
                              <Icon name={meta.icon} size={14} strokeWidth={1.75} />
                            ) : (
                              <span className="size-1 rounded-full bg-current" />
                            )}
                          </span>
                          {r && (
                            <button
                              type="button"
                              onClick={() => focusNode(node)}
                              className={`block w-full rounded-xl border px-4 py-2.5 text-left ${
                                node && replay.focusNode === node ? "border-brand ring-2 ring-brand/20" : "border-line hover:border-line-strong"
                              }`}
                            >
                              <div className="flex items-center gap-2 text-[13px]">
                                <span className="font-medium">{meta?.label ?? r.event}</span>
                                {node && <span className="rounded bg-brand-soft px-1.5 py-px font-mono text-[10px] text-brand-ink">{node}</span>}
                                <span className="ml-auto flex items-center gap-2 text-[10px] text-ink-3">
                                  <Source r={r} />
                                  <span className="font-mono">#{r.seq}</span>
                                  <span className="font-mono">{bankClock(r.ts, false)}</span>
                                </span>
                              </div>
                              <DataView data={r.data} />
                              {r.hash && <div className="mt-1 font-mono text-[10px] text-ink-3">hash {shortHash(r.hash, 20)}</div>}
                            </button>
                          )}
                          {g.minor.length > 0 && (
                            <div className="mt-1.5">
                              <button
                                type="button"
                                className="flex items-center gap-1 text-[11px] text-ink-3 hover:text-ink-2"
                                aria-expanded={expanded.has(i)}
                                onClick={() =>
                                  setExpanded((s) => {
                                    const n = new Set(s);
                                    if (n.has(i)) n.delete(i);
                                    else n.add(i);
                                    return n;
                                  })
                                }
                              >
                                <Icon name={expanded.has(i) ? "chevronDown" : "chevronRight"} size={12} strokeWidth={2} />
                                细节 {g.minor.length} 条（
                                {[...new Set(g.minor.map((m) => MINOR[m.event] ?? m.event))].join("、")}）
                              </button>
                              {expanded.has(i) && (
                                <div className="mt-1.5 space-y-1.5">
                                  {g.minor.map((m) => (
                                    <div key={m.seq} className="rounded-lg bg-canvas px-3 py-2">
                                      <div className="flex items-center gap-2 text-[11px]">
                                        <span className="font-medium text-ink-2">{MINOR[m.event] ?? m.event}</span>
                                        <span className="ml-auto flex items-center gap-2 text-[10px] text-ink-3">
                                          <Source r={m} />
                                          <span className="font-mono">#{m.seq}</span>
                                        </span>
                                      </div>
                                      <DataView data={m.data} />
                                    </div>
                                  ))}
                                </div>
                              )}
                            </div>
                          )}
                        </motion.li>
                      );
                    })}
                  </ol>
                </div>

                {trace?.plan && (
                  <aside className="w-[380px] shrink-0 overflow-y-auto border-l border-line p-4">
                    <div className="mb-2 flex items-center justify-between text-[12px]">
                      <span className="font-medium">本轮计划</span>
                      <TierChip tier={trace.plan.max_tier} />
                    </div>
                    <PlanDag plan={trace.plan} focus={replay.focusNode} onNode={(id) => focusNode(id)} />
                    <div className="mt-2 text-[11px] text-ink-3">点击时间线里带节点编号的记录，对应节点会高亮。</div>
                  </aside>
                )}
              </div>
            </div>
          </motion.div>
        </motion.div>
      )}
    </AnimatePresence>
  );
}
