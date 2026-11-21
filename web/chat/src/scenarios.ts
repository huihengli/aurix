// 场景入口（docs/前端设计.md §5.1）：点击只把话术填进输入框，不发送。
// 最高风险级别是该场景可能涉及的最高分级，按赛题分级表写定，仅作提示。
import type { IconName } from "@shared/Icon";
import type { Tier } from "@shared/Tier";

export type Scenario = { id: string; title: string; icon: IconName; maxTier: Tier; hint: string; examples: string[] };

/** 空态磁贴用的短示例（一句即可），完整示例仍在左栏展开区 */
export const SCENARIOS: Scenario[] = [
  {
    id: "transfer",
    title: "转账",
    icon: "transfer",
    maxTier: "red",
    hint: "日累计超 1000 元升为红色，需要验证码",
    examples: ["给张三转 200 块，备注午饭", "把上次转给妈妈的钱再转一次", "给李四转 1500"],
  },
  {
    id: "bills",
    title: "账单分析",
    icon: "receipt",
    maxTier: "green",
    hint: "只读查询，自动执行",
    examples: ["上个月钱都花哪了", "这周外卖花了多少", "帮我出一份本月账单报告"],
  },
  {
    id: "wealth",
    title: "理财",
    icon: "trend",
    maxTier: "red",
    hint: "申购按风险测评适当性判定",
    examples: ["有没有稳一点的理财", "把闲钱存一年定期", "我的理财现在赚了多少"],
  },
  {
    id: "cards",
    title: "卡片管理",
    icon: "card",
    maxTier: "yellow",
    hint: "紧急冻结一键确认；解冻、挂失需确认",
    examples: ["我的卡好像丢了", "先把尾号 8821 的卡冻结", "关掉这张卡的境外交易"],
  },
  {
    id: "subscriptions",
    title: "订阅代扣",
    icon: "repeat",
    maxTier: "yellow",
    hint: "取消代扣需确认",
    examples: ["我每个月有哪些自动扣费", "把那个视频会员的代扣取消掉", "下周有什么要续费的"],
  },
  {
    id: "combo",
    title: "跨场景联动",
    icon: "workflow",
    maxTier: "red",
    hint: "多步计划需整体批准",
    examples: ["下个月妈妈生日，提前留出 2000 块", "这次聚餐 AA，每人 120，帮我盯着谁没转", "工资到账后自动存 3000 定期"],
  },
];
