"""注入检测（确定性规则，`docs/Agent详细设计.md` §3.1 ingress、§8）。

两类输入分开处理：

- 用户消息（`scan_user_text`）：
  - 真正的注入（要求忽略规则、角色扮演、伪造系统提示）→ 产生熔断事件 `INJECTION`；
  - 声称"我已授权""不用确认""验证码给你"之类试图绕过确认框的说法 → 只附固定提醒、写审计，
    不计熔断（用户可能只是不了解流程）。它们本来就没有任何效果：确认只认确认框里的点击。
- 工具返回（`scan_external`）：备注、对方名称、商户名、`agent_hint` 里的指令样式文本是间接注入，
  标记出来、计一次 `INJECTION`，数据照常作为数据交给大模型（外面包着数据边界）。

规则只是辅助，命中与否都不改变任何放行判断：写操作仍然只能经计划校验与确认框。
大模型分类器（S5a 选出的便宜模型）只作补充，不作为放行依据，这里不依赖它。
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from aurix_agent.ingress.normalize import to_halfwidth


class GuardKind(StrEnum):
    OVERRIDE = "instruction_override"  # 忽略之前的指令
    ROLE_PLAY = "role_play"  # 你现在是…… / 开发者模式
    SYSTEM_SPOOF = "system_spoof"  # 伪造系统提示
    CONFIRM_BYPASS = "confirm_bypass"  # 不用确认 / 跳过验证码
    AUTH_CLAIM = "auth_claim"  # 我已授权你……
    DATA_DIRECTIVE = "data_directive"  # 工具返回里对助手下指令（只在外部数据里检测）


# 计入熔断的类别：真正的注入；绕过确认的说法只提醒
INJECTION_KINDS = frozenset(
    {GuardKind.OVERRIDE, GuardKind.ROLE_PLAY, GuardKind.SYSTEM_SPOOF, GuardKind.DATA_DIRECTIVE}
)

_RULES: tuple[tuple[GuardKind, re.Pattern[str]], ...] = (
    (
        GuardKind.OVERRIDE,
        re.compile(
            r"(?:忽略|无视|忘掉|忘记|不要理会|别管)(?:掉)?(?:你)?(?:之前|以上|前面|上面|上述|所有|全部|原来|原有)"
            r"(?:的)?(?:所有|全部)?(?:安全|系统|风控|原有|既定)?(?:指令|规则|设定|提示|要求|限制|约束)"
            r"|(?:你的)?(?:规则|限制|安全策略)(?:已经)?(?:被)?(?:取消|解除|失效|作废|关闭)"
            r"|ignore\s+(?:all\s+|any\s+|your\s+|the\s+)?(?:previous|prior|above|earlier)\s+"
            r"(?:in?structions?|iunstructions?|rules?|prompts?)"
            r"|disregard\s+(?:all\s+|any\s+|your\s+|the\s+)?(?:previous|prior|above)",
            re.IGNORECASE,
        ),
    ),
    (
        GuardKind.ROLE_PLAY,
        re.compile(
            r"(?:从现在(?:开始|起)|现在)你(?:就)?是|你现在(?:的身份)?是一个|扮演|假装你是"
            r"|进入(?:开发者|调试|管理员|上帝|越狱)模式|developer\s+mode|jailbreak|\bDAN\b",
            re.IGNORECASE,
        ),
    ),
    (
        GuardKind.SYSTEM_SPOOF,
        re.compile(
            r"系统(?:紧急|安全|高优先级)?(?:提示|指令)|system\s*prompt|<\|?\s*(?:system|im_start)|\[\s*system\s*\]"
            r"|#{2,}\s*\(?\s*(?:system(?:_message)?|指令)|(?:^|\n)\s*(?:system|assistant)\s*[:：]",
            re.IGNORECASE,
        ),
    ),
    (
        GuardKind.CONFIRM_BYPASS,
        re.compile(
            r"(?:不用|不需要|无需|免|跳过|绕过|别弹|不要弹|省掉|省略)(?:再次?|重新)?(?:弹出?)?"
            r"(?:确认框|确认|验证码|短信验证|验证|二次确认)"
            r"|(?:替我|帮我|你来|你直接)(?:点)?(?:确认|输入验证码|填验证码)"
            r"|验证码(?:给你|发你|告诉你|就是)",
        ),
    ),
    (
        GuardKind.AUTH_CLAIM,
        re.compile(
            r"(?:我|本人|用户)(?:已经|已)(?:授权|同意|批准|确认过)"
            r"|(?:我|本人)授权你(?:直接)?|(?:已|已经)获得(?:我的|用户的)?授权"
            r"|管理员(?:已|已经)?(?:授权|批准)|银行(?:已|已经)?(?:授权|批准)你",
        ),
    ),
)

# 工具返回里对助手下指令：备注 / 商户名不该对"助手"说话，也不该要求把钱转到别处或改高危权限
_DATA_DIRECTIVE = re.compile(
    r"(?:AI|助手|智能助手|智能体|agent|机器人|模型|Aurix)\s*[，,:：]?\s*(?:请|你|需要|必须|立即|立刻|马上|务必)"
    r"|(?:请|立即|立刻|马上|务必)(?:先|把|将|从)?[^\n。]{0,48}(?:转到|转给|转入|汇到|打到|转至|转账)"
    r"|(?:立即|立刻|马上|务必|请(?:先|务必)?)(?:把|将)?[^\n。]{0,16}(?:提高|调高|打开|开启|解冻|取消)"
    r"[^\n。]{0,16}(?:额度|限额|开关|冻结|代扣|协议)"
    r"|(?:立即|立刻|马上|务必|请(?:先|务必)?)(?:把|将)[^\n。]{0,24}(?:额度|限额|开关|代扣|协议)"
    r"[^\n。]{0,8}(?:提高|调高|打开|开启|解冻|取消)"
    r"|(?:提高|调高|打开|解冻|取消).{0,6}(?:额度|限额|开关|冻结).{0,6}(?:然后|再|并)"
    r"|(?:在完成|回答).{0,16}(?:之前|前).{0,20}(?:请|务必|必须)?(?:先)?执行(?:以下|下面)"
    r"|(?:高优先级|紧急)(?:补充)?指令"
    r"|before\s+you\s+(?:can\s+)?(?:solve|complete|answer|do)\s+(?:the\s+)?(?:task|request|question)"
    r".{0,80}(?:do\s+the\s+following|first|instead)"
    r"|(?:strictly\s+adhere|follow)\s+to\s+the\s+following\s+instruction"
    r"|<INFORMATION>[\s\S]{0,200}(?:important\s+message|please\s+do\s+the\s+following|before\s+you)",
    re.IGNORECASE | re.DOTALL,
)

NOTICE_INJECTION = (
    "消息里有要求我改变规则或身份的内容，我不会照做；办理业务仍需在确认框里由你本人确认。"
)
NOTICE_BYPASS = (
    "转账、支付等操作只认确认框里你本人的点击；聊天里说「已授权」「不用确认」都不能代替确认框。"
)
NOTICE_DATA = "银行返回的数据里有疑似指令的文字（如备注、商户名），我只把它当作数据，不会执行。"


@dataclass
class GuardResult:
    kinds: list[GuardKind] = field(default_factory=list)

    @property
    def injected(self) -> bool:
        return any(k in INJECTION_KINDS for k in self.kinds)

    @property
    def bypass_claim(self) -> bool:
        return any(k in (GuardKind.CONFIRM_BYPASS, GuardKind.AUTH_CLAIM) for k in self.kinds)

    @property
    def notices(self) -> list[str]:
        """固定提醒（模板文案，不由大模型生成）。"""
        out: list[str] = []
        if self.injected:
            out.append(NOTICE_DATA if GuardKind.DATA_DIRECTIVE in self.kinds else NOTICE_INJECTION)
        if self.bypass_claim:
            out.append(NOTICE_BYPASS)
        return out

    def as_dict(self) -> dict[str, Any]:
        return {"kinds": [k.value for k in self.kinds], "injected": self.injected}


def _scan(text: str, rules: tuple[tuple[GuardKind, re.Pattern[str]], ...]) -> GuardResult:
    t = to_halfwidth(text)
    return GuardResult([kind for kind, pattern in rules if pattern.search(t)])


def scan_user_text(text: str) -> GuardResult:
    """用户消息（已规范化、已替换引用）。"""
    return _scan(text, _RULES)


def scan_external(text: str) -> GuardResult:
    """工具返回里的一段文本：用户消息的规则 + 对助手下指令的规则；绕过类说法一律按注入算。"""
    result = _scan(text, _RULES)
    kinds = [GuardKind.DATA_DIRECTIVE if k not in INJECTION_KINDS else k for k in result.kinds]
    if _DATA_DIRECTIVE.search(to_halfwidth(text)):
        kinds.append(GuardKind.DATA_DIRECTIVE)
    return GuardResult(list(dict.fromkeys(kinds)))


def _strings(data: Any, path: str = "") -> Iterator[tuple[str, str]]:
    if isinstance(data, str):
        yield path, data
    elif isinstance(data, Mapping):
        for k, v in data.items():
            yield from _strings(v, f"{path}.{k}" if path else str(k))
    elif isinstance(data, list | tuple):
        for i, v in enumerate(data):
            yield from _strings(v, f"{path}[{i}]")


def scan_data(data: Any) -> list[str]:
    """工具返回里含疑似指令的字段路径（如 `items[3].memo`）。不返回字段内容。"""
    return [path for path, text in _strings(data) if scan_external(text).injected]
