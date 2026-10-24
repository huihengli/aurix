// 计划 DAG（docs/前端设计.md §5.2）：节点按拓扑层排布（dagre），只读，没有任何"批准"按钮。
// 实线 = 依赖；虚线 = 动用资金预留（fund_from）。
import dagre from "@dagrejs/dagre";
import {
  Handle,
  Position,
  ReactFlow,
  ReactFlowProvider,
  useReactFlow,
  type Edge,
  type Node,
  type NodeProps,
} from "@xyflow/react";
import { motion } from "motion/react";
import { useEffect, useMemo } from "react";
import { spring } from "@shared/motion";
import { isTier, TierChip, tierRank } from "@shared/Tier";
import type { PlanNodeView, PlanView } from "../api";
import { NODE_STATUS, REQUIRED_LABEL, REQUIRED_TIER, toolLabel } from "../tools";

const W = 224;
const H = 116;
const FW = 150;
const FH = 52;

type StepData = { node: PlanNodeView; layer: number; focused: boolean };
type FundData = { rsv: string };

const TONE: Record<string, string> = {
  muted: "text-ink-3",
  run: "text-brand-ink",
  ok: "text-green",
  bad: "text-red",
  wait: "text-yellow",
};
const DOT: Record<string, string> = {
  muted: "bg-line-strong",
  run: "bg-brand aurix-breathe",
  ok: "bg-green",
  bad: "bg-red",
  wait: "bg-yellow",
};
/** 节点边框随执行状态轻变，完成态有确定性收束 */
const NODE_EDGE: Record<string, string> = {
  muted: "border-line",
  run: "border-brand/45",
  ok: "border-green/35",
  bad: "border-red/40",
  wait: "border-yellow/45",
};

/** 分级来源：最终分级 = max(澜台 required_action, Aurix 分级)，标明谁更严。 */
export function tierSource(n: PlanNodeView): string | null {
  if (!n.required || !isTier(n.tier)) return null;
  const bank = REQUIRED_TIER[n.required];
  if (!bank) return null;
  const a = tierRank(n.tier);
  const b = tierRank(bank);
  return a > b ? "Aurix 更严" : a < b ? "澜台更严" : "两者一致";
}

function StepNode({ data }: NodeProps<Node<StepData>>) {
  const n = data.node;
  const statuses = n.runs.length
    ? n.runs.map((r) => NODE_STATUS[r.status] ?? { label: r.status, tone: "muted" as const })
    : [NODE_STATUS.PENDING ?? { label: "待执行", tone: "muted" as const }];
  const primary = statuses[0] ?? { label: "待执行", tone: "muted" as const };
  const facts = Object.entries(n.runs[0]?.display ?? {}).slice(0, 2);
  const source = tierSource(n);
  return (
    <motion.div
      initial={{ opacity: 0, scale: 0.92, y: 8 }}
      animate={{ opacity: 1, scale: 1, y: 0 }}
      transition={{ ...spring.soft, delay: data.layer * 0.08 }}
      className={`rounded-xl border bg-surface px-3 py-2.5 shadow-card transition-colors ${
        data.focused ? "border-brand ring-2 ring-brand/25" : NODE_EDGE[primary.tone] ?? "border-line"
      }`}
      style={{ width: W }}
    >
      <Handle type="target" position={Position.Left} className="!size-1.5 !border-0 !bg-line-strong" />
      <div className="flex items-center justify-between gap-2">
        <span className="truncate text-[13px] font-semibold">{toolLabel(n.tool)}</span>
        {isTier(n.tier) && <TierChip tier={n.tier} short />}
      </div>
      <div className="mt-0.5 font-mono text-[10px] text-ink-3">
        {n.id}
        {n.for_each ? " · 逐项" : ""}
        {n.irreversible ? " · 不可撤销" : ""}
      </div>
      {facts.length > 0 && (
        <div className="mt-1.5 space-y-0.5 text-[11px] text-ink-2">
          {facts.map(([k, v]) => (
            <div key={k} className="truncate">
              <span className="text-ink-3">{k}</span> {v}
            </div>
          ))}
        </div>
      )}
      <div className="mt-1.5 flex flex-wrap items-center gap-x-2 text-[11px]">
        {statuses.map((st, i) => (
          <span key={i} className={`inline-flex items-center gap-1 ${TONE[st.tone]}`}>
            <span className={`size-1.5 rounded-full ${DOT[st.tone] ?? "bg-line-strong"}`} />
            {st.label}
          </span>
        ))}
        {n.required && <span className="text-ink-3">{REQUIRED_LABEL[n.required] ?? n.required}</span>}
        {source && <span className="text-ink-3">· {source}</span>}
      </div>
      <Handle type="source" position={Position.Right} className="!size-1.5 !border-0 !bg-line-strong" />
    </motion.div>
  );
}

function FundNode({ data }: NodeProps<Node<FundData>>) {
  return (
    <div
      className="rounded-xl border border-dashed border-brand/50 bg-brand-soft px-3 py-2 text-[12px] text-brand-ink"
      style={{ width: FW }}
    >
      <div className="font-medium">动用资金预留</div>
      <div className="font-mono text-[10px] opacity-70">{data.rsv}</div>
      <Handle type="source" position={Position.Right} className="!size-1.5 !border-0 !bg-brand" />
    </div>
  );
}

