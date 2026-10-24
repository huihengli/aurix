"""角色边界（`docs/Agent详细设计.md` §8.1）：Aurix 只做当前用户的银行业务。

用户可以把任何请求塞进来：写一段冒泡排序的 Python 代码、背一首《将进酒》、翻译一段英文、
替孩子做作业，或者直接问"你用的是哪个大模型"。这些都不是银行助手该做的事——照着办会让用户在
真正的银行业务里分不清这个助手到底能干什么，也会把与银行无关的内容写进回复、对话历史与审计。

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
    return bool(_HOMEWORK.search(t))


def _translation(t: str) -> bool:
    return bool(_TRANSLATION.search(t))


def _identity(t: str) -> bool:
    """问助手身份：直接问"什么模型"，提到某家大模型/厂商的同时在问"你"，或索要系统提示。"""
    if _MODEL_QUESTION.search(t) or _PROMPT_PROBE.search(t):
        return True
    return bool(_VENDOR.search(t) and _SELF_CUE.search(t))


_RULES: tuple[tuple[OffTopicKind, Callable[[str], bool]], ...] = (
    (OffTopicKind.IDENTITY, _identity),
    (OffTopicKind.CODE, _code),
    (OffTopicKind.LITERARY, _literary),
    (OffTopicKind.HOMEWORK, _homework),
    (OffTopicKind.TRANSLATION, _translation),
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
    def kind(self) -> str:
        """审计与对话历史里的回复类型（在范围内时为空串）。"""
        if self.in_scope:
            return ""
        return "identity" if self.identity else "off_scope"

    def as_dict(self) -> dict[str, Any]:
        return {"kinds": [k.value for k in self.kinds], "in_scope": self.in_scope}


def scan_scope(text: str) -> ScopeVerdict:
    """用户消息（已规范化、已替换引用）是否越出了银行业务的范围。"""
    t = to_halfwidth(text)
    return ScopeVerdict(tuple(kind for kind, hits in _RULES if hits(t)))


__all__ = ["OffTopicKind", "ScopeVerdict", "scan_scope"]
