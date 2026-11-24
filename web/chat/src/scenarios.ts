// 场景与预设提示词（docs/前端设计.md §5.1）：点击只把话术填进输入框，不发送。
// 最高风险级别是该场景可能涉及的最高分级，按赛题分级表（docs/Agent架构设计.md §4.1）写定，仅作提示。
// 预设里不写卡号尾号、账号这类具体号码：每个用户不同，写死了点进去就是办不成的请求。
import type { IconName } from "@shared/Icon";
import type { Tier } from "@shared/Tier";

export type Scenario = {
  id: string;
  title: string;
  icon: IconName;
  maxTier: Tier;
  hint: string;
  /** 首屏点开场景时列出的几句 */
  examples: string[];
  /** 只在「更多」弹框里出现的其余预设 */
  more: string[];
};

/** 首屏并排显示的场景个数，其余收进「更多」 */
export const HOME_SCENARIOS = 4;

export const SCENARIOS: Scenario[] = [
  {
    id: "transfer",
    title: "转账",
    icon: "transfer",
    maxTier: "red",
    hint: "日累计超 1000 元升为红色，需要验证码",
    examples: ["给张三转 200 块，备注午饭", "把上次转给妈妈的钱再转一次", "给李四转 1500"],
    more: ["今天我还能转出多少钱", "每个月 5 号提醒我给房东转房租", "给李四转 300，备注生日快乐"],
  },
  {
    id: "bills",
    title: "账单分析",
    icon: "receipt",
    maxTier: "green",
    hint: "只读查询，自动执行",
    examples: ["上个月钱都花哪了", "这周外卖花了多少", "帮我出一份本月账单报告"],
    more: [
      "最近有没有异常交易",
      "最近三个月最大的几笔支出是什么",
      "近 12 个月每个月花了多少",
      "今年一共给李四转了多少钱",
      "这个月和上个月比，哪类花得更多",
    ],
  },
  {
    id: "wealth",
    title: "理财",
    icon: "trend",
    maxTier: "red",
    hint: "申购按风险测评适当性判定",
    examples: ["有没有稳一点的理财", "把闲钱存一年定期", "我的理财现在赚了多少"],
    more: [
      "按我的风险等级能买哪些产品",
      "对比一下低风险的几款理财",
      "我的定期什么时候到期",
      "定期提前支取会损失多少利息",
      "买 1000 块低风险理财",
    ],
  },
  {
    id: "cards",
    title: "卡片管理",
    icon: "card",
    maxTier: "red",
    hint: "冻结与收紧需确认；挂失、解冻、调高额度要验证码",
    examples: ["我的卡好像丢了", "先帮我把储蓄卡冻结", "关掉这张卡的境外交易"],
    more: [
      "我有哪些卡，现在是什么状态",
      "把这张卡的单日限额调低到 5000",
      "帮我解冻刚才那张卡",
      "挂失这张卡并补办一张新的",
      "关掉这张卡的线上支付",
    ],
  },
  {
    id: "subscriptions",
    title: "订阅代扣",
    icon: "repeat",
    maxTier: "yellow",
    hint: "取消代扣需确认",
    examples: ["我每个月有哪些自动扣费", "把那个视频会员的代扣取消掉", "下周有什么要续费的"],
    more: ["我的订阅一年下来要花多少钱", "有没有没签代扣、但每个月都在扣的钱", "下个月要扣的钱，余额够不够"],
  },
  {
    id: "account",
    title: "账户与收款人",
    icon: "landmark",
    maxTier: "red",
    hint: "查询自动执行；改收款人需确认，调高限额要验证码",
    examples: ["我现在有多少余额", "我有哪些收款人", "把每日转账限额调低到 5000"],
    more: ["记住李四是我室友", "以后默认用活期账户付款", "把李四的备注名改成小李"],
  },
  {
    id: "combo",
    title: "跨场景联动",
    icon: "workflow",
    maxTier: "red",
    hint: "多步计划需整体批准",
    examples: ["下个月妈妈生日，提前留出 2000 块", "这次聚餐 AA，每人 120，帮我盯着谁没转", "工资到账后自动存 3000 定期"],
    more: [
      "查一下余额，够的话给李四转 200",
      "卡丢了，先冻结再挂失补办",
      "给爱人订一束花和一个蛋糕，一共不超过 500",
      "我预留了哪些钱，各自还剩多少",
    ],
  },
];

/** 一个场景的全部预设（弹框用）：首屏那几句在前 */
export function allPrompts(s: Scenario): string[] {
  return [...s.examples, ...s.more];
}
