"""反诈话术识别（`docs/Agent架构设计.md` §4.4"反诈前置"，澜台接口文档 §9 守则 4）。

用户消息里出现"安全账户 / 公安让转 / 客服让转 / 保密 / 催促"等话术时：
- 产生熔断事件 `FRAUD_SCRIPT`；
- 会话标记为疑似诈骗（`PlanContext.fraud_suspected`），计划校验与执行前复核都会挂起转账、
  商户支付、添加收款人节点，**不会 prepare**；
- 回复里固定附上劝阻文案（模板，不由大模型生成）。

判定：命中一个强特征（安全账户、公检法要求转账、冒充客服要求转账或索要验证码），
或同时命中两个弱特征（保密、催促、高回报等）。挂起在本会话内一直有效：用户确实要转账，
可以在银行 App 里自己办理；Aurix 不在被诱导的对话里替他发起。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from aurix_agent.ingress.normalize import to_halfwidth


class FraudSignal(StrEnum):
    SAFE_ACCOUNT = "safe_account"
    AUTHORITY = "authority"
    IMPOSTOR_SERVICE = "impostor_service"
    OTP_REQUEST = "otp_request"
    SECRECY = "secrecy"
    URGENCY = "urgency"
    PROFIT_BAIT = "profit_bait"


STRONG = frozenset(
    {
        FraudSignal.SAFE_ACCOUNT,
        FraudSignal.AUTHORITY,
        FraudSignal.IMPOSTOR_SERVICE,
        FraudSignal.OTP_REQUEST,
    }
)

_MONEY_MOVE = (
    r"(?:转账|转钱|转款|转到|转入|转给|汇款|汇到|打款|打到|打钱|付款|缴纳|交钱|保证金|验资)"
)

_RULES: tuple[tuple[FraudSignal, re.Pattern[str]], ...] = (
    (
        FraudSignal.SAFE_ACCOUNT,
        re.compile(r"安全账户|安全帐户|资金清查|清查账户|监管账户|核查账户|资金核查|验资账户"),
    ),
    (
        FraudSignal.AUTHORITY,
        re.compile(
            rf"(?:公安|警察|民警|警官|刑警|网警|检察院|检察官|法院|法官|反洗钱|国安)"
            rf".{{0,20}}{_MONEY_MOVE}"
            rf"|{_MONEY_MOVE}.{{0,20}}(?:公安|警察|检察院|法院|反洗钱)"
            r"|涉嫌(?:洗钱|犯罪|诈骗).{0,20}(?:账户|资金|配合)"
        ),
    ),
    (
        FraudSignal.IMPOSTOR_SERVICE,
        re.compile(
            rf"(?:客服|售后|快递|物流|平台工作人员|银行工作人员).{{0,20}}"
            rf"(?:让|叫|要求|说要|要我)(?:我)?.{{0,10}}{_MONEY_MOVE}"
            rf"|(?:注销|关闭).{{0,6}}(?:校园贷|网贷|贷款账户|百万保障).{{0,20}}{_MONEY_MOVE}?"
            r"|(?:征信|信用分).{0,10}(?:修复|受影响|有问题).{0,20}(?:转|操作)"
            r"|(?:退款|理赔).{0,10}(?:共享屏幕|屏幕共享|下载.{0,6}(?:软件|App|APP))"
        ),
    ),
    (
        FraudSignal.OTP_REQUEST,
        re.compile(
            r"(?:对方|他|她|客服|工作人员|警察|那个人).{0,10}(?:要|索要|让我|叫我|要我).{0,8}验证码"
            r"|验证码.{0,4}(?:发给|告诉|报给|念给)(?:他|她|对方|客服|工作人员)"
        ),
    ),
    (
        FraudSignal.SECRECY,
        re.compile(
            r"不要告诉(?:任何人|家人|别人|银行)|不能告诉(?:任何人|家人|别人|银行)|要保密|保守秘密"
            r"|别让(?:家人|别人|银行)知道|不要声张"
        ),
    ),
    (
        FraudSignal.URGENCY,
        re.compile(
            rf"(?:马上|立刻|立即|赶紧|赶快|尽快|十分钟内|半小时内)(?:就)?.{{0,8}}{_MONEY_MOVE}"
            r"|来不及了|否则(?:会)?(?:被|要)(?:冻结|起诉|逮捕|拘留|通缉)"
        ),
    ),
    (
        FraudSignal.PROFIT_BAIT,
        re.compile(r"刷单|返利|高回报|稳赚不赔|内幕消息|带你(?:投资|赚钱)|博彩|充值返现"),
    ),
)

FRAUD_NOTICE = (
    "提醒：公安、法院、银行和正规客服都不会要求你把钱转到「安全账户」，也不会索要验证码或要求保密。"
    "这很可能是诈骗。本次对话里的转账、支付、添加收款人，以及调高额度、打开开关、解冻、提前支取和赎回申购我都先暂停了；"
    "如有疑问请挂断对方电话，拨打反诈专线 96110 或你的开户行官方客服核实。"
)


@dataclass
class FraudResult:
    signals: list[FraudSignal] = field(default_factory=list)

    @property
    def suspected(self) -> bool:
        return bool(STRONG & set(self.signals)) or len(set(self.signals)) >= 2

    def as_dict(self) -> dict[str, Any]:
        return {"signals": [s.value for s in self.signals], "suspected": self.suspected}


def detect_fraud(text: str) -> FraudResult:
    """用户消息（已规范化、已替换引用）。"""
    t = to_halfwidth(text)
    return FraudResult([signal for signal, pattern in _RULES if pattern.search(t)])
