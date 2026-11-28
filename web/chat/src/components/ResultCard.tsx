// 结果卡（docs/前端UIUX优化方案v2.md §4.5，参考支付宝结果页）：状态 + 金额 + 要素 + 流水号与时间。
// 只在运行时给出 effect 时出现——effect 由确定性代码按澜台 EXECUTED / changed 判定（AGENTS.md §4.6），
// 字段全部来自 plan_view 的 display 与白名单 result，不来自模型文字。
//
// 一笔计划里可能办成好几步（多步计划、for_each 的每一项各一张），一次全铺开会把对话冲走：
// 两张及以上叠成一摞，左右拖动顶牌翻着看，下方圆点做索引（账单卡也用同一摞，见 shared/CardDeck）。
// 只有一张时就是一张普通的卡，不出任何索引控件。
import { CardDeck, DECK_FRAME, type DeckItem, DeckDots } from "@shared/CardDeck";
import { bankClock, money } from "@shared/format";
import { Icon } from "@shared/Icon";
import { KeyValueRow } from "@shared/KeyValueRow";
import type { PlanView } from "../api";
import { displayRows } from "../planFacts";
import { toolLabel } from "../tools";

type Run = PlanView["nodes"][number]["runs"][number];
type Effect = NonNullable<Run["effect"]>;

const HEAD: Record<Effect, { label: string; tone: string; icon: "check" | "x" }> = {
  executed: { label: "已执行", tone: "text-green", icon: "check" },
  changed: { label: "已生效", tone: "text-green", icon: "check" },
  unchanged: { label: "无需变更 · 原本就是这个状态", tone: "text-ink-2", icon: "check" },
};

const CARD = `mt-3 max-w-[440px] ${DECK_FRAME}`;

/** result 白名单字段 → 要素行（金额单独做 hero） */
const RESULT_ROWS: { key: string; label: string; kind: "money" | "plain" | "mono" | "date" | "time" }[] = [
  { key: "principal", label: "本金", kind: "money" },
  { key: "interest", label: "利息", kind: "money" },
  { key: "shares", label: "份额", kind: "plain" },
  { key: "nav", label: "成交净值", kind: "plain" },
  { key: "pnl", label: "本笔盈亏", kind: "money" },
  { key: "maturity_date", label: "到期日", kind: "date" },
  { key: "status_text", label: "卡片状态", kind: "plain" },
  { key: "fee", label: "手续费", kind: "money" },
  { key: "order_ref", label: "订单号", kind: "mono" },
  { key: "transaction_id", label: "银行流水", kind: "mono" },
  { key: "executed_at", label: "执行时间", kind: "time" },
];

function value(kind: (typeof RESULT_ROWS)[number]["kind"], v: string): React.ReactNode {
  if (kind === "money") return `${money(v)} 元`;
  // 到期日是澜台本地日期（不带偏移），原样显示，不拼成时间戳（接口文档 §4.2.1）
  if (kind === "date") return v;
  // 执行时间按银行时钟显示，不换算到浏览器时区（接口文档 §4.2.2）
  if (kind === "time") return <span className="font-mono text-[13px]">{bankClock(v)}</span>;
  if (kind === "mono") return <span className="font-mono text-[13px] break-all">{v}</span>;
  return v;
}

export type Receipt = { id: string; tool: string; run: Run & { effect: Effect } };

/** 计划里办成了的每一次运行（for_each 的每一项各一张） */
export function receiptsOf(plan: PlanView): Receipt[] {
  const out: Receipt[] = [];
  for (const id of plan.order.length ? plan.order : plan.nodes.map((n) => n.id)) {
    const n = plan.nodes.find((x) => x.id === id);
    for (const r of n?.runs ?? []) {
      if (n && r.effect) out.push({ id: r.key, tool: n.tool, run: { ...r, effect: r.effect } });
    }
  }
  return out;
}

/** 卡片的名字：工具名 + 状态，给读屏与「第几张」用 */
function cardLabel(tool: string, run: Receipt["run"]): string {
  return `${toolLabel(tool)} · ${HEAD[run.effect].label}`;
}

/** 卡片内容（单张时装进卡框，多张时装进一摞的顶牌） */
function ResultBody({ tool, run }: { tool: string; run: Receipt["run"] }) {
  const head = HEAD[run.effect];
  const result = run.result ?? {};
  const amount = result.amount ?? run.display.amount;
  const rows = displayRows(run.display);
  const extra = RESULT_ROWS.filter((r) => result[r.key]);
  return (
    <>
      <div className={`flex items-center gap-2 text-[14px] font-semibold ${head.tone}`}>
        <span className="grid size-5 place-items-center rounded-full border-[1.5px] border-current">
          <Icon name={head.icon} size={12} strokeWidth={2.5} />
        </span>
        {head.label}
        <span className="font-normal text-ink-3">· {toolLabel(tool)}</span>
      </div>
      {amount && (
        <div className="mt-3 text-[28px] leading-tight font-semibold tracking-[-0.02em] tabular-nums">
          ¥{money(amount)}
        </div>
      )}
      {(rows.length > 0 || extra.length > 0) && (
        <dl className="m-0 mt-4 space-y-2 border-t border-line pt-4">
          {rows.map((r) => (
            <KeyValueRow key={r.k} k={r.k}>
              {r.v}
            </KeyValueRow>
          ))}
          {extra.map((r) => (
            <KeyValueRow key={r.key} k={r.label}>
              {value(r.kind, result[r.key] ?? "")}
            </KeyValueRow>
          ))}
        </dl>
      )}
    </>
  );
}

export function ResultCard({ tool, run }: { tool: string; run: Receipt["run"] }) {
  return (
    <section aria-label={cardLabel(tool, run)} className={CARD}>
      <ResultBody tool={tool} run={run} />
    </section>
  );
}

/** 办成了的每一次运行：一张就是一张卡，两张以上叠成一摞（拖动或点圆点切换） */
export function ResultCards({ receipts }: { receipts: Receipt[] }) {
  if (receipts.length === 0) return null;
  if (receipts.length === 1) {
    const only = receipts[0]!;
    return <ResultCard tool={only.tool} run={only.run} />;
  }
  const items: DeckItem[] = receipts.map((r) => ({
    key: r.id,
    label: cardLabel(r.tool, r.run),
    body: <ResultBody tool={r.tool} run={r.run} />,
  }));
  return (
    <CardDeck
      className="mt-3"
      cardClassName={`max-w-[440px] ${DECK_FRAME}`}
      items={items}
      footer={(api) => <DeckDots label="切换执行结果" items={items} api={api} />}
    />
  );
}
