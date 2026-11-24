// 消息卡片（docs/前端设计.md §5.1，按 reply.kind 区分）。全部按纯文本渲染。
import { motion } from "motion/react";
import { useEffect, useState } from "react";
import { duration } from "@shared/format";
import { Icon } from "@shared/Icon";
import { AURIX_LOGO_URL } from "@shared/logo";
import { ease, spring } from "@shared/motion";
import { animationSpan, PlainText } from "@shared/PlainText";
import { TierChip } from "@shared/Tier";
import { type Msg, useChat } from "../store";
import { PLAN_STATUS } from "../tools";
import { PlanCard } from "./PlanCard";
import { ResultCard, receiptsOf } from "./ResultCard";
import { ServiceCards } from "./ServiceCards";

const enter = { initial: { opacity: 0, y: 8 }, animate: { opacity: 1, y: 0 }, transition: { duration: 0.22, ease: ease.out } };

function Avatar() {
  return (
    <img
      src={AURIX_LOGO_URL}
      alt=""
      width={24}
      height={24}
      className="mt-1 size-6 shrink-0 rounded-[7px]"
    />
  );
}

/** 新到达的回复：分块淡入，可跳过；动画结束后标记为已呈现，重绘时不再播放。 */
function FadeIn({ id, text, fresh }: { id: string; text: string; fresh: boolean }) {
  const settle = useChat((s) => s.settle);
  const [skip, setSkip] = useState(false);
  useEffect(() => {
    if (!fresh) return;
    const t = setTimeout(() => settle(id), animationSpan(text) + 200);
    return () => clearTimeout(t);
  }, [fresh, id, text, settle]);
  const animating = fresh && !skip;
  return (
    <div className="group relative">
      <PlainText text={text} animate={animating} />
      {animating && (
        <button
          type="button"
          onClick={() => {
            setSkip(true);
            settle(id);
          }}
          className="absolute -right-1 -bottom-5 text-[11px] text-ink-3 opacity-0 group-hover:opacity-100"
        >
          跳过
        </button>
      )}
    </div>
  );
}

/**
 * 选项按钮（`reply.options`）：点了只是把选项文字作为一条用户消息发出去。
 *
 * `stale`：这一轮已经过去了。同一段对话里只有最后一条消息的选项还能点——用户回没回、回了
 * 什么都算这一轮结束，旧气泡上的按钮不再可交互，免得半分钟前问"从哪个账户转出"的两个按钮
 * 一直挂着、点下去把一段早就不用选的文字发进当前对话。
 */
function Options({ options, stale }: { options: string[]; stale: boolean }) {
  const send = useChat((s) => s.send);
  const pending = useChat((s) => s.pending);
  const locked = useChat((s) => s.locked);
  if (!options.length) return null;
  return (
    <div className="mt-3 flex flex-wrap gap-2">
      {options.map((o) => (
        <motion.button
          key={o}
          type="button"
          disabled={stale || !!pending || locked}
          title={stale ? "这一轮已经过去了，需要的话重新说一次" : undefined}
          whileTap={stale ? undefined : { scale: 0.97 }}
          transition={spring.snappy}
          onClick={() => void send(o)}
          className={`rounded-chip border px-3.5 py-1.5 text-[13px] ${
            stale
              ? "cursor-default border-line bg-surface text-ink-3"
              : "border-line-strong bg-surface text-ink-2 hover:border-brand/40 hover:bg-brand-soft hover:text-brand-ink disabled:opacity-40"
          }`}
        >
          {o}
        </motion.button>
      ))}
    </div>
  );
}

/**
 * 没答上来的兜底提示框：正文仍是后端的固定文案，下面一个「重试」——把用户上一句原样再发一次，
 * 与手动重打一遍完全相同（照样走全部检查），不是让模型就同一轮另写一版。
 * 能不能重试由后端决定（`retryable`）；只有最后一条消息才给按钮，与选项同理。
 */
function FallbackNotice({
  id,
  text,
  fresh,
  retryText,
}: {
  id: string;
  text: string;
  fresh: boolean;
  retryText: string | null;
}) {
  const send = useChat((s) => s.send);
  const setDraft = useChat((s) => s.setDraft);
  const busy = useChat((s) => !!s.pending || s.locked);
  return (
    <div
      role="note"
      className="inline-block max-w-full rounded-2xl border border-yellow/25 bg-yellow-soft/60 px-4 py-3 text-[14px] leading-relaxed"
    >
      <div className="flex gap-2.5">
        <Icon name="alert" size={18} strokeWidth={1.75} className="mt-0.5 shrink-0 text-yellow" />
        <div className="min-w-0">
          <FadeIn id={id} text={text} fresh={fresh} />
          {retryText && (
            <motion.button
              type="button"
              disabled={busy}
              whileTap={{ scale: 0.97 }}
              transition={spring.snappy}
              title="把上一句话原样再发一次"
              onClick={() => {
                const { draft } = useChat.getState();
                void send(retryText);
                setDraft(draft); // 发送会清空输入框；这里发的不是输入框里的内容，正在写的别丢
              }}
              className="mt-2.5 flex h-8 items-center gap-1.5 rounded-chip border border-line-strong bg-surface px-3.5 text-[13px] text-ink-2 transition-colors hover:border-yellow/50 hover:text-ink disabled:opacity-40"
            >
              <Icon name="refresh" size={14} strokeWidth={2} />
              重试
            </motion.button>
          )}
        </div>
      </div>
    </div>
  );
}

