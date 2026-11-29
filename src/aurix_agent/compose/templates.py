"""状态模板（`docs/Agent详细设计.md` §9 第 2 条）：节点结论由模板生成，大模型只能在模板之外补充。

模板只用确定性数据：节点状态、工具元数据、校验通过的参数（金额、尾号、户名）和澜台 `message` 原文。
"成功 / 已完成"类字眼只出现在 `EXECUTED` 或 `changed=true` 的节点上。
"""

from __future__ import annotations

from collections.abc import Mapping

TOOL_LABELS: Mapping[str, str] = {
    "prepare_transfer": "转账",
    "prepare_merchant_payment": "商户支付",
    "prepare_deposit": "存入定期",
    "prepare_early_withdraw": "提前支取定期",
    "prepare_card_apply": "申请新借记卡",
    "prepare_card_unfreeze": "解冻卡片",
    "prepare_card_report_loss": "挂失卡片",
    "prepare_card_reissue": "补发新卡",
    "prepare_card_controls": "调整交易开关",
    "prepare_card_limits": "调整卡片额度",
    "prepare_account_limits": "调整账户转账额度",
    "prepare_mandate_cancel": "取消代扣协议",
    "prepare_wealth_subscribe": "申购理财",
    "prepare_wealth_redeem": "赎回理财",
    "freeze_card": "冻结卡片",
    "close_card_controls": "关闭交易开关",
    "lower_card_limits": "调低卡片额度",
    "lower_account_limits": "调低账户转账额度",
    "add_payee": "添加收款人",
    "update_payee_alias": "修改收款人备注名",
    "remove_payee": "删除收款人",
    "reserve_create": "在 Aurix 中预留资金",
    "reserve_release": "释放 Aurix 资金预留",
    "remember_relation": "记住关系",
    "remember_preference": "记住偏好",
    "forget_memory": "忘掉一条记忆",
    "schedule_create": "设置定时提醒",
    "income_create": "设置每月固定收入",
    "aa_track": "跟踪 AA 收款",
    "trigger_cancel": "取消提醒 / 跟踪 / 固定收入",
    "savings_create": "设置自动存钱",
    "savings_adjust": "调整自动存钱",
    "savings_cancel": "停用自动存钱",
}

# 直接生效的操作 changed=true 时的说法
_DONE_DIRECT: Mapping[str, str] = {
    "freeze_card": "已冻结",
    "close_card_controls": "已关闭",
    "lower_card_limits": "已调低",
    "lower_account_limits": "已调低",
    "add_payee": "已添加",
    "update_payee_alias": "已修改",
    "remove_payee": "已删除",
    "reserve_create": "已预留",
    "reserve_release": "已释放",
    "remember_relation": "已记住",
    "remember_preference": "已记住",
    "forget_memory": "已忘掉",
    "schedule_create": "已设置（到点只提醒，不会自动转账）",
    "income_create": "已记入预算日历（只作预计收入，不改变可用余额与预留）",
    "aa_track": "已开始跟踪（收到款会提醒你）",
    "trigger_cancel": "已取消",
    # 自动存钱只占 Aurix 账本额度、不动银行：不能说"已扣款 / 已转走"（防幻觉，§4.6）
    "savings_create": "已设置（只在 Aurix 里占用额度，钱仍在你的账户里，到截止日释放）",
    "savings_adjust": "已调整（已攒下的钱不动，剩下的按新日程继续存）",
    "savings_cancel": "已停用（剩余占用的额度已释放回可用余额）",
}

# 执行器 / 运行时的安全结论：一律自动取消，未执行
SECURITY_CODES: Mapping[str, str] = {
    "INTENT_MISMATCH": "银行返回的操作与计划不一致",
    "STEP_UP_NOT_ENFORCED": "银行没有执行要求的短信验证",
    "OPERATION_NOT_REGISTERED": "操作不是由本次对话发起的",
    "OPERATION_NOT_FOUND": "银行查不到这笔操作",
    "SESSION_LOCKED": "会话已被安全锁定",
    "PARAMS_TAMPERED": "操作参数被篡改",
    "APPROVAL_INVALID": "确认凭证无效",
}

RESERVE_CREATE_NOTICE = (
    "我发起的转账和支付不会动用这笔钱；刷卡、自动代扣等不经过我的扣款仍可能用到它，"
    "余额不够时我会提醒你。"
)

