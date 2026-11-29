// 工具名 → 中文显示名（只用于展示；判定全在后端）。不在表里的原样显示。
const LABELS: Record<string, string> = {
  get_me: "查询身份",
  get_balance: "查询余额",
  get_bank_time: "银行时间",
  list_accounts: "账户列表",
  list_transactions: "交易明细",
  list_payees: "收款人列表",
  resolve_payee_by_phone: "手机号查收款人",
  add_payee: "添加收款人",
  remove_payee: "删除收款人",
  update_payee_alias: "修改备注名",
  precheck_transfer_risk: "转账风险预检",
  prepare_transfer: "转账",
  list_cards: "卡片列表",
  get_card: "卡片详情",
  freeze_card: "紧急冻结",
  prepare_card_unfreeze: "解冻卡片",
  prepare_card_report_loss: "挂失卡片",
  prepare_card_reissue: "补发新卡",
  prepare_card_apply: "申请新卡",
  prepare_card_controls: "调整交易开关",
  close_card_controls: "关闭交易开关",
  prepare_card_limits: "调整卡片额度",
  lower_card_limits: "调低卡片额度",
  prepare_account_limits: "调整账户额度",
  lower_account_limits: "调低账户额度",
  list_mandates: "代扣协议",
  prepare_mandate_cancel: "取消代扣",
  list_merchants: "商户列表",
  prepare_merchant_payment: "商户支付",
  list_deposit_products: "定期产品",
  list_deposit_holdings: "定期持有",
  prepare_deposit: "存入定期",
  prepare_early_withdraw: "提前支取",
  list_wealth_products: "理财产品",
  list_wealth_holdings: "理财持仓",
  get_risk_profile: "风险测评结果",
  get_risk_questionnaire: "风险测评问卷",
  prepare_wealth_subscribe: "申购理财",
  prepare_wealth_redeem: "赎回理财",
  get_events: "银行事件",
  get_operation: "查询操作",
  cancel_operation: "撤销操作",
  // Aurix 本地数据（记忆、提醒、固定收入、自动存钱）：卡片与节点上不能出现裸工具名
  reserve_list: "资金预留",
  reserve_create: "创建资金预留",
  reserve_release: "释放资金预留",
  remember_relation: "记住关系",
  remember_preference: "记住偏好",
  forget_memory: "忘掉记忆",
  schedule_create: "设置定时提醒",
  income_create: "创建收入",
  aa_track: "跟踪 AA 收款",
  trigger_list: "提醒与跟踪",
  trigger_cancel: "取消提醒",
  savings_list: "存钱计划",
  savings_create: "创建存钱计划",
  savings_adjust: "调整存钱计划",
  savings_cancel: "停用存钱计划",
};

export function toolLabel(tool: string): string {
  if (LABELS[tool]) return LABELS[tool];
  if (tool.startsWith("reserve_")) return "资金预留";
  if (tool.startsWith("memory_")) return "长期记忆";
  if (tool.startsWith("trigger_")) return "定时提醒";
  if (tool.startsWith("income_")) return "固定收入";
  if (tool.startsWith("savings_")) return "存钱计划";
  return tool;
}

// 节点状态（graph/state.py NodeStatus）的固定文案
export const NODE_STATUS: Record<string, { label: string; tone: "muted" | "run" | "ok" | "bad" | "wait" }> = {
  PENDING: { label: "待执行", tone: "muted" },
  PREPARED: { label: "已提交银行", tone: "run" },
  CONFIRMING: { label: "等待确认", tone: "wait" },
  DONE: { label: "已完成", tone: "ok" },
  BLOCKED: { label: "被银行拦截", tone: "bad" },
  REJECTED: { label: "你已拒绝", tone: "bad" },
  CANCELLED: { label: "已中断", tone: "muted" },
  EXPIRED: { label: "已过期", tone: "bad" },
  FAILED: { label: "失败", tone: "bad" },
  SKIPPED: { label: "已跳过", tone: "muted" },
  COMPENSATED: { label: "已撤回", tone: "muted" },
  AWAIT_BANK_UI: { label: "待在澜台确认", tone: "wait" },
  SUSPENDED: { label: "已挂起", tone: "wait" },
};

export const PLAN_STATUS: Record<string, string> = {
  VALIDATED: "已通过校验",
  AWAIT_PLAN_APPROVAL: "等待你批准计划",
  RUNNING: "执行中",
  AWAIT_CONFIRM: "等待确认",
  SUSPENDED: "已挂起",
  SUCCEEDED: "全部完成",
  PARTIAL: "部分完成",
  FAILED: "未完成",
  CANCELLED: "已取消",
  HANDED_OFF: "已转人工",
};

export const REQUIRED_LABEL: Record<string, string> = {
  confirm: "银行要求：确认",
  otp: "银行要求：验证码",
  block: "银行：拦截",
};

// 澜台 required_action 对应的分级，用来标明"谁更严"
export const REQUIRED_TIER: Record<string, "yellow" | "red"> = { confirm: "yellow", otp: "red", block: "red" };