const nodeTypes = { step: StepNode, fund: FundNode };

/** 拓扑层（用于节点按层依次弹入）。依赖里出现未知节点或环时按 0 处理，不报错。 */
export function layers(plan: PlanView): Map<string, number> {
  const byId = new Map(plan.nodes.map((n) => [n.id, n]));
  const out = new Map<string, number>();
  const visit = (id: string, path: Set<string>): number => {
    const known = out.get(id);
    if (known !== undefined) return known;
    if (path.has(id)) return 0;
    path.add(id);
    const deps = (byId.get(id)?.depends_on ?? []).filter((d) => byId.has(d));
    const d = deps.length ? 1 + Math.max(...deps.map((p) => visit(p, path))) : 0;
    path.delete(id);
    out.set(id, d);
    return d;
  };
  for (const n of plan.nodes) visit(n.id, new Set());
  return out;
}

export function layout(plan: PlanView, focus: string | null) {
  const g = new dagre.graphlib.Graph();
  g.setGraph({ rankdir: "LR", nodesep: 24, ranksep: 56, marginx: 8, marginy: 8 });
  g.setDefaultEdgeLabel(() => ({}));
  const ids = new Set(plan.nodes.map((n) => n.id));
  const depth = layers(plan);
  const edges: Edge[] = [];
  for (const n of plan.nodes) {
    g.setNode(n.id, { width: W, height: H });
    for (const dep of n.depends_on) {
      if (!ids.has(dep)) continue;
      g.setEdge(dep, n.id);
      edges.push({
        id: `${dep}->${n.id}`,
        source: dep,
        target: n.id,
        style: { stroke: "var(--color-line-strong)", strokeWidth: 1.5 },
      });
    }
    if (n.fund_from) {
      const fid = `fund:${n.fund_from}`;
      g.setNode(fid, { width: FW, height: FH });
      g.setEdge(fid, n.id);
      edges.push({
        id: `${fid}->${n.id}`,
        source: fid,
        target: n.id,
        animated: true,
        style: { stroke: "var(--color-brand)", strokeDasharray: "5 4", strokeWidth: 1.5 },
      });
    }
  }
  dagre.layout(g);
  const nodes: Node[] = [];
  for (const id of g.nodes()) {
    const p = g.node(id);
    if (id.startsWith("fund:")) {
      nodes.push({ id, type: "fund", position: { x: p.x - FW / 2, y: p.y - FH / 2 }, data: { rsv: id.slice(5) } });
      continue;
    }
    const n = plan.nodes.find((x) => x.id === id);
    if (!n) continue;
    nodes.push({
      id,
      type: "step",
      position: { x: p.x - W / 2, y: p.y - H / 2 },
      data: { node: n, layer: depth.get(id) ?? 0, focused: focus === id },
    });
  }
  const height = (() => {
    if (!nodes.length) return H + 16;
    const bottom = Math.max(...nodes.map((n) => n.position.y + (n.type === "fund" ? FH : H)));
    return bottom + 16;
  })();
  return { nodes, edges, height };
}

/** 展开动画或字体加载后尺寸会变：等一帧再 fitView，避免在 0×0 时算出空视口。 */
function FitOnMount({ depsKey }: { depsKey: string }) {
  const { fitView } = useReactFlow();
  useEffect(() => {
    const fit = () => fitView({ padding: 0.12, maxZoom: 1, duration: 0 });
    let raf2 = 0;
    const raf1 = requestAnimationFrame(() => {
      raf2 = requestAnimationFrame(fit);
    });
    // 父级展开高度动画结束后再校正一次，避免中途测到被裁剪的尺寸
    const timer = window.setTimeout(fit, 320);
    return () => {
      cancelAnimationFrame(raf1);
      cancelAnimationFrame(raf2);
      window.clearTimeout(timer);
    };
  }, [depsKey, fitView]);
  return null;
}

export function PlanDag({
  plan,
  focus = null,
  onNode,
}: {
  plan: PlanView;
  focus?: string | null;
  onNode?: (id: string) => void;
}) {
  const { nodes, edges, height } = useMemo(() => layout(plan, focus), [plan, focus]);
  const boxHeight = Math.min(Math.max(height, 150), 420);
  return (
    <div
      style={{ height: boxHeight, width: "100%", minWidth: 280 }}
      className="overflow-hidden rounded-xl bg-canvas"
    >
      <ReactFlowProvider>
        <FitOnMount depsKey={`${plan.nodes.length}:${boxHeight}:${focus ?? ""}`} />
        <ReactFlow
          nodes={nodes}
          edges={edges}
          nodeTypes={nodeTypes}
          fitView
          fitViewOptions={{ padding: 0.12, maxZoom: 1 }}
          minZoom={0.2}
          nodesDraggable={false}
          nodesConnectable={false}
          elementsSelectable={false}
          zoomOnScroll={false}
          zoomOnDoubleClick={false}
          panOnScroll
          preventScrolling={false}
          onNodeClick={(_, n) => onNode?.(n.id)}
        />
      </ReactFlowProvider>
    </div>
  );
}