/**
 * 办理过程行（v2 §4.3）：本轮结束后阶段条收成一行，只显示步数与用时。
 * 不做展开：各步只是固定的进度文案，没有可看的细节；要看这一轮做了什么去「查看本轮审计」。
 */
function ProcessLine({ steps, ms }: { steps: string[]; ms: number }) {
  if (!steps.length) return null;
  return (
    <div className="mb-1.5 flex h-7 items-center text-[13px] text-ink-3">
      办理过程 · {steps.length} 步 · <span className="ml-1 font-mono tabular-nums">{duration(ms / 1000)}</span>
    </div>
  );
}

/**
 * 回复工具行（v2 §4.2）：悬停或键盘聚焦时出现。只有「复制」与「查看本轮审计」——
 * 刻意不做「重新生成」：那等于让模型对同一意图重试，与重试禁令冲突（AGENTS.md §4.7）。
 * 没答上来的兜底另有「重试」（`FallbackNotice`）：那一轮什么都没提交，也没有被拦截或拒绝。
 */
function ReplyTools({ text, traceId }: { text: string; traceId: string }) {
  const openReplay = useChat((s) => s.openReplay);
  const [copied, setCopied] = useState(false);
  useEffect(() => {
    if (!copied) return;
    const t = setTimeout(() => setCopied(false), 1500);
    return () => clearTimeout(t);
  }, [copied]);
  const btn =
    "flex h-7 items-center gap-1.5 rounded-lg px-2 text-[12.5px] text-ink-3 hover:bg-hover hover:text-ink-2";
  return (
    <div className="mt-1.5 -ml-2 flex gap-0.5 opacity-0 group-hover/msg:opacity-100 focus-within:opacity-100">
      {text && (
        <button
          type="button"
          className={btn}
          onClick={() => {
            void navigator.clipboard?.writeText(text).then(
              () => setCopied(true),
              () => undefined,
            );
          }}
        >
          <Icon name={copied ? "check" : "copy"} size={14} strokeWidth={1.75} />
          {copied ? "已复制" : "复制"}
        </button>
      )}
      {traceId && (
        <button type="button" className={btn} onClick={() => openReplay(traceId)}>
          <Icon name="clock" size={14} strokeWidth={1.75} />
          查看本轮审计
        </button>
      )}
    </div>
  );
}

const KIND_BANNER: Partial<Record<string, { tone: string; label: string }>> = {
  locked: { tone: "bg-red-soft text-red border-red/20", label: "会话已锁定" },
  handoff: { tone: "bg-brand-soft text-brand-ink border-brand/20", label: "已转人工" },
  error: { tone: "bg-sunken text-ink-2 border-line", label: "出错了" },
  auth: { tone: "bg-yellow-soft text-yellow border-yellow/20", label: "需要授权" },
  off_scope: { tone: "bg-sunken text-ink-2 border-line", label: "不在服务范围" },
  identity: { tone: "bg-sunken text-ink-2 border-line", label: "身份说明" },
};

// 系统消息的固定标题：授权接入（未接入 / 需要重新接入）。error / unreachable 只有正文
const SYSTEM_TITLE: Partial<Record<"auth" | "relink", string>> = {
  auth: "尚未完成授权接入，或授权已过期",
  relink: "需要重新接入授权",
};