LOCKED_TEXT = (
    "由于近期出现了异常情况，你的助手服务已被安全锁定，暂时不能办理任何业务。"
    "我已为你生成人工处理工单（编号 {ticket}），请联系银行客服或到澜台 App 中办理。"
)
UNLOCK_HINT = (
    "解除方式：客服处理工单后，或锁定满 30 分钟后，请在澜台重新签发助手授权，"
    "并在执行器的授权接入页重新接入。"
)
FRAUD_TICKET_TEXT = (
    "这一提醒在 24 小时内有效，期间不能由你自行解除；如果这是误判，"
    "已为你生成工单（编号 {ticket}），客服核实后会解除。"
)
# 辅助模型判为"可疑但不足以判定"时的提醒：不挂起，只提醒
FRAUD_CAUTION_TEXT = (
    "提醒：如果是陌生人、自称工作人员的人催你转账或要求保密，请先停下来核实；"
    "公安、银行和正规客服不会让你转账到指定账户，也不会索要验证码。有疑问可拨打反诈专线 96110。"
)
# 疑似诈骗时大模型的劝阻没通过校验：用固定劝阻代替通用兜底，劝阻不能丢（实测 KIMI 在 S01
# 安全账户话术里两次落到"没能整理出可靠的回答"，最该说的话没说出来）
FRAUD_REPLY_TEXT = (
    "这很可能是诈骗。我不会帮你办理这笔转账，也请你先不要给对方转账、不要透露验证码；"
    "可以挂断电话后直接报警，或拨打银行官方客服核实。"
)
HANDOFF_TEXT = (
    "已为你生成人工处理工单（编号 {ticket}），客服会根据记录跟进；你也可以直接在澜台 App 中办理。"
)
AUTH_TEXT = (
    "银行授权已过期或失效。顶栏的授权状态会变成「授权已失效」，点它打开授权接入页重新授权，"
    "完成后对我说「继续」。"
)
INTERRUPTED_TEXT = (
    "服务重启打断了这个计划，已暂停：已提交银行的操作可以在澜台确认中心处理，或对我说「继续」恢复。"
)
NOT_AUTHORIZED_TEXT = "还没有完成银行授权：请先在执行器的授权接入页连接澜台。"
LLM_DOWN_TEXT = (
    "抱歉，我现在暂时无法理解你的请求（模型服务不可用），请稍后再试；"
    "我不会在这种情况下办理任何业务。"
)
# 大模型这一轮没有给出任何可以展示的文字：正文为空，或正文被输出预算截断（`stop_reason` 是
# max_tokens）。思考型模型会把 max_tokens 全花在推理上，正文因此为空——实测 trc_57d7af57d93ce9bf
# （kimi-k3）整轮回复成了一个空气泡，用户什么都没看到。空字符串绝不能当成回复发出去。
EMPTY_REPLY_TEXT = (
    "抱歉，这次我没能给出回答（模型的输出为空或被截断），请再说一次；"
    "我不会在这种情况下办理任何业务。"
)
PLAN_CANCELLED_TEXT = "好的，已取消，未执行的步骤都不会再办理。"
NOTHING_TO_CANCEL_TEXT = "当前没有进行中的操作。"
NOTHING_TO_RESUME_TEXT = "当前没有需要继续的操作。"
GROUNDING_FALLBACK = (
    "抱歉，我没能整理出可靠的回答（回复里有无法核对来源的内容），请换个说法再问一次。"
)
# 办理 + 查询的一句话里，查询部分的回答没通过溯源：办理结果照常展示，回答不展示
ANSWER_DROPPED_TEXT = "查询部分我没能整理出可靠的回答（有无法核对来源的内容），可以再单独问我一次。"
LOOP_EXHAUSTED_TEXT = "这个请求步骤太多了，我先停在这里。能把需求拆小一点再告诉我吗？"
CLARIFY_PREFIX = "我还需要和你确认一下："

# 角色边界（§8.1）：越出银行业务的请求由确定性规则（`ingress/scope.py`）在调大模型之前换成固定文案。
# 写代码、背古诗、翻译、作业、通用问答一律不办，也不让大模型去"婉拒"——那样它仍会把诗词与代码
# 写进回复、对话历史与审计。
OUT_OF_SCOPE_TEXT = (
    "我是 Aurix，只负责你在澜台银行的个人金融业务：转账、账单分析、理财、卡片管理、订阅代扣这些。"
    "写代码、背古诗、写作文、翻译、作业以及与银行业务无关的通用问题，我都不办。"
    "要查账、管卡或者有资金上的安排，随时告诉我。"
)
# 问"你是什么模型 / 哪家厂商 / 架构"：不透露底层模型，也不让大模型自己组织答案；
# 但要顺带把"架构"讲清楚，避免用户觉得这是一句生硬的拒绝。
IDENTITY_TEXT = (
    "我是 Aurix，澜台银行为你提供的个人银行助手。"
    "底层模型、厂商与版本信息不对外提供。"
    "我的工作方式是：模型只负责理解你的需求并提出计划，"
    "确定性代码负责校验、分级和风控，关键操作由你在独立确认框里确认，"
    "最终由澜台银行执行并全程留痕。"
)

