// 空态「场景驾驶舱」：第一印象是能直接办事的工作台，不是空白聊天框。
import { motion } from "motion/react";
import { AURIX_LOGO_URL } from "@shared/logo";
import { Icon } from "@shared/Icon";
import { spring } from "@shared/motion";
import { SCENARIOS } from "../scenarios";
import { useChat } from "../store";

const LEGEND = [
  {
    tier: "绿" as const,
    title: "自动执行",
    desc: "只读查询与低风险操作，无需你额外点击",
    cls: "bg-green-soft text-green border-green/20",
    dot: "bg-green",
  },
  {
    tier: "黄" as const,
    title: "需你确认",
    desc: "在独立确认窗口核对后由你本人点确认",
    cls: "bg-yellow-soft text-yellow border-yellow/20",
    dot: "bg-yellow",
  },
  {
    tier: "红" as const,
    title: "强验证",
    desc: "日累计超 1000 元等场景，需验证码",
    cls: "bg-red-soft text-red border-red/20",
    dot: "bg-red",
  },
];

const TILE_TONE: Record<string, string> = {
  green: "border-green/25 hover:border-green/50",
  yellow: "border-yellow/25 hover:border-yellow/50",
  red: "border-red/25 hover:border-red/50",
};

export function EmptyState() {
  const setDraft = useChat((s) => s.setDraft);

  return (
    <div className="mx-auto mt-[10vh] max-w-[640px]">
      <div className="text-center">
        <img
          src={AURIX_LOGO_URL}
          alt=""
          width={56}
          height={56}
          className="mx-auto size-14 rounded-2xl shadow-glow"
        />
        <h1 className="mt-5 text-[26px] font-semibold tracking-[-0.02em] text-ink">今天想办点什么？</h1>
        <p className="mx-auto mt-2.5 max-w-[480px] text-[14px] leading-relaxed text-ink-2">
          用一句话告诉我：转账、看账单、理财、管卡、管订阅。
          <br />
          动钱的操作我只会提出方案，<span className="font-medium text-ink">确认只能由你在独立的确认窗口完成</span>。
        </p>
      </div>

      <div className="mt-8 grid grid-cols-3 gap-3">
        {SCENARIOS.map((sc, i) => (
          <motion.button
            key={sc.id}
            type="button"
            initial={{ opacity: 0, y: 12 }}
            animate={{ opacity: 1, y: 0 }}
            transition={{ ...spring.soft, delay: i * 0.04 }}
            whileTap={{ scale: 0.97 }}
            onClick={() => setDraft(sc.examples[0] ?? sc.title)}
            className={`aurix-glow-host group rounded-card border bg-surface p-3.5 text-left shadow-card transition-colors ${TILE_TONE[sc.maxTier] ?? "border-line hover:border-brand/40"}`}
          >
            <div className="flex items-start gap-2.5">
              <span className="grid size-9 shrink-0 place-items-center rounded-lg bg-brand-soft text-brand-ink">
                <Icon name={sc.icon} size={17} />
              </span>
              <div className="min-w-0 flex-1">
                <div className="flex items-center gap-1.5">
                  <span className="text-[13px] font-semibold text-ink">{sc.title}</span>
                  <span
                    className={`size-1.5 rounded-full ${
                      sc.maxTier === "red" ? "bg-red" : sc.maxTier === "yellow" ? "bg-yellow" : "bg-green"
                    }`}
                    title="该场景最高风险级别"
                  />
                </div>
                <div className="mt-1 line-clamp-2 text-[11.5px] leading-snug text-ink-3">{sc.examples[0] ?? sc.hint}</div>
              </div>
            </div>
          </motion.button>
        ))}
      </div>

      <div className="mt-6 rounded-card border border-line bg-surface/80 p-3 shadow-card">
        <div className="mb-2 text-[11px] font-semibold tracking-wide text-ink-3">安全图例 · 权限分级</div>
        <div className="grid grid-cols-3 gap-2">
          {LEGEND.map((l) => (
            <div key={l.tier} className={`rounded-xl border px-2.5 py-2 ${l.cls}`}>
              <div className="flex items-center gap-1.5 text-[11.5px] font-semibold">
                <span className={`size-1.5 rounded-full ${l.dot}`} />
                {l.tier} · {l.title}
              </div>
              <div className="mt-0.5 text-[10.5px] leading-snug opacity-85">{l.desc}</div>
            </div>
          ))}
        </div>
      </div>
    </div>
  );
}