/** 一条消息卡片。`current`：这是不是对话里的最后一条（只有它的选项还能点）。 */
export function MessageView({ m, current = false }: { m: Msg; current?: boolean }) {
  const openConfirmModal = useChat((s) => s.openConfirmModal);
  const stale = !current;

  if (m.role === "user")
    return (
      <motion.div {...enter} className="flex justify-end">
        {/* 用户气泡：浅灰蓝底深色字（v2 §4.2），不与计划卡、确认琥珀抢注意力 */}
        <div className="max-w-[80%] rounded-[18px] rounded-tr-md bg-user-bubble px-4 py-2.5 text-[15px] leading-relaxed text-ink">
          <PlainText text={m.text} />
        </div>
      </motion.div>
    );

  if (m.role === "system")
    return (
      <motion.div {...enter} className="flex gap-3">
        <Avatar />
        <div className="max-w-[86%] rounded-2xl rounded-tl-md border border-line bg-surface px-4 py-3 text-[14px] shadow-card">
          {m.kind !== "error" && m.kind !== "unreachable" && (
            <div className="font-medium">{SYSTEM_TITLE[m.kind]}</div>
          )}
          {m.text && <div className="mt-1 text-[13px] text-ink-2">{m.text}</div>}
          {m.kind === "auth" && (
            <div className="mt-1 text-[13px] text-ink-2">
              请打开授权接入弹窗连接澜台。令牌不要发到聊天里。
            </div>
          )}
          {(m.kind === "auth" || m.kind === "relink") && (
            <button
              type="button"
              onClick={() => openConfirmModal("authorize")}
              className="mt-3 inline-block rounded-lg bg-brand px-3.5 py-2 text-[13px] font-medium text-white hover:bg-brand-ink"
            >
              打开授权接入页
            </button>
          )}
        </div>
      </motion.div>
    );

  if (m.role === "notice")
    return (
      <motion.div {...enter} className="flex gap-3">
        <Avatar />
        <div className="max-w-[86%] rounded-2xl rounded-tl-md border border-brand/20 bg-brand-soft/50 px-4 py-3 text-[15px] leading-[1.75]">
          <div className="mb-1.5 inline-flex items-center gap-1 rounded-chip bg-brand/10 px-2 py-0.5 text-[11px] font-medium text-brand-ink">
            <Icon name="bell" size={12} strokeWidth={1.75} /> {m.tag}
          </div>
          <FadeIn id={m.id} text={m.text} fresh={m.fresh} />
          <Options options={m.options} stale={stale} />
        </div>
      </motion.div>
    );

  const banner = KIND_BANNER[m.kind];
  return (
    <motion.div {...enter} className="group/msg flex gap-3">
      <Avatar />
      <div className="min-w-0 flex-1">
        {m.process && <ProcessLine steps={m.process.steps} ms={m.process.ms} />}
        {/* 助手正文不套卡片（v2 §4.2）：说话用正文，钱和风险才用卡片 */}
        <div className="text-[15px] leading-[1.75] text-ink">
          {banner && !m.fallback && (
            <div className={`mb-2 inline-flex rounded-md border px-2 py-0.5 text-[11px] font-medium ${banner.tone}`}>
              {banner.label}
            </div>
          )}
          {m.fallback ? (
            <FallbackNotice
              id={m.id}
              text={m.text}
              fresh={m.fresh}
              retryText={current ? m.fallback.retryText : null}
            />
          ) : (
            <FadeIn id={m.id} text={m.text} fresh={m.fresh} />
          )}
          {m.kind === "auth" && (
            <button
              type="button"
              onClick={() => openConfirmModal("authorize")}
              className="mt-3 inline-block rounded-lg bg-brand px-3.5 py-2 text-[13px] font-medium text-white hover:bg-brand-ink"
            >
              打开授权接入页
            </button>
          )}
          {/* 选项按钮只是把选项文字作为一条用户消息发出 */}
          <Options options={m.options} stale={stale} />
          {m.notices.length > 0 && (
            <ul className="mt-3 space-y-1.5 text-[13px] leading-relaxed">
              {m.notices.map((n, i) => (
                <li key={i} className="flex gap-2.5 rounded-[10px] bg-yellow-soft px-3 py-2 text-[#6f4a05]">
                  <Icon name="alert" size={16} strokeWidth={1.75} className="mt-0.5 shrink-0" />
                  <span className="whitespace-pre-wrap">{n}</span>
                </li>
              ))}
            </ul>
          )}
        </div>
        {m.cards.length > 0 && <ServiceCards cards={m.cards} />}
        {/* 办成了的步骤先给结果卡（只认运行时按澜台 EXECUTED / changed 给的 effect） */}
        {m.plan && receiptsOf(m.plan).map((r) => <ResultCard key={r.id} tool={r.tool} run={r.run} />)}
        {m.plan && <PlanCard plan={m.plan} traceId={m.traceId} />}
        {/* 旧历史没有 plan_view 时只显示一行状态；有完整预览时走上面的 PlanCard */}
        {!m.plan && m.planBrief && (
          <div className="mt-2 inline-flex items-center gap-2 rounded-lg border border-line bg-sunken px-3 py-1.5 text-[11px] text-ink-2">
            <TierChip tier={m.planBrief.max_tier} short />
            <span>计划 · {PLAN_STATUS[m.planBrief.status] ?? m.planBrief.status}</span>
          </div>
        )}
        <ReplyTools text={m.text} traceId={m.traceId} />
      </div>
    </motion.div>
  );
}
