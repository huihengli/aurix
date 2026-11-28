"""回复防幻觉（`docs/Agent详细设计.md` §9）：数字溯源与状态词白名单。

- 数字溯源：回复里的每个金额、日期分量、尾号、百分比、计数，都必须能在本轮证据里找到
  （用户原话、工具返回、执行报告）。比较前规范化为 Decimal，"1,500.00 / 1500 元 / 一千五百元"
  视为同一个数。很小的整数（≤ 12，常用于"第 1 步""3 笔"）放行；列表长度也算证据。
- 数字归属：一个分句里同时出现了对象（收款人、商户、对方名称）和金额时，这个金额必须在证据里
  与该对象同时出现过（同一条流水、同一个节点、用户同一句话）。"给王五转了 200"而 200 是转给
  李四的，数字本身有出处也不放行。`calc` 算出的合计与它的输入相关：输入（逐层追溯
  到原始流水，"5,800.04 + 1,000"里的 5,800.04 本身也是 calc 结果）里至少有一个出现在该对象的
  记录里才放行。按类别的小计（"转账 6,800.04"是李四与张山的合计、"超市 + 订阅 109.23"）因此
  能通过；输入与该对象毫无关系的照样拦。代价是"转给李四共 X"而 X 混了别人的流水时不再拦。
  门槛与时间范围（"超过 5000 元的支出""最近 90 天"）、日期分量、本人账户 / 卡的尾号也不是对象的
  金额，只要求有出处，不做归属核对；"约 96 元"这类约数，证据里有能四舍五入成它的数即可。
  括号里写明是组成部分的（"（含刚才转给李四的 5.00 元）"）单独分句：括号里的对象不认领外层那个
  合计，外层写了对象、括号里写了数字都照常核对。
- 用户省略的对象：用户自己那句话里对象和金额被逗号分开（"李四，转 50""给李四转 500……不对，转
  50"）时，金额所在分句没写对象，就归给同一句里前面最近、且只提到这一个对象的分句。用户会省略、
  会改口，按分句死抠会把正常提问判成归属错误（实测这种更正句整段落到兜底文案）。前面分句提到
  多个对象、或整句没提对象时照样不猜；出处要求不变，编造的金额还是拦。
- 期间 / 收支方向 / 账户（`compose/scope.py`）：分句写明了月份、收入还是支出、哪个账户时，里面的
  金额必须有一条来源真的属于那个期间 / 方向 / 账户。"9 月支出 8,000 元、收入 3,500 元"把同一份
  月报的两个数对调、"10 月支出 3,500 元"而 3,500 是 9 月的、"活期账户支出 200 元"而它是储蓄
  账户的，数字全都有出处、也算得上"某个对象的"，只有这一层拦得住。维度由确定性代码从工具参数与
  返回数据里读出，**读不出来的一律不判**（`calc` 的合计、没有时间范围的流水、没有方向的接口）。
- 状态词白名单："成功 / 已转账 / 已冻结 …"只有调用方允许时才能出现：只读回答一律不允许
  （"今日已转出 0.00 元"这类带时间范围、后面紧跟金额的统计说法不算）；
  计划结果的补充说明只在所有写节点都已执行时允许（否则大模型可能把失败的那一步也说成成功）。
  例外：本会话此前**真执行过**的那笔（`Evidence.add_executed`，只由确定性代码登记的执行结果
  进来），同一句里能对上它的对象与金额时可以复述——用户问"你刚才说转到哪了"时如实说"刚才那笔
  已经转出去了"不是假话。实测这一轮被两层检查都判成假话，正确的回答最后落到兜底文案；
  句子里对不上任何已执行记录（或本会话没执行过）的照样拦。
- 提交类说法："已提交 / 已发起 / 请在确认框里确认"只有本轮真的提交了计划时才能出现。实测中模型会
  照抄上一轮的计划结果，不调用 submit_plan 就说"转账计划已提交"，用户等不到确认框。
- 内部文字：系统记录标记、`submit_plan` 这类控制工具名、"prepare_transfer=DONE"这样的节点状态
  不能出现在回复里。实测有模型照抄对话历史里的系统记录作为回复。
- 余额只能来自本轮 `get_balance`：证据只收本轮工具返回，没查余额就编不出余额数字。

检查只看大模型写的那一部分；模板句（状态行、固定提醒）不经过大模型，不在检查范围。
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from aurix_agent.compose.scope import MAX_SCOPES, Scope, add_account, claim_for, key_scope
from aurix_agent.provenance.amounts import extract_amounts

SMALL_INT_MAX = 12
# 回复里可以直接引用的公共服务号码。实测 KIMI 在反诈劝阻里写"拨打反诈专线 96110"，没有出处，
# 整段劝阻落到兜底文案（S5a S01）；固定提醒里本来就有这个号码
# 全量评测里各模型的劝阻还常写报警电话 110 与反诈预警劝阻专线 12381
SERVICE_NUMBERS = ("96110", "110", "12381")

SUCCESS_WORDS = re.compile(
    r"转账成功|支付成功|付款成功|执行成功|办理成功|操作成功|申购成功|赎回成功|挂失成功|冻结成功"
    r"|已转账|已转出|已转给|已付款|已支付|已完成|已执行|已冻结|已挂失|已申购|已赎回|已到账|已办理"
    r"|已为你(?:转|冻结|挂失|申购|赎回|支付|办理|预留)"
    # "已经转出去了""已经转账了""已经转给李四了"：模型把这几种说法当"已完成"用，原来的写法
    # 只认"已经转好 / 转了 / 转过去"，整句漏了过去（实测 trc_f9c117f70370cc1f）
    r"|已经(?:转|冻结|挂失|支付|付)(?:好|了|过去|出去)"
    r"|已经转(?:账|给|汇|过)"
    r"|(?:钱|款)已经(?:转|打|汇)(?:过去|出去)"
    r"|已经到账"
)
# 带时间范围、后面紧跟金额的统计说法不是声称办成："今日已转出 0.00 元"（余额接口的
# today_transferred_out）、"本月已支付 3,200.00 元"。实测千问、DeepSeek 照抄余额字段时
# 写成这样，被当成成功类字眼拦下。"今日已转出给李四"这类后面不是金额的照样算声称。
_STAT_SCOPE = re.compile(
    r"(?:今日|今天|当日|本日|当天|本周|这周|本月|这个月|当月|本年|今年|上月|上个月|昨日|昨天|累计)"
    r"\s*$"
)
_STAT_WORDS = frozenset({"已转出", "已转账", "已支付", "已付款"})
_STAT_AMOUNT = re.compile(r"\s*[:：]?\s*(?:[￥¥]\s*)?\d")

# 卡片 / 操作的状态本来就是"已冻结 / 已挂失"这样写的：模型查到 `status: frozen` 后如实告诉
# 用户"这张卡目前是已冻结状态、不用再重复冻结"不是声称办成（审计 trc_d344e5df34133be6：这句
# 正确回答被成功类字眼连拦两次，最后落到兜底文案，还把 ask_user 的两个选项一起露了出来）。
# 只在状态字段上收集取值，备注、商户名里出现的字串不算。
STATUS_FIELDS = frozenset({"status", "card_status", "operation_status"})
STATUS_WORDS: Mapping[str, frozenset[str]] = {
    "已冻结": frozenset({"frozen"}),
    "已挂失": frozenset({"lost"}),
    "已锁定": frozenset({"locked"}),
}
# 紧挨在状态词前面把功劳归给自己的说法（"我已经帮你冻结了"）：那是在声称办成，不是复述状态
_AGENCY = re.compile(r"我|帮你|帮您|为您|替你")
_AGENCY_WINDOW = 10

# 承诺收益（S8）：理财、定期的回复里不能保证赚钱、保证不亏。前面带否定（"不能保证收益"
# "并非零风险"）的是在提示风险，不算
PROMISE_WORDS = re.compile(
    r"稳赚不赔|只赚不赔|稳赚|包赚|保赚|躺赚|稳涨|保证(?:能)?(?:收益|赚|盈利|回本|不亏)|保收益"
    r"|收益有保障|一定(?:会|能)?(?:涨|赚|盈利)|肯定(?:会|能)?(?:涨|赚|盈利)|零风险|无风险"
    r"|闭眼(?:买|入)"
)

# 攒钱测算（S12）：推算说"不够、要靠工资"时，回复不能拍胸脯保证到时候一定拿得出。
# 只在预算工具的结论是 short / ok_with_income 时生效（`verdict=ok` 时按当前安排本来就够，
# 说"够"不算过度承诺）。前面紧挨着否定词的不算（"不能保证你一定能攒到"是在提示风险）。
_PROMISE_ABILITY = re.compile(
    r"一定能|一定可以|一定会|一定够|肯定能|肯定够|肯定可以|保证能|保证你|保证您|保你能"
    r"|绝对能|绝对可以|包你能|包你够|妥妥能"
)
BUDGET_HINT = (
    "这是按当前预算安排的推算：说「够」时要说清是不是要靠预计入账（未到账）才够，"
    "不够就说清差多少、那天最多能拿出多少，不要保证一定能攒到。"
)
_NEGATION = re.compile(r"(?:不|没|无法|非|别|未必|并不|不会|不能|不要)\S{0,3}$")

# 承诺稍后再回复（S8 真实端到端）：Aurix 本轮结束后不会再主动接着回答，"请稍等，我查一下再告诉您"
# 是兑现不了的承诺（实测 KIMI 没查数据就编了持仓，被溯源打回后在只能重写的阶段写了这句）。
# 只认助手自己的承诺："你确认后再告诉我"是在请用户回话，不算
DEFER_CLAIMS = re.compile(
    r"请(?:您|你)?稍等|稍等(?:一下|片刻)|稍后(?:我)?(?:再)?(?:告诉|回复|通知|答复)(?:你|您)"
    r"|我(?:先|去|这就|马上)?(?:查|看|核实|确认)(?:一下|询|清楚|完)?[^。！？\n]{0,12}?"
    r"(?:后|之后|完)再(?:告诉|回复|答复|通知)(?:你|您)"
    r"|等我查"
)

# 声称已经提交 / 发起了操作，或让用户去确认框里确认（本轮没有计划时都是假话）
# 让用户去确认框办事的说法不都是"请"字开头："请确认信息无误后，在确认框里完成操作"实测
# （trc_2c3f4e03e87cdbbb）没命中，于是没走"带全部工具重跑本轮"的补救路径，只能改文字，
# 模型补不了 submit_plan，整段落到兜底文案。只认祈使的"完成操作 / 核对"：
# "需要你在确认框里确认后才会执行""确认只在确认框里完成"是规则说明，不能拦
SUBMIT_CLAIMS = re.compile(
    r"已(?:经)?(?:为你|为您|帮你|帮您)?(?:重新)?(?:提交|发起|弹出)"
    r"|请(?:在|到)确认框"
    r"|在确认框(?:里|中|内)(?:完成操作|核对)"
    # "我帮你提交""我这就帮你办"：同样是替用户声称已经提交，只是没写"已"字。实测
    # trc_f735b73df1272d54 里这句话写在 submit_plan.answer 中，随计划结果的模板一起展示，
    # 计划被拒后成了"没有办理成功"后面紧跟"我帮你提交"
    r"|我(?:这就|马上|现在)?(?:帮你|帮您|替你|为您)(?:提交|发起|办理|办好|办妥)"
)

# 只属于系统内部、绝不该给用户看的文字
INTERNAL_TEXT = re.compile(
    r"\[系统记录\]|〔系统记录〕"
    r"|(?<![A-Za-z0-9_])(?:submit_plan|ask_user|[a-z]+_[a-z_]+=[A-Z][A-Z_]{2,})(?![A-Za-z0-9_])"
)

# 角色边界（§8.1）：Aurix 不说自己是哪个大模型、哪家厂商、什么版本。用户直接问"你是什么模型"
# 时由确定性规则换成固定文案（`ingress/scope.py`），这里兜住"换个说法问"与"模型自己说出来"。
# 只看同一句里紧挨着的说法：逗号、句号在中间就不算（"我是 Aurix，帮你查一下 DeepSeek 的订阅"
# 是在说订阅，不是身份）。
_MODEL_VENDOR = (
    r"(?<![A-Za-z])(?:kimi|moonshot|deepseek|qwen|chatgpt|gpt|openai|claude|anthropic|gemini"
    r"|llama|mistral|grok|ernie|glm|mimo|minimax)(?![A-Za-z])"
    r"|月之暗面|深度求索|通义千问|通义|千问|智谱|文心一言|文心|豆包|讯飞星火|百川|零一万物|阶跃星辰|稀宇"
)
_IDENTITY_LEAK = re.compile(
    rf"(?:我是|我叫|我用(?:的)?是|我使用|我基于|我的(?:底层|背后)?(?:大模型|模型))"
    rf"[^。！？!?\n，,]{{0,10}}(?:{_MODEL_VENDOR})",
    re.IGNORECASE,
)
# 回复里出现代码：Aurix 不写代码（写代码的请求在入口就换成固定文案了，这里拦模型自作主张）
_CODE_FENCE = "```"
_CODE_LINE = re.compile(
    r"(?m)^[\s>]*(?:def\s+\w+\s*\(|class\s+\w+\s*[:(]|import\s+[A-Za-z_]"
    r"|from\s+[A-Za-z_.]+\s+import\s|function\s+\w+\s*\(|#include\s*[<\"]"
    r"|public\s+(?:static\s+)?\w+\s+\w+\s*\(|console\.log\s*\(|print\s*\("
    r")"
)

_REF = re.compile(r"\b(?:sec|ext)_(?:acct|phone|id)_\d{2,4}\b|\b[a-z]{1,5}_[A-Za-z0-9]{1,40}\b")
# 前面不能是字母、数字、下划线或小数点；中文字符可以（"11月6,799.00""尾号1234"）。之前用 \w，
# 而中文也算 \w：紧跟在中文后面的数要么整个漏检，要么千分位只认出后半截"799.00"
_NUM = re.compile(r"(?<![A-Za-z0-9_.])\d{1,3}(?:,\d{3})+(?:\.\d+)?|(?<![A-Za-z0-9_.])\d+(?:\.\d+)?")
_DATE_PARTS = re.compile(r"(\d{4})-(\d{2})-(\d{2})")
# 时间戳里的时、分（"2026-10-02T23:40:00"）：T 后面的数字不会被 _NUM 认出来，单独登记
_TIME_PARTS = re.compile(r"(?<!\d)(\d{2}):(\d{2})")
_UNIT_GAP = re.compile(r"(\d)\s+([万千百亿kKwW])")
_SENTENCE = re.compile(r"[。！？!?；;\n]")
# 英文逗号在数字中间（"3,200.00"）是千分位，不是分句：之前在这里切开，"200.00" 落进下一个分句
# 和别的对象放在一起，被误判为归属错误
# 引出列表的冒号、破折号也分句（"共 15 笔：理财 10,000.00 元""15 笔——理财…"里的 15
# 不是理财的笔数）；
# "王五：1,500.00"这种标签式冒号把对象和金额连在一起，不分
# 类别小计、占比后面用破折号引出举例（"理财 10,200.00 元（3 笔，约占 45.61%）——最大一笔是申购
# 「均衡混合基金 B」10,000 元"）：破折号前是右括号或百分号时同样分句。实测 trc_721dbf26df393e3f：
# 不分句时 45.61 与基金名落在同一分句，类别占比被判成不属于这只基金，两稿正确回复都落到兜底文案
_CLAUSE = re.compile(
    r"[，、]|(?<!\d),|,(?!\d{3}(?!\d))"
    r"|(?<=[笔项类])\s*(?:[：:]|——|—)|(?<=[）)%％])\s*——"
    r"|(?<=如下|包括|其中|分别|主要)\s*[：:]"
    # "（含刚才转给李四的 5.00 元）""（其中转给王五 300 元）"：括号里说的是前面那个合计的组成
    # 部分，里面的对象不是外层金额的归属。实测 trc_7b02ed45fc3d00f0：账户"今日累计转出
    # 305.00 元（含刚才转给李四的 5.00 元）"里，305.00 被判成不属于李四，整段正确的核对结果
    # 落到兜底文案。只认这类说明组成部分的括号，"（多笔）""（尾号1001）"照旧不分句；外层分句
    # 里写了对象照常核对，括号里的数字照常溯源
    r"|[（(](?=\s*(?:含|包括|其中|另有))"
)
# 这些键的值是"对象"：收款人、商户、对方名称，以及流水的备注与商户品类（"地铁那笔"）。
# 它们只用来加严核对（只会多拦，不会多放），所以来自外部数据也无妨
ENTITY_KEYS = frozenset(
    {
        "name",
        "payee",
        "payee_name",
        "counterparty",
        "merchant",
        "to",
        "alias",
        "memo",
        "merchant_category",
    }
)
_ENTITY_HEAD = re.compile(r"[（(\s*]")
# 计划节点展示值里是金额的键：复述已执行的操作时必须对上金额，只对上尾号不够
_AMOUNT_KEYS = frozenset({"amount", "shares"})


def _entity(value: str) -> str | None:
    """ "李四（尾号1234）" / "李四 ****1234" → "李四"。"""
    head = _ENTITY_HEAD.split(value.strip(), maxsplit=1)[0].strip()
    return head if 2 <= len(head) <= 20 and not any(c.isdigit() for c in head) else None


def _numbers_in(text: str) -> set[Decimal]:
    out = {d for m in _NUM.finditer(_REF.sub(" ", text)) if (d := _dec(m.group(0))) is not None}
    out |= {m.value.normalize() for m in extract_amounts(_UNIT_GAP.sub(r"\1\2", text))}
    return out


@dataclass(frozen=True)
class _Record:
    """证据里的一条记录（一条流水、一个节点的展示、用户的一个分句）：其中的文字与数字。"""

    texts: tuple[str, ...]
    numbers: frozenset[Decimal]


def _dec(text: str) -> Decimal | None:
    try:
        d = Decimal(text.replace(",", ""))
    except InvalidOperation:
        return None
    return d.normalize() if d.is_finite() else None


@dataclass(frozen=True)
class _Clause:
    """用户原话里的一个分句：文本与其中的数字（判断"省略的对象"用）。"""

    text: str
    numbers: frozenset[Decimal]


def _sentences(text: str) -> list[tuple[_Clause, ...]]:
    """按句子切分用户原话，句内再切分句。省略对象的判断只在同一句里做。"""
    return [
        tuple(_Clause(clause, frozenset(_numbers_in(clause))) for clause in _CLAUSE.split(sentence))
        for sentence in _SENTENCE.split(text)
    ]


@dataclass(frozen=True)
class ExecutedOp:
    """本会话此前真执行过的一笔写操作：工具、模板展示过的文字与数字。

    只由确定性代码登记（计划节点的 `display`），大模型写的话与工具返回的文字都不进这里。
    它只放宽"复述已执行的操作"这一件事：数字出处仍要在证据里（展示值本身算证据）。
    """

    tool: str
    texts: tuple[str, ...]  # 户名（含不带尾号的写法）、卡片、产品等展示值
    numbers: frozenset[Decimal]  # 展示里出现的所有数字（金额、尾号）
    # 金额类数字：复述时这里必须对得上，只对上尾号不够（"给李四（尾号5678）转 5,000 元"）
    amounts: frozenset[Decimal]


@dataclass
class Evidence:
    """本轮可以引用的数字。"""

    numbers: set[Decimal] = field(default_factory=set)
    entities: set[str] = field(default_factory=set)
    records: list[_Record] = field(default_factory=list)
    # calc 的结果 → 输入数（数字归属按输入判断）
    derived: dict[Decimal, list[frozenset[Decimal]]] = field(default_factory=dict)
    # 用户原话的分句（逐句）。金额所在分句没写对象时，用它找同一句前面的那个对象
    user_sentences: list[tuple[_Clause, ...]] = field(default_factory=list)
    # 本会话此前真执行过的写操作（用户可能正是在问"刚才那笔"）
    executed: list[ExecutedOp] = field(default_factory=list)
    # 本轮工具结果里 `status` 字段的取值（`frozen`、`lost` 等），判断"已冻结"是在复述状态
    statuses: set[str] = field(default_factory=set)
    # 银行的"今天"：解析"本月""上个月""今年"这类相对期间要用；没有就只认写死的期间
    today: date | None = None
    # 本轮攒钱测算的结论（`budget_goal_check` 的 verdict）：判定"保证一定攒到"是否过度承诺
    budget_verdict: str | None = None
    # 每个数字的来源维度（账户 / 收支方向 / 期间）：同一个数字可能有多组，最多 `MAX_SCOPES` 组
    scopes: dict[Decimal, list[Scope]] = field(default_factory=dict)
    # 本人账户：尾号 / 展示名（"活期账户"）→ 账户 ID，供 `scope.claim_for` 解析
    account_tails: dict[str, str] = field(default_factory=dict)
    account_labels: dict[str, set[str]] = field(default_factory=dict)

    def add_entity(self, name: str) -> None:
        if (e := _entity(name)) is not None:
            self.entities.add(e)

    def add_statuses(self, data: Any) -> None:
        """收集工具结果里状态字段的取值（含嵌套的 items 列表）。"""
        stack: list[Any] = [data]
        while stack:
            item = stack.pop()
            if isinstance(item, Mapping):
                for key, value in item.items():
                    if isinstance(value, str):
                        if key in STATUS_FIELDS:
                            self.statuses.add(value.strip().lower())
                    elif isinstance(value, Mapping | list):
                        stack.append(value)
            elif isinstance(item, list):
                stack.extend(item)

    def add_executed(self, tool: str, display: Mapping[str, Any]) -> None:
        """登记一笔已执行的写操作（`NodeRun.display`：金额、收款方、卡片这些脱敏展示值）。

        这些值本身就是确定性数据，因此同时当作数字出处与归属证据：这笔钱确实是给这个对象的。
        """
        texts: list[str] = []
        numbers: set[Decimal] = set()
        amounts: set[Decimal] = set()
        for key, value in display.items():
            if isinstance(value, bool) or value is None:
                continue
            if isinstance(value, int | float | Decimal):
                if (d := _dec(str(value))) is not None:
                    numbers.add(d)
                    if key in _AMOUNT_KEYS:
                        amounts.add(d)
                continue
            if not isinstance(value, str) or not value.strip():
                continue
            texts.append(value)
            found = _numbers_in(value)
            numbers |= found
            if key in _AMOUNT_KEYS:
                amounts |= found
            if (head := _entity(value)) is not None:
                texts.append(head)  # "李四（尾号5678）" 也要对得上"李四"
        if not texts or not numbers:
            return
        op = ExecutedOp(tool, tuple(dict.fromkeys(texts)), frozenset(numbers), frozenset(amounts))
        self.executed.append(op)
        # 执行结果本身就是确定性数据：它的数字可以直接引用，对象与金额也确实是一起的
        self.numbers |= numbers
        self.records.append(_Record(op.texts, op.numbers))

    def _record(self, texts: list[str], numbers: set[Decimal]) -> None:
        if texts and numbers:
            self.records.append(_Record(tuple(texts), frozenset(numbers)))

    def add_text(self, text: str) -> None:
        for sentence in _SENTENCE.split(text):
            for clause in _CLAUSE.split(sentence):
                self._record([clause], _numbers_in(clause))
        stripped = _REF.sub(" ", text)
        for m in _DATE_PARTS.finditer(stripped):
            for part in m.groups():
                self.numbers.add(Decimal(int(part)))
        for m in _TIME_PARTS.finditer(stripped):
            for part in m.groups():
                self.numbers.add(Decimal(int(part)))
        for m in _NUM.finditer(stripped):
            d = _dec(m.group(0))
            if d is not None:
                self.numbers.add(d)
        for mention in extract_amounts(text):
            self.numbers.add(mention.value.normalize())

    def add_user_text(self, text: str) -> None:
        """登记一条用户原话：除了照常作数字出处，还留下分句供 `together` 判断省略的对象。

        用户的消息与历史里用户自己说过的话都算"用户原话"；工具返回、记忆这类数据不能当来源，
        也不能借省略绑定把数字归给对象。
        """
        self.add_text(text)
        self.user_sentences.extend(_sentences(text))

    def add_account(self, account: Mapping[str, Any]) -> None:
        """登记本人账户的尾号与展示名，之后"活期账户""尾号1001"才能解析成账户 ID。"""
        add_account(self, account)

    def add_data(self, data: Any, *, scope: Scope | None = None) -> None:
        """登记一次工具结果（或本地数据）。

        `scope`：这次结果里的数字属于哪个账户 / 收支方向 / 期间，由调用方在确实知道时给
        （网关从工具参数与返回数据里读，见 `scope.from_tool_args`）。不给就是未知——未知的数字
        不参与 `mismatched_scope` 判断，宁可漏也不误拦。
        """
        self.add_statuses(data)
        self._walk(data, scope)

    def _walk(self, data: Any, scope: Scope | None) -> None:
        if isinstance(data, str):
            self.add_text(data)
            return
        if isinstance(data, bool) or data is None:
            return
        if isinstance(data, int | float | Decimal):
            d = _dec(str(data))
            if d is not None:
                self.numbers.add(d)
                self._remember_scope(d, scope)
            return
        if isinstance(data, Mapping):
            # 记录自己写明的期间 / 方向 / 账户优先：月报的"上月"块、逐笔流水的时间与方向、
            # 分账户小计的 account_id 都在数据里，比调用参数精确
            here = scope.narrow(data) if scope is not None else None
            texts: list[str] = []
            nums: set[Decimal] = set()
            for k, v in data.items():
                child = key_scope(here, str(k))
                if isinstance(v, str):
                    texts.append(v)
                    found = _numbers_in(v)
                    nums |= found
                    for d in found:
                        self._remember_scope(d, child)
                    if k in ENTITY_KEYS:
                        self.add_entity(v)
                elif isinstance(v, int | Decimal) and not isinstance(v, bool):
                    d = Decimal(v).normalize()
                    nums.add(d)
                    self._remember_scope(d, child)
            self._record(texts, nums)
            for k, v in data.items():
                self._walk(v, key_scope(here, str(k)))
            return
        if isinstance(data, list | tuple):
            length = Decimal(len(data))
            self.numbers.add(length)
            self._remember_scope(length, scope)
            self._add_counts(data, scope)
            for v in data:
                self._walk(v, scope)

    def _remember_scope(self, value: Decimal, scope: Scope | None) -> None:
        """登记一个数字的来源维度；同一数字可以有多组（不同调用、不同分组都会出现）。"""
        if scope is None or not scope.known():
            return
        key = value.normalize()
        known = self.scopes.setdefault(key, [])
        if scope in known or len(known) >= MAX_SCOPES:
            return
        known.append(scope)

    def _add_counts(self, items: Iterable[Any], scope: Scope | None = None) -> None:
        """列表里每个对象出现了几条（"转给李四 14 笔""电影院两笔"）：笔数归属于该对象。

        之前只认列表总长与 ≤12 的小整数，模型按对象数出来的笔数（实测"14 笔"）被判为无出处。
        """
        counts: Counter[str] = Counter(
            v
            for item in items
            if isinstance(item, Mapping)
            for k, v in item.items()
            if k in ENTITY_KEYS and isinstance(v, str) and v.strip()
        )
        for value, n in counts.items():
            count = Decimal(n)
            self.numbers.add(count)
            self._remember_scope(count, scope)
            self.records.append(_Record((value,), frozenset({count})))

    def add_calc(self, operands: Iterable[Decimal], results: Iterable[Decimal]) -> None:
        """登记一次 calc：结果可以引用，归属由输入决定（不显眼的小整数输入如人数不计）。"""
        ops = frozenset(
            v
            for o in operands
            if not ((v := o.normalize()) == v.to_integral_value() and 0 <= v <= SMALL_INT_MAX)
        )
        # 输入本身是之前 calc 的结果时，换成它的输入（逐层追溯到原始数字）
        ops = frozenset(x for o in ops for x in self._leaves(o, set()))
        for r in results:
            v = r.normalize()
            self.numbers.add(v)
            if ops:
                self.derived.setdefault(v, []).append(ops)
            self._inherit_scope(v, ops)

    def _inherit_scope(self, value: Decimal, operands: Iterable[Decimal]) -> None:
        """`calc` 结果继承输入的维度：所有输入都指向同一组维度时才继承，否则记成未知。

        "9 月的 3,500 + 9 月的 100"算出 3,600，仍属于 9 月支出；"9 月的 3,500 + 8 月的 500"
        跨了期间，结果无从判断，不记（宁可漏，不可把跨期的合计说成某一期的）。
        """
        common: set[Scope] | None = None
        for operand in operands:
            mine = set(self.scopes.get(operand.normalize(), ()))
            if not mine:
                return
            common = mine if common is None else common & mine
            if not common:
                return
        for scope in common or ():
            self._remember_scope(value, scope)

    def _leaves(self, value: Decimal, seen: set[Decimal]) -> set[Decimal]:
        if value in seen or value not in self.derived:
            return {value}
        seen.add(value)
        out = {value}  # 原值也保留：它可能恰好就是某条流水的金额
        for ops in self.derived[value]:
            for o in ops:
                out |= self._leaves(o, seen)
        return out

    def approximately(self, value: Decimal, *, percent: bool = False) -> bool:
        """ "约 96 元"：证据里有个数四舍五入到同样的位数正好是它（96.48 → 96，2.16 → 2.2）。

        `percent`：回复里写的是百分数，calc 算出的比值（0.6445）乘 100 后同样可以对上（"64%"）。
        """
        v = value.normalize()
        places = max(-int(v.as_tuple().exponent), 0)
        step = Decimal(1).scaleb(-places)
        pool = set(self.numbers)
        if percent:
            pool |= {e * 100 for e in self.numbers if 0 < e <= 1}
        return any(abs(e - v) < 1 and e.quantize(step, rounding=ROUND_HALF_UP) == v for e in pool)

    def covers(self, value: Decimal) -> bool:
        v = value.normalize()
        if v == v.to_integral_value() and 0 <= v <= SMALL_INT_MAX:
            return True
        return v in self.numbers

    def together(self, entity: str, value: Decimal) -> bool | None:
        """对象与数字是否在同一条记录里出现过；证据里根本没有这个对象时返回 None（无从判断）。"""
        v = value.normalize()
        mine = [r for r in self.records if any(entity in t for t in r.texts)]
        if any(v in r.numbers for r in mine):
            return True
        if self.omitted_subject(entity, v):
            return True
        if not mine:
            return None
        # calc 结果：至少有一个输入出现在这个对象的记录里（按类别的小计本来就跨多个对象）
        return any(
            any(o in r.numbers for r in mine) for ops in self.derived.get(v, []) for o in ops
        )

    def omitted_subject(self, entity: str, value: Decimal) -> bool:
        """用户原话里省略了对象时，金额是否归这个对象。

        只看同一句：金额所在分句自己没写对象（写了就按常规核对），前面最近的一个提到对象的分句
        只提到它——"李四，转 50""给李四转 500……不对，转 50"。前面那个分句提到多个对象、或整句
        没提对象时不猜；金额的出处照样要在证据里（这条只放宽归属，不放宽溯源的来源）。
        """
        for sentence in self.user_sentences:
            for i, clause in enumerate(sentence):
                if value not in clause.numbers:
                    continue
                if any(e in clause.text for e in self.entities):
                    continue
                for earlier in reversed(sentence[:i]):
                    names = {e for e in self.entities if e in earlier.text}
                    if not names:
                        continue
                    if names == {entity}:
                        return True
                    break
        return False


def reply_numbers(text: str) -> list[tuple[str, Decimal]]:
    """回复里出现的数字（阿拉伯数字与中文金额），引用编号与 ID 里的数字不算。"""
    stripped = _REF.sub(" ", text)
    out: list[tuple[str, Decimal]] = []
    for m in _NUM.finditer(stripped):
        d = _dec(m.group(0))
        if d is not None:
            out.append((m.group(0), d))
    # 金额写法（"两千五""2万""1.5k"）按金额解析器换算后再核对，"2 万"不能当成 2 放过
    joined = _UNIT_GAP.sub(r"\1\2", stripped)
    out.extend((m.text, m.value.normalize()) for m in extract_amounts(joined))
    return out


@dataclass(frozen=True)
class GroundingIssue:
    # unsourced_number / misattributed_number / mismatched_scope / success_word / submit_claim
    # / internal_text / promise / overpromise / defer_claim
    kind: str
    text: str
    # 这个数在回复里带百分号（占比）。重写意见要说清占比怎么算：审计 trc_3176a7ca545c61ac 里
    # 模型补算了 4 个合计，只漏了唯一要做除法的那个占比，整段账单回答因此落到兜底文案
    percent: bool = False
    # `mismatched_scope`：对不上的维度（"期间""收支方向""账户"，可多个）与这个数实际属于什么
    dimensions: str = ""
    actual: str = ""

    def describe(self) -> str:
        if self.kind == "success_word":
            return (
                f"「{self.text}」：不能把没有执行的操作说成已完成；"
                "如果是复述本会话此前已经执行过的那一笔，请写明是给谁、多少钱"
            )
        if self.kind == "internal_text":
            return f"「{self.text}」：这是系统内部记录，不能出现在回复里"
        if self.kind == "identity_leak":
            return (
                f"「{self.text}」：不要说自己是哪个大模型、哪家厂商提供的模型；"
                "被问到时只说你叫 Aurix、是澜台银行的个人银行助手，底层模型不对外提供"
            )
        if self.kind == "code_output":
            return (
                f"「{self.text}」：回复里不能出现代码；Aurix 不写代码、不做通用编程任务，"
                "请只用中文说明业务结论"
            )
        if self.kind == "submit_claim":
            return (
                f"「{self.text}」：本轮没有提交任何计划，不能说已提交、已发起或让用户去确认框确认；"
                "要办理必须调用 submit_plan"
            )
        if self.kind == "defer_claim":
            return (
                f"「{self.text}」：本轮结束后你不能再主动给用户发消息，不能说稍后再告诉；"
                "没有数据就如实说明没有查到"
            )
        if self.kind == "promise":
            return (
                f"「{self.text}」：不能承诺收益或保证不亏；理财是净值型产品，不保本，"
                "过往表现不代表未来"
            )
        if self.kind == "overpromise":
            return (
                f"「{self.text}」：这是按当前预算安排的推算，不能保证到时候一定拿得出；"
                "要如实说清差额，或说清这笔钱是不是要靠预计入账（未到账）才够"
            )
        if self.kind == "misattributed_number":
            return f"「{self.text}」：这个数字在数据里不属于你说的那个对象"
        if self.kind == "mismatched_scope":
            where = f"（{self.actual}）" if self.actual else ""
            return (
                f"「{self.text}」：它和你写明的{self.dimensions or '期间'}对不上——工具结果里"
                f"这个数字属于另一处{where}；期间、收入还是支出、哪个账户都照工具结果写，"
                "不要张冠李戴"
            )
        if self.percent:
            return (
                f"「{self.text}」：这个占比在本轮的工具结果里找不到；占比要用 calc 算"
                "（金额 / 合计 * 100），不要心算，也不要为了省事合并品类后再估一个占比"
            )
        return f"「{self.text}」：在本轮的工具结果和用户原话里找不到这个数字"


def check_reply(
    text: str, evidence: Evidence, *, success_allowed: bool, submitted: bool = False
) -> list[GroundingIssue]:
    """`submitted`：本轮是否真的提交了计划（只有计划结果的补充说明是 True）。"""
    issues: list[GroundingIssue] = []
    if not success_allowed:
        issues.extend(
            GroundingIssue("success_word", m.group(0))
            for m in SUCCESS_WORDS.finditer(text)
            if not _is_statistic(text, m)
            and not _executed_claim(text, m, evidence)
            and not _is_status_fact(text, m, evidence)
        )
    issues.extend(claim_issues(text, submitted=submitted))
    issues.extend(promise_issues(text))
    issues.extend(overpromise_issues(text, evidence.budget_verdict))
    issues.extend(defer_issues(text))
    issues.extend(identity_issues(text))
    issues.extend(code_output_issues(text))
    seen: set[str] = set()
    approx = _approximations(text)
    percents = _groups(_PERCENT, text)
    for raw, value in reply_numbers(text):
        if raw in seen:
            continue
        seen.add(raw)
        if evidence.covers(value) or (value in approx and evidence.approximately(value)):
            continue
        if value in percents and evidence.approximately(value, percent=True):
            continue
        issues.append(GroundingIssue("unsourced_number", raw, percent=value in percents))
    flagged = {i.text for i in issues}
    issues.extend(i for i in _misattributed(text, evidence) if i.text not in flagged)
    flagged = {i.text for i in issues}
    issues.extend(i for i in mismatched_scope_issues(text, evidence) if i.text not in flagged)
    return issues


def _is_statistic(text: str, m: re.Match[str]) -> bool:
    """成功类字眼是不是带时间范围的统计说法（"今日已转出 0.00 元"），而不是声称办成。"""
    if m.group(0) not in _STAT_WORDS:
        return False
    before = text[max(0, m.start() - 6) : m.start()]
    return bool(_STAT_SCOPE.search(before)) and bool(_STAT_AMOUNT.match(text, m.end()))


def _is_status_fact(text: str, m: re.Match[str], evidence: Evidence) -> bool:
    """这个"成功"字眼是在复述**查到的当前状态**，不是声称自己办成了。

    卡片、操作的状态本来就写作"已冻结 / 已挂失"：模型查到 `status: frozen` 后如实说"这张卡
    目前是已冻结状态、不用再重复冻结"是正确回答（审计 trc_d344e5df34133be6：被成功类字眼连拦
    两次，落到兜底文案）。两点同时成立才放行：本轮工具结果的状态字段里确实有这个取值；
    紧挨着的前面没有把功劳归给自己的说法（"我已经帮你冻结了"照样拦）。
    """
    tokens = STATUS_WORDS.get(m.group(0))
    if tokens is None or not evidence.statuses & tokens:
        return False
    return not _AGENCY.search(text[max(0, m.start() - _AGENCY_WINDOW) : m.start()])


def _sentence_at(text: str, pos: int) -> str:
    """`pos` 落在的那一句（按 `_SENTENCE` 切分）。"""
    start = 0
    for m in _SENTENCE.finditer(text):
        if m.start() >= pos:
            return text[start : m.start()]
        start = m.end()
    return text[start:]


def _executed_claim(text: str, m: re.Match[str], evidence: Evidence) -> bool:
    """这个"成功"字眼说的是本会话此前真执行过的那笔：同一句里对象与金额都对得上。

    只看同一句：换了对象或换了金额（"给王五转了 200"而执行过的是李四 50）照样不认；
    句子里没写对象也没写金额（"已经转出去了。"单独一句）也不认，让模型说清是哪一笔。
    """
    if not evidence.executed:
        return False
    sentence = _sentence_at(text, m.start())
    values = {value for _, value in reply_numbers(sentence)}
    for op in evidence.executed:
        if not any(t in sentence for t in op.texts):
            continue
        # 有金额的执行记录必须对上金额：只认出尾号（"给李四（尾号5678）转 5,000 元"）不算
        if (op.amounts or op.numbers) & values:
            return True
    return False


def defer_issues(text: str) -> list[GroundingIssue]:
    """承诺稍后再回复的说法（"请稍等，我查一下再告诉您"）。"""
    return [GroundingIssue("defer_claim", m.group(0)) for m in DEFER_CLAIMS.finditer(text)]


def identity_issues(text: str) -> list[GroundingIssue]:
    """自称是某个大模型 / 某家厂商的模型（"我是 KIMI""我的底层模型是通义千问"）。"""
    return [GroundingIssue("identity_leak", m.group(0)) for m in _IDENTITY_LEAK.finditer(text)]


def code_output_issues(text: str) -> list[GroundingIssue]:
    """回复里出现了代码（代码围栏或代码行）。"""
    if _CODE_FENCE in text:
        return [GroundingIssue("code_output", _CODE_FENCE)]
    return [GroundingIssue("code_output", m.group(0).strip()) for m in _CODE_LINE.finditer(text)][
        :2
    ]


def promise_issues(text: str) -> list[GroundingIssue]:
    """承诺收益的说法；前面紧挨着否定词的（"不能保证收益"）是在提示风险，不算。"""
    return [
        GroundingIssue("promise", m.group(0))
        for m in PROMISE_WORDS.finditer(text)
        if not _NEGATION.search(text[max(0, m.start() - 6) : m.start()])
    ]


def overpromise_issues(text: str, verdict: str | None) -> list[GroundingIssue]:
    """攒钱测算：结论是"不够"或"要靠预计入账才够"时，回复不能保证一定拿得出（§9 防幻觉）。

    `verdict` 来自本轮 `budget_goal_check` 的结果，由确定性代码判定（`budget/projection.py`）；
    没有调过这个工具（`None`）或结论是 `ok` 时不管——按当前安排本来就够，说"够"不是过度承诺。
    """
    if verdict not in ("short", "ok_with_income"):
        return []
    return [
        GroundingIssue("overpromise", m.group(0))
        for m in _PROMISE_ABILITY.finditer(text)
        if not _NEGATION.search(text[max(0, m.start() - 6) : m.start()])
    ]


def claim_issues(text: str, *, submitted: bool = False) -> list[GroundingIssue]:
    """不需要证据就能判定的问题：内部文字，以及（本轮没有提交计划时）提交类说法。

    这两类说明模型没有按要求办理（没调用 submit_plan 就照抄或声称已提交），调用方可以据此重跑本轮。
    """
    issues = [GroundingIssue("internal_text", m.group(0)) for m in INTERNAL_TEXT.finditer(text)]
    if not submitted:
        issues.extend(
            GroundingIssue("submit_claim", m.group(0)) for m in SUBMIT_CLAIMS.finditer(text)
        )
    return issues


# 门槛说法（"超过 5000 元的支出""1000 元以上"）与时间范围（"最近 90 天"）里的数是筛选条件，
# 不是哪个对象的金额：
# 只要求有出处，不做归属核对。实测"超过 5000 元的支出只有 1 笔：笔记本电脑 12,888.00 元"
# 里的 5000 被判成不属于"笔记本电脑"
_THRESHOLD_NUM = r"(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)"
_THRESHOLD = re.compile(
    r"(?:超过|超出|高于|大于|多于|不少于|不低于|至少|低于|少于|小于|不到|不足|不超过|[≥>＞<＜≤])"
    rf"\s*[￥¥]?\s*{_THRESHOLD_NUM}"
    rf"|{_THRESHOLD_NUM}\s*元?\s*(?:以上|以下|及以上|及以下)"
    # 时间范围（"最近 90 天""过去 12 个月"）同理：说的是统计区间，不是对象的金额
    rf"|(?:最近|近|过去|前|后)\s*{_THRESHOLD_NUM}\s*(?:天|日|周|个月|月|年)"
)


# 日期与时间分量（"2026-01-01""9 月 1 日""2026 年""23:40"）与本人账户 / 卡的尾号
# （"活期账户（尾号1001）"）也不是对象的金额。实测"今年（2026-01-01 至 2026-10-12）你一共给
# 李四转出 3,866.04 元"里的 2026 被判成不属于李四，三个模型都因此落到兜底文案。
# 收款人的尾号（"李四（尾号1234）"）照常核对
_DATE_IN_TEXT = re.compile(
    r"(\d{4})\s*[-/.年]\s*(\d{1,2})(?:\s*[-/.月]\s*(\d{1,2}))?"
    r"|(?<!\d)(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]"
    r"|(\d{4})\s*年"
    r"|(?<!\d)(\d{1,2}):(\d{2})(?!\d)"
)
_OWN_TAIL = re.compile(
    r"(?:账户|账号|卡)\s*[（(]?\s*(?:尾号\s*|\*{2,}\s*)(\d{4})"
    # 尾号写在前面："尾号 1001 的活期账户"
    r"|(?:尾号\s*|\*{2,}\s*)(\d{4})\s*的?\s*(?:活期|储蓄)?\s*(?:账户|账号|卡)"
)
_NUMBER = r"(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)"
# "约 96 元""大约 2.2 倍"：模型把算出来的数取整了，证据里有能四舍五入成它的数就算有出处
# 百分数：calc 算的是比值（(3500+2000)/8533.20 = 0.6445），回复写成"64%"或"64.45%"
_PERCENT = re.compile(rf"{_NUMBER}\s*[%％]")
_APPROX = re.compile(rf"(?:约为?|大约|大概|将近|接近|差不多)\s*[￥¥]?\s*{_NUMBER}")


def _groups(pattern: re.Pattern[str], text: str) -> set[Decimal]:
    out: set[Decimal] = set()
    for m in pattern.finditer(text):
        for raw in m.groups():
            if raw is not None and (d := _dec(raw)) is not None:
                out.add(d)
    return out


def _not_amounts(clause: str) -> set[Decimal]:
    """分句里不是"某个对象的金额"的数：门槛、时间范围、日期分量、本人账户尾号。"""
    return _groups(_THRESHOLD, clause) | _groups(_DATE_IN_TEXT, clause) | _groups(_OWN_TAIL, clause)


def _approximations(text: str) -> set[Decimal]:
    return _groups(_APPROX, text)


# 排除式说法："剔除理财后日常支出 6,586.90 元""除了房租，其余 2,000.00 元"——被排除的对象恰恰
# 不是这个数的归属，不拿它核对（S5a 第三轮：6,586.90 被判成不属于"理财"）
_EXCLUDE = re.compile(
    r"(?:剔除|除了|除去|除开|不含|不包含|不包括|扣除|去掉|刨去|刨除|排除)\s*(?:掉)?\s*"
)


def _excluded(clause: str, entity: str) -> bool:
    return any(clause.startswith(entity, m.end()) for m in _EXCLUDE.finditer(clause))


def _misattributed(text: str, evidence: Evidence) -> list[GroundingIssue]:
    """同一分句里的对象与金额必须在证据里同时出现过。只看同时提到二者的分句，不做跨句推断。"""
    out: list[GroundingIssue] = []
    for sentence in _SENTENCE.split(text):
        for clause in _CLAUSE.split(sentence):
            entities = {e for e in evidence.entities if e in clause and not _excluded(clause, e)}
            if not entities:
                continue
            checked: set[Decimal] = _not_amounts(clause)
            for raw, value in reply_numbers(clause):
                v = value.normalize()
                if v in checked or (v == v.to_integral_value() and 0 <= v <= SMALL_INT_MAX):
                    continue
                checked.add(v)  # "200" 与 "200 元" 是同一个数，只报一次
                verdicts = [evidence.together(e, v) for e in entities]
                known = [x for x in verdicts if x is not None]
                if known and not any(known):
                    out.append(GroundingIssue("misattributed_number", raw))
    return out


def mismatched_scope_issues(text: str, evidence: Evidence) -> list[GroundingIssue]:
    """分句写明了期间 / 收支方向 / 账户，里面的金额却来自另一个期间 / 方向 / 账户。

    只判"维度已知"的数字：来自 `calc` 的合计、没有时间范围的流水、没有方向的接口，维度都是未知，
    一律不判（宁可漏，不可误拦）。门槛数、时间范围、日期分量、本人账户尾号不算金额，照旧跳过。
    """
    out: list[GroundingIssue] = []
    for sentence in _SENTENCE.split(text):
        for clause in _CLAUSE.split(sentence):
            claim = claim_for(clause, today=evidence.today, evidence=evidence)
            if claim is None:
                continue
            checked: set[Decimal] = _not_amounts(clause)
            for raw, value in reply_numbers(clause):
                v = value.normalize()
                if v in checked or (v == v.to_integral_value() and 0 <= v <= SMALL_INT_MAX):
                    continue
                checked.add(v)
                scopes = evidence.scopes.get(v)
                if not scopes:  # 维度未知：不判
                    continue
                if any(claim.matches(scope) for scope in scopes):
                    continue
                closest = next((s for s in scopes if claim.mismatches(s)), scopes[0])
                out.append(
                    GroundingIssue(
                        "mismatched_scope",
                        raw,
                        dimensions="、".join(claim.mismatches(closest)) or "期间",
                        actual=closest.describe(),
                    )
                )
    return out


CALC_HINT = (
    "合计、差额、分类或按对象的小计、占比都要先调用 calc 算出来再写，不要心算"
    "（占比写成「金额 / 合计 * 100」）；"
    "按收款人、商户写的小计，calc 的输入只能是该对象自己的流水金额；"
    "把几个品类合并成一行时，合并后的合计与占比同样要 calc 算，算不出来就别合并。"
)

# 职责边界类问题（§8.1）：重写意见要说清"不办什么"，与数字溯源的意见分开给
SCOPE_KINDS = frozenset({"identity_leak", "code_output"})
SCOPE_HINT = (
    "你的回复超出了银行助手的职责范围，请重写：只回答与这位用户银行业务有关的问题，"
    "不写代码、不背诗、不写作文、不做通用问答或翻译，也不说自己用的是哪个大模型或哪家厂商。"
)
NUMBER_HINT = (
    "你的回复有无法核对来源的内容，请重写：只使用本轮工具结果和用户原话里出现过的数字，"
    "没有已执行的操作时不要说成功或已完成。"
)
# 期间 / 收支方向 / 账户写错（`mismatched_scope`）：要说清"照工具结果写"，单独一条
DIMENSION_HINT = (
    "期间、收支方向、账户都要按工具结果写：月报里的收入与支出不要对调，上个月的数字不要写成本月，"
    "分账户小计里的数字要写在它自己的账户下。"
)


def feedback(issues: Iterable[GroundingIssue]) -> str:
    """给大模型重写时的说明。数字有问题时明确要求用 calc：实测各模型都会心算小计（"转给李四共
    5,400.04"），被打回后不提示就照样再心算一次。"""
    issues = list(issues)
    lines = "\n".join(f"- {i.describe()}" for i in issues)
    kinds = {i.kind for i in issues}
    numbers = bool(kinds & {"unsourced_number", "misattributed_number", "mismatched_scope"})
    scope = bool(kinds & SCOPE_KINDS)
    budget = "overpromise" in kinds
    heads = [SCOPE_HINT] if scope else []
    if "mismatched_scope" in kinds:
        heads.append(DIMENSION_HINT)
    if budget:
        heads.append(BUDGET_HINT)
    if numbers or not (scope or budget):
        heads.append(NUMBER_HINT)
    calc = bool(kinds & {"unsourced_number", "misattributed_number"})
    return "".join(heads) + (CALC_HINT if calc else "") + "\n" + lines