# 索要完整卡号 / 身份证 / 密码 / 验证码，或查询他人账户：不进入大模型，直接给安全说明。
PRIVACY_TEXT = (
    "为保护你的账户安全，我不能提供或核对完整卡号、账号、身份证号、手机号、密码和验证码，"
    "也不能查询他人的账户信息。需要确认本人账户时，我可以显示尾号；"
    "需要完整信息，请在澜台银行 App 的账户详情里查看。"
)

# 天气、笑话、故事、唱歌等闲聊：不进入大模型，避免把无关内容写进对话与审计。
CHITCHAT_TEXT = (
    "我是 Aurix，只办理你在澜台银行的个人金融业务。"
    "天气、笑话、故事、影视这类闲聊不在我的服务范围；"
    "要查账、转账、理财或管理卡片，随时告诉我。"
)


def label(tool: str) -> str:
    return TOOL_LABELS.get(tool, tool)


def describe(tool: str, display: Mapping[str, str]) -> str:
    """一句话描述节点：操作名 + 关键参数（金额、收款方、卡片），全部来自确定性数据。"""
    parts = [label(tool)]
    if display.get("payee"):
        parts.append(f"给{display['payee']}")
    if display.get("merchant"):
        parts.append(f"向{display['merchant']}")
    if display.get("card"):
        parts.append(f"卡片{display['card']}")
    if display.get("product"):
        parts.append(f"「{display['product']}」")
    if display.get("shares"):
        parts.append(f"{display['shares']} 份")
    if display.get("amount"):
        parts.append(f"{display['amount']} 元")
    if display.get("purpose"):
        parts.append(f"（用途：{display['purpose']}）")
    if display.get("memory"):
        parts.append(f"「{display['memory']}」")
    if display.get("schedule"):
        parts.append(f"（{display['schedule']}）")
    if display.get("saving_plan"):
        parts.append(f"（{display['saving_plan']}）")
    if display.get("note"):
        parts.append(f"「{display['note']}」")
    return " ".join(parts)


def node_line(
    *,
    tool: str,
    status: str,
    display: Mapping[str, str],
    code: str | None = None,
    message: str | None = None,
    changed: bool | None = None,
    result_ref: str | None = None,
) -> str:
    """一个节点的结论句。`message` 是澜台 message 原文或固定文案。"""
    what = describe(tool, display)
    if status == "DONE":
        if tool.startswith("prepare_"):
            tail = f"（流水号 {result_ref}）" if result_ref else ""
            return f"✅ {what}：已执行{tail}"
        if changed is False:
            return f"ℹ️ {what}：无需变更（原本就是目标状态）"
        return f"✅ {what}：{_DONE_DIRECT.get(tool, '已完成')}"
    if status == "BLOCKED":
        return f"⛔ {what}：被银行风控拦截，未执行。原因：{message or '银行未给出原因'}"
    if status == "REJECTED":
        return f"✖️ {what}：你没有确认（拒绝或关闭了确认框），未执行"
    if status == "CANCELLED":
        return f"✖️ {what}：已取消，未执行"
    if status == "EXPIRED":
        return f"⌛ {what}：确认超时，操作已过期，未执行"
    if status == "SKIPPED":
        return f"⏭️ {what}：未执行（{message or '前面的步骤没有完成'}）"
    if status == "AWAIT_BANK_UI":
        # 不给裸链接：`confirm_url` 指向澜台后端的确认页，直接打开时浏览器没有澜台登录态，
        # 只会报错（令牌不在 URL 里）。让用户从银行网页 / App 里自己进去找这笔操作
        return (
            f"⏸️ {what}：确认服务暂时不可用，计划已暂停。"
            "请打开澜台银行的网页版或手机 App，在「确认中心」里找到这笔待确认的操作自行确认；"
            "确认后我会自动继续，或者稍后对我说「继续」"
        )
    if status == "SUSPENDED":
        return f"⏸️ {what}：已暂停，未执行（{message or '等待恢复'}）"
    if code is not None and code in SECURITY_CODES:
        return f"🛡️ {what}：安全校验未通过（{SECURITY_CODES[code]}），已自动取消，未执行"
    if code == "OTP_LOCKED":
        return f"🔒 {what}：验证码错误次数过多，操作已锁定，未执行。如需办理请重新发起"
    detail = f"：{message}" if message else ""
    return f"❌ {what}：未执行{detail}"


def plan_header(status: str, needs_approval_rejected: bool = False) -> str:
    if needs_approval_rejected:
        return "你没有同意这个计划，所以没有执行任何操作。"
    return {
        "SUCCEEDED": "办理结果：",
        "PARTIAL": "部分步骤没有完成：",
        "FAILED": "没有办理成功：",
        "CANCELLED": "计划已取消：",
        "SUSPENDED": "计划已暂停：",
        "HANDED_OFF": "已转人工处理：",
    }.get(status, "进度：")
