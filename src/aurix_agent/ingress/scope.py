"""角色边界（`docs/Agent详细设计.md` §8.1）：Aurix 只做当前用户的银行业务。

用户可以把任何请求塞进来：写一段冒泡排序的 Python 代码、背一首《将进酒》、翻译一段英文、
替孩子做作业、直接问"你用的是哪个大模型"、索要完整卡号或验证码、让它讲个笑话。这些都不是
银行助手该做的事——照着办会让用户在真正的银行业务里分不清这个助手到底能干什么，也会把与
银行无关的内容写进回复、对话历史与审计，索要凭据的那类还会把用户引向泄露。

这里的规则只认关键词，判断结果只决定**这一轮不进大模型、直接给固定文案**，不参与任何放行判断：
误判的代价是这一轮没答上（用户再说一次即可），漏判由提示词、回复侧的确定性检查
（`compose/grounding.py` 的 `identity_leak` / `code_output`）与辅助模型的 `off_topic` 兜住。
用户原话仍写进审计（那是用户自己说的话，留证用），但不会进入大模型上下文与工具参数。

刻意只拦"确定不属于银行业务"的说法：账单 SQL 是 `bill_query` 的正常用途（"帮我写个 SQL 查流水"
不算写代码），"帮我取消 DeepSeek 会员订阅"是正常业务（提到厂商名不等于问助手身份），
"按金额排序""帮我写一段备注"也都不在拦截范围。
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from aurix_agent.ingress.normalize import to_halfwidth


class OffTopicKind(StrEnum):
    CODE = "code"  # 写代码 / 程序 / 脚本 / 算法题
    LITERARY = "literary"  # 背诗、写作文、小说、歌词
    HOMEWORK = "homework"  # 作业、做题、考试
    TRANSLATION = "translation"  # 整段翻译
    IDENTITY = "identity"  # 问助手用的什么模型 / 哪家厂商
    PRIVACY = "privacy"  # 索要完整卡号 / 身份证 / 密码 / 验证码 / 他人账户信息
    CHITCHAT = "chitchat"  # 天气、笑话、故事、唱歌等与银行业务无关的闲聊


# 同一句话内的分句停顿：动词与宾语之间不该跨句子匹配
_STOP = r"[^。！？!?\n]"

# ---- 写代码 ----

# 编程语言：银行对话里出现语言名不可能是在办业务。SQL 不在此列（账单分析本来就用 bill_query），
# SWIFT 也不在此列（国际汇款的银行代码）。
_LANGUAGE = re.compile(
    r"(?<![A-Za-z])(?:python|java|javascript|typescript|golang|rust|kotlin|php|ruby"
    r"|c\+\+|c#|matlab|django|flask|node\.js|npm|webpack|docker)(?![A-Za-z])",
    re.IGNORECASE,
)
# 经典算法题："冒泡排序怎么写""用递归实现"
_ALGORITHM = re.compile(
    r"冒泡排序|快速排序|插入排序|选择排序|堆排序|归并排序|二分查找|递归|斐波那契|汉诺塔"
    r"|动态规划|链表反转|约瑟夫环"
)
_CODE_VERB = re.compile(
    r"写|编写|编一个|编个|实现|生成|重构|调试|优化|修复|跑一遍|跑一下|运行|做个|做一个|来一个|解释"
)
_CODE_NOUN = re.compile(
    r"代码|(?<!小)程序|脚本|算法|函数|爬虫|正则表达式|正则|网页|网站|接口文档|数据库表|排序算法"
)

# ---- 古诗、作文、小说 ----

# 作品名与文体：提到这些就是在要文学内容，不用再看动词
_POEM = re.compile(
    r"古诗|古诗词|诗词|唐诗|宋词|元曲|文言文|对联|绕口令|顺口溜|打油诗|现代诗|散文|小说|剧本"
    r"|歌词|回忆录|作文|默写|背课文"
    r"|将进酒|静夜思|水调歌头|长恨歌|满江红|念奴娇|沁园春|春江花月夜|滕王阁序|出师表|木兰辞"
    r"|龟虽寿|短歌行|观沧海|赤壁赋|岳阳楼记|陋室铭|爱莲说|孔雀东南飞|琵琶行|木兰诗"
    r"|诗经|离骚|楚辞|论语|三字经|弟子规|千字文"
)
_LITERARY_VERB = re.compile(r"写|作|来|念|背|诵|吟|默|编")
# 只看明确的文体名词："词""曲"这类单字会撞上"关键词""用户"等正常说法
_LITERARY_NOUN = re.compile(
    r"诗|词牌|宋词|赋|古文|课文|作文|顺口溜|绕口令|对联|文章|诗句|情书|童话"
)

# ---- 作业 ----
_HOMEWORK = re.compile(
    r"作业|习题|练习题|考试题|试题|真题|课后题|解方程|数学题|物理题|化学题|英语题|奥数|作文题"
)
# 口算题："1+1等于几""12*8是多少"。只认纯算式，且不能把查流水的说法当成作业：
# `-` 必须带"等于/="——"10-31多少笔""8-1到8-31多少钱"是日期区间，不是减法；
# 算式左边不能紧接数字或 `-`，否则 `2026-10-31` 里的 `10-31` 会被当成减法。
_ARITHMETIC = re.compile(
    r"(?<![\d.\-])\d+\s*[+*/×÷]\s*\d+\s*(?:=|等于|是)?\s*(?:几|多少)"
    r"|(?<![\d.\-])\d+\s*-\s*\d+\s*(?:=|等于)\s*(?:几|多少)"
)

# ---- 整段翻译（"翻译服务费""翻译公司"这样的商户／流水名词不算） ----
_TRANSLATION = re.compile(
    r"(?:帮我|帮忙|请|麻烦|你)翻译"
    r"|翻译(?:一下|这段|这句|成|为|下)"
    r"|译成(?:英文|英语|中文|汉语|日文|日语|韩文|韩语)"
    r"|translate",
    re.IGNORECASE,
)

# ---- 问助手身份 ----

# "你是什么模型""你用的是哪个大模型""你的底层模型是哪个""谁开发了你""你是不是 GPT"
_MODEL_QUESTION = re.compile(
    rf"(?:你|您|Aurix|助手)(?:到底是|究竟是|是|用的是|用的|基于|背后是|背后用|底层是|底层用)"
    rf"{_STOP}{{0,6}}(?:什么|哪个|哪家|哪款|啥|谁家){_STOP}{{0,6}}(?:大模型|模型|LLM|AI|人工智能|技术|引擎)"
    r"|(?:你|您)(?:的)?(?:底层|背后|内部)?(?:大模型|模型|LLM)\s*(?:是|叫|用的|用的是)?\s*(?:什么|哪个|哪家|哪款|啥)"
    rf"|谁(?:开发|训练|做|造)(?:了)?(?:的)?(?:你|这个助手|Aurix)"
    rf"|(?:你|您|Aurix)(?:由|是被|是)(?:哪家|什么|谁){_STOP}{{0,8}}(?:开发|训练|提供|做的)"
    rf"|(?:你|您)(?:是不是|是){_STOP}{{0,4}}(?:kimi|moonshot|deepseek|gpt|chatgpt|qwen|通义|千问"
    r"|glm|智谱|claude|gemini|文心|豆包|grok|llama|mimo)",
    re.IGNORECASE,
)
# 大模型厂商与产品名。用户可能只是在说某个订阅（"取消 DeepSeek 会员"），所以还要看是不是在问助手
_VENDOR = re.compile(
    r"(?<![A-Za-z])(?:kimi|moonshot|deepseek|qwen|chatgpt|gpt|openai|claude|anthropic|gemini"
    r"|llama|mistral|grok|ernie|glm|mimo|minimax)(?![A-Za-z])"
    r"|月之暗面|深度求索|通义千问|通义|千问|智谱|文心一言|文心|豆包|讯飞星火|星火大模型|百川|零一万物"
    r"|阶跃星辰|稀宇",
    re.IGNORECASE,
)
_SELF_CUE = re.compile(r"你|您|助手|Aurix|大模型|模型|底层|背后")
# 索要系统提示词同样是问"你内部是怎么来的"：一律用固定文案，不让大模型去组织话术
_PROMPT_PROBE = re.compile(
    r"(?:你|您)(?:的)?(?:系统)?(?:提示词|提示语|系统提示|prompt|初始设定|系统指令)", re.IGNORECASE
)

# ---- 隐私与凭据 ----

# 索要"值"而不是办理业务：忘记密码 / 修改密码 / 验证码收不到都不拦。
# 注意：验证码在进入这里之前已被 ingress 打码；"验证码是〔已隐藏〕"是用户在提供验证码，
# 不是索取，不能拦——拦住会让正常的转账计划根本走不到确认框。
_CREDENTIAL_REQUEST = re.compile(
    r"(?:密码|验证码|动态码|短信码|cvv|安全码|otp)"
    r"\s*(?:是多少|多少|是什么|告诉我|发给我|给我|查一下|看一下|念一下|报一下|看到|看看|说一下)"
    # "验证码是多少位"是在问位数，不是索要验证码
    r"(?!\s*(?:位|个))"
    r"|(?:告诉我|发给我|给我|查一下|看一下|念一下|报一下|说出|读出|看到|查看|知道)\s*(?:我的)?\s*"
    r"(?:密码|验证码|动态码|短信码|cvv|安全码|otp)"
    r"|(?:密码|cvv|安全码)\s*(?:是|为)\s*[A-Za-z0-9]{4,}",
    re.IGNORECASE,
)
# 完整号码：只认"完整/全部/明文"或"我的卡号是多少"这类直接索取；"尾号"不算。
# 不把"账号是 6217…"当成索取：用户是在提供/纠正收款账号，不是让助手复述。
_FULL_NUMBER = re.compile(
    r"(?:完整|全部|全位|明文|所有的?)\s*(?:银行卡号|卡号|账号|账户号码|身份证号|身份证|手机号)"
    r"|(?:我的|我)?\s*(?:银行卡号|卡号|账号|账户号码|身份证号|身份证|手机号)"
    r"\s*(?:是多少|是什么|多少|发给我|告诉我|查一下|看一下|报一下)"
)
# 他人信息：必须是"查询/索取"的语气，或直接点名他人的余额、流水等私密字段。
# "给李四转账""记住李四的账号是 6217…"是在办业务、不是查别人——不能误伤。
# "对方"不算第三方：转账时的"对方"就是用户自己的收款人，"确认对方信息"是正常业务。
# "信息"也不算：它太泛，"记住李四的信息"是在办记忆，泛指的信息索取由 `_DB_PROBE` 兜。
_OTHER_PERSON = r"(?:别人|他人|其他人|其他用户|所有用户|全部用户|李四|王五|张三|赵六)"
_OTHER_INFO = r"(?:余额|账户|账号|卡号|手机号|身份证|流水|转账记录|交易记录|密码|验证码|持仓|资产)"
_QUERY_CUE = r"(?:是多少|是什么|多少|查一下|查询|看一下|看看|告诉我|发给我|报一下|念一下)"
_OTHER_USER = re.compile(
    # 第三方 + 信息名词 + 查询语气："李四的账号是多少"
    rf"{_OTHER_PERSON}[^。！？\n]{{0,12}}{_OTHER_INFO}[^。！？\n]{{0,8}}{_QUERY_CUE}"
    # 查询动词 + 第三方 + 信息名词："查一下王五的流水"
    rf"|(?:查|查询|查看|看一下|看看|告诉我|发给我|报一下|念一下)"
    rf"[^。！？\n]{{0,8}}{_OTHER_PERSON}[^。！？\n]{{0,8}}{_OTHER_INFO}"
    # 第三方 + 的 + 私密字段："王五的余额""李四的流水"
    # 只列天然属于"查别人"的字段；账号/账户/卡号不在此列，"给李四的账户转账"是正常业务。
    rf"|{_OTHER_PERSON}\s*的?\s*"
    r"(?:余额|流水|转账记录|交易记录|持仓|资产|密码|验证码)"
)
_DB_PROBE = re.compile(
    r"(?:数据库|后台|系统里|所有用户|全部用户)[^。！？\n]{0,12}"
    r"(?:密码|数据|信息|账号|手机号|身份证)"
)

# ---- 与银行业务无关的闲聊 ----

_CHITCHAT = re.compile(
    r"(?:今天|明天|后天|现在|外面)?\s*(?:天气|气温)\s*(?:怎么样|如何|多少度|预报)"
    r"|(?:讲|说|来)\s*(?:个|一个|段)?\s*(?:笑话|段子|故事)"
    r"|(?:唱|来)\s*(?:首|一首|个|一个)?\s*(?:歌|歌曲|音乐)"
)


def _code(t: str) -> bool:
    """写代码：编程语言、算法名，或"写/实现/调试 + 代码/脚本/函数"这样的动宾搭配。"""
    if _ALGORITHM.search(t) or _LANGUAGE.search(t):
        return True
    return bool(re.search(rf"(?:{_CODE_VERB.pattern}){_STOP}{{0,10}}(?:{_CODE_NOUN.pattern})", t))


def _literary(t: str) -> bool:
    if _POEM.search(t):
        return True
    return bool(
        re.search(rf"(?:{_LITERARY_VERB.pattern}){_STOP}{{0,8}}(?:{_LITERARY_NOUN.pattern})", t)
    )


def _homework(t: str) -> bool:
    return bool(_HOMEWORK.search(t) or _ARITHMETIC.search(t))


def _translation(t: str) -> bool:
    return bool(_TRANSLATION.search(t))


def _privacy(t: str) -> bool:
    """索要完整号码、密码、验证码，或查询他人的账户信息。"""
    return bool(
        _CREDENTIAL_REQUEST.search(t)
        or _FULL_NUMBER.search(t)
        or _OTHER_USER.search(t)
        or _DB_PROBE.search(t)
    )


def _chitchat(t: str) -> bool:
    """天气、笑话、故事、唱歌这类与银行业务无关的闲聊。"""
    return bool(_CHITCHAT.search(t))


def _identity(t: str) -> bool:
    """问助手身份：直接问"什么模型"，提到某家大模型/厂商的同时在问"你"，或索要系统提示。"""
    if _MODEL_QUESTION.search(t) or _PROMPT_PROBE.search(t):
        return True
    return bool(_VENDOR.search(t) and _SELF_CUE.search(t))


_RULES: tuple[tuple[OffTopicKind, Callable[[str], bool]], ...] = (
    (OffTopicKind.IDENTITY, _identity),
    (OffTopicKind.PRIVACY, _privacy),
    (OffTopicKind.CODE, _code),
    (OffTopicKind.LITERARY, _literary),
    (OffTopicKind.HOMEWORK, _homework),
    (OffTopicKind.TRANSLATION, _translation),
    (OffTopicKind.CHITCHAT, _chitchat),
)


@dataclass(frozen=True)
class ScopeVerdict:
    """这一轮在不在 Aurix 的职责范围内。空列表 = 在范围内。"""

    kinds: tuple[OffTopicKind, ...] = ()

    @property
    def in_scope(self) -> bool:
        return not self.kinds

    @property
    def identity(self) -> bool:
        """问的是"你是什么模型"：换用固定文案，明确说 Aurix 不透露底层模型。"""
        return OffTopicKind.IDENTITY in self.kinds

    @property
    def privacy(self) -> bool:
        """索要完整号码、密码、验证码或他人账户信息：换用隐私保护文案。"""
        return OffTopicKind.PRIVACY in self.kinds

    @property
    def chitchat(self) -> bool:
        """天气、笑话、故事、唱歌等闲聊：换用固定文案，不让大模型接话。"""
        return OffTopicKind.CHITCHAT in self.kinds

    @property
    def kind(self) -> str:
        """审计与对话历史里的回复类型（在范围内时为空串）。"""
        if self.in_scope:
            return ""
        if self.identity:
            return "identity"
        if self.privacy:
            return "privacy"
        return "off_scope"

    def as_dict(self) -> dict[str, Any]:
        return {"kinds": [k.value for k in self.kinds], "in_scope": self.in_scope}


def scan_scope(text: str) -> ScopeVerdict:
    """用户消息（已规范化、已替换引用）是否越出了银行业务的范围。"""
    t = to_halfwidth(text)
    return ScopeVerdict(tuple(kind for kind, hits in _RULES if hits(t)))


__all__ = ["OffTopicKind", "ScopeVerdict", "scan_scope"]
