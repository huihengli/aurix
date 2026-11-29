"""本地写工具的参数规则（长期记忆、定时提醒、AA 跟踪、每月固定收入、自动存钱），由计划校验器调用。

这些数据之后会进入上下文、决定提醒发给谁、多少钱，所以和户名一样只认用户自己说的：
- 关系、称呼、备注、AA 名称与参与人、固定收入名称、存钱用途：必须**逐字**出现在用户本会话的话里
  （工具返回里的备注、商户名、对方名称进不了记忆，§11 防记忆投毒）；不含号码、引用编号、占位符；
- 生日、每月几号、提醒日期、存钱截止日、"每 N 天"：用户原话里必须说过这个月日 / 日子 / 间隔；
- 金额：定时转账的金额按扣款金额校验（用户原话或 calc），AA 每人应收、存钱目标金额同样只认
  用户原话或 calc；**存钱的每期金额与期数不在这里**——那是 `savings/planner.py` 按目标与截止日算的，
  模型填 `per_amount` 会被判成 `ARG_UNKNOWN`；
- `payee_id`、账户 ID、存钱计划编号由来源校验的 ID 登记表 / 本会话查询结果负责。
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from aurix_agent.bank.registry import IdKind
from aurix_agent.ingress.normalize import to_halfwidth
from aurix_agent.memory.store import (
    MAX_LABEL_LEN,
    MAX_NAME_LEN,
    MAX_RELATIONS,
    PREFERENCE_KEYS,
    normalize_birthday,
)
from aurix_agent.provenance import AmountProvenanceError, IdProvenanceError, ProvenanceContext
from aurix_agent.provenance.ids import check_id
from aurix_agent.savings import (
    MAX_CADENCE_DAYS,
    SavingsError,
)
from aurix_agent.savings import (
    MAX_DAYS as SAVINGS_MAX_DAYS,
)
from aurix_agent.savings import (
    MAX_PLANS_PER_ACCOUNT as SAVINGS_PER_ACCOUNT,
)
from aurix_agent.savings import (
    MAX_PLANS_PER_USER as SAVINGS_PER_USER,
)
from aurix_agent.savings import (
    schedule as savings_schedule,
)
from aurix_agent.savings.store import MAX_PURPOSE_LEN
from aurix_agent.triggers.store import (
    AA_MAX_DAYS,
    MAX_AA,
    MAX_DAY_OF_MONTH,
    MAX_NOTE_LEN,
    MAX_PARTICIPANTS,
    MAX_SCHEDULES,
    SCHEDULE_MAX_DAYS,
)

AddIssue = Callable[[str, str, str | None], None]
SCHEDULE_KINDS = ("transfer", "reminder")
MAX_TITLE_LEN = 20
_BAD_TEXT = re.compile(r"\d{5,}|sec_|ext_|\*|[\[\]【】<>{}〔〕]")
_CN_DIGITS = {
    "一": 1,
    "二": 2,
    "两": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
}
_CN_NUM = r"[一二两三四五六七八九十]{1,3}"


@dataclass(frozen=True)
class LocalFacts:
    """校验本地写工具需要的状态（来自本地存储，按用户）。"""

    relations: frozenset[str] = frozenset()  # 已记住的关系标签
    preferences: frozenset[str] = frozenset()
    trigger_ids: frozenset[str] = frozenset()  # 本会话见过的提醒 / 跟踪编号
    active_schedules: int = 0
    active_aa: int = 0
    savings_ids: frozenset[str] = frozenset()  # 本会话见过的存钱计划编号
    active_savings: int = 0  # 该用户进行中 / 待处理的存钱计划数
    savings_by_account: Mapping[str, int] = field(default_factory=dict)  # 账户 → 计划数


def _cn_to_int(text: str) -> int | None:
    """一到三十一的中文数字（"十一""二十二""三十一"）。"""
    if not text or any(c not in _CN_DIGITS and c != "十" for c in text):
        return None
    if "十" not in text:
        return _CN_DIGITS.get(text) if len(text) == 1 else None
    head, _, tail = text.partition("十")
    tens = _CN_DIGITS.get(head, 0) if head else 1
    ones = _CN_DIGITS.get(tail, 0) if tail else 0
    if (head and head not in _CN_DIGITS) or (tail and tail not in _CN_DIGITS):
        return None
    return tens * 10 + ones


def _arabic(text: str) -> str:
    """把月日里的中文数字换成阿拉伯数字（"十一月二十二日" → "11月22日"），其余原样。"""
    t = to_halfwidth(text)

    def sub(m: re.Match[str]) -> str:
        n = _cn_to_int(m.group(1))
        return f"{n}{m.group(2)}" if n is not None else m.group(0)

    return re.sub(f"({_CN_NUM})([月日号])", sub, t)


def month_day_mentioned(month: int, day: int, texts: Iterable[str]) -> bool:
    pat = re.compile(rf"(?<!\d)0?{month}\s*(?:月|-|/|\.)\s*0?{day}(?!\d)")
    return any(pat.search(_arabic(t)) for t in texts)


def day_mentioned(day: int, texts: Iterable[str]) -> bool:
    pat = re.compile(rf"(?<!\d)0?{day}\s*[号日](?!\d)")
    for t in texts:
        a = _arabic(t)
        if pat.search(a) or (day == 1 and "月初" in a):
            return True
    return False


_CN_SMALL = {
    1: "一",
    2: "两",
    3: "三",
    4: "四",
    5: "五",
    6: "六",
    7: "七",
    8: "八",
    9: "九",
    10: "十",
}


def cadence_mentioned(days: int, texts: Iterable[str]) -> bool:
    """用户原话里说过"每 N 天 / 每 N 日"；"每天"对应 1 天，"每周"对应 7 天。"""
    forms = {rf"每\s*0?{days}\s*[天日]"}
    chinese = _CN_SMALL.get(days)
    if chinese is not None:
        forms.add(rf"每\s*{chinese}\s*[天日]")
    if days == 1:
        forms.add(r"每\s*天")
    if days == 7:
        forms.add(r"每\s*周")
        forms.add(r"每\s*星期")
    pats = [re.compile(f) for f in forms]
    return any(p.search(to_halfwidth(t)) for t in texts for p in pats)


def _decimal(value: Any) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, str | int | Decimal):
        return None
    try:
        d = Decimal(str(value))
    except InvalidOperation:
        return None
    return d if d.is_finite() and d > 0 and d == d.quantize(Decimal("0.01")) else None


class _Rules:
    def __init__(
        self, prov: ProvenanceContext, facts: LocalFacts, today: date, add: AddIssue
    ) -> None:
        self.prov = prov
        self.facts = facts
        self.today = today
        self.add = add
        self.texts = prov.names.user_texts()

    def user_text(self, value: Any, field: str, what: str, max_len: int, min_len: int = 1) -> bool:
        """文字必须逐字来自用户原话，且不像号码、引用编号或占位符。"""
        if not isinstance(value, str) or not min_len <= len(value.strip()) <= max_len:
            self.add("ARG_INVALID", f"{what}须为 {min_len}–{max_len} 个字", field)
            return False
        if _BAD_TEXT.search(value):
            self.add("ARG_INVALID", f"{what}里不能有号码、引用编号或占位符", field)
            return False
        if not self.prov.names.quoted_by_user(value):
            self.add(
                "TEXT_UNSOURCED",
                f"{what}必须逐字来自用户原话（工具返回的内容不能写进记忆或提醒），请向用户确认",
                field,
            )
            return False
        return True

    def person(self, value: Any, field: str, what: str) -> None:
        if self.user_text(value, field, what, MAX_NAME_LEN, 2) and re.search(r"\d", value):
            self.add("ARG_INVALID", f"{what}里不能有数字", field)

    def amount(self, value: Any, field: str) -> None:
        if _decimal(value) is None:
            self.add("ARG_INVALID", "金额须为大于 0、最多两位小数的数字字符串", field)
            return
        try:
            self.prov.amounts.check(str(value), debit=True)
        except AmountProvenanceError as e:
            self.add(e.code, str(e), field)

    def iso_date(self, value: Any, field: str, max_days: int) -> date | None:
        try:
            d = date.fromisoformat(str(value))
        except ValueError:
            self.add("DATE_INVALID", "日期必须是 ISO 格式（YYYY-MM-DD）", field)
            return None
        if not self.today <= d <= self.today + timedelta(days=max_days):
            self.add("DATE_INVALID", f"日期须在今天到 {max_days} 天之内", field)
            return None
        return d

    # ---------------- 各工具 ----------------

    def remember_relation(self, a: Mapping[str, Any]) -> None:
        label = a.get("relation")
        self.user_text(label, "relation", "关系", MAX_LABEL_LEN)
        if not any(a.get(k) is not None for k in ("payee_id", "name", "birthday")):
            self.add("ARG_MISSING", "要记住什么：收款人（payee_id）、称呼或生日至少给一项", None)
        if a.get("name") is not None:
            self.person(a["name"], "name", "称呼")
        if a.get("birthday") is not None:
            md = normalize_birthday(a["birthday"])
            if md is None:
                self.add("DATE_INVALID", "生日写成 MM-DD（如 11-22）", "birthday")
            elif not month_day_mentioned(int(md[:2]), int(md[3:]), self.texts):
                self.add(
                    "DATE_UNSOURCED", "生日必须是用户原话里说过的月日，请向用户确认", "birthday"
                )
        if isinstance(label, str) and label not in self.facts.relations:
            if len(self.facts.relations) >= MAX_RELATIONS:
                self.add("MEMORY_QUOTA", f"最多记住 {MAX_RELATIONS} 个关系", "relation")

    def remember_preference(self, a: Mapping[str, Any]) -> None:
        key, value = a.get("key"), a.get("value")
        if key not in PREFERENCE_KEYS:
            self.add("ARG_INVALID", "可记住的偏好：" + " / ".join(PREFERENCE_KEYS), "key")
            return
        if key == "default_account":
            try:
                check_id(value, (IdKind.ACCOUNT,), self.prov.ids)
            except IdProvenanceError as e:
                self.add(e.code, "默认付款账户必须是本会话查询结果里的账户 ID", "value")
        else:
            self.person(value, "value", "称呼")

    def forget_memory(self, a: Mapping[str, Any]) -> None:
        rel, pref = a.get("relation"), a.get("preference")
        if (rel is None) == (pref is None):
            self.add("ARG_INVALID", "一次忘掉一条：relation 与 preference 二选一", None)
        elif rel is not None and rel not in self.facts.relations:
            self.add("MEMORY_NOT_FOUND", "长期记忆里没有这个关系", "relation")
        elif pref is not None and pref not in self.facts.preferences:
            self.add("MEMORY_NOT_FOUND", "长期记忆里没有这个偏好", "preference")

    def schedule_create(self, a: Mapping[str, Any]) -> None:
        kind = a.get("kind")
        if kind not in SCHEDULE_KINDS:
            self.add("ARG_INVALID", "kind 只能是 transfer（定时转账提醒）或 reminder", "kind")
        self.user_text(a.get("note"), "note", "提醒事项", MAX_NOTE_LEN)
        if kind == "transfer":
            # 金额的格式与来源（按扣款金额）由校验器的通用检查负责
            for k in ("payee_id", "amount"):
                if a.get(k) is None:
                    self.add("ARG_MISSING", f"定时转账提醒需要 {k}（收款人须是已保存的收款人）", k)
        elif kind == "reminder":
            for k in ("payee_id", "amount", "from_account_id"):
                if a.get(k) is not None:
                    self.add("ARG_UNKNOWN", f"普通提醒不接受 {k}", k)
        day, on = a.get("day_of_month"), a.get("date")
        if (day is None) == (on is None):
            self.add("ARG_INVALID", "day_of_month（每月几号）与 date（某一天）二选一", None)
        elif day is not None:
            if isinstance(day, bool) or not isinstance(day, int):
                self.add("ARG_INVALID", "day_of_month 须为整数", "day_of_month")
            elif not 1 <= day <= MAX_DAY_OF_MONTH:
                self.add("ARG_INVALID", "每月的日子须在 1–28 日之间", "day_of_month")
            elif not day_mentioned(day, self.texts):
                self.add("DATE_UNSOURCED", "每月几号必须是用户原话里说过的", "day_of_month")
        elif (d := self.iso_date(on, "date", SCHEDULE_MAX_DAYS)) is not None:
            if d <= self.today:
                self.add("DATE_INVALID", "提醒日期须晚于今天", "date")
            elif not (
                month_day_mentioned(d.month, d.day, self.texts) or day_mentioned(d.day, self.texts)
            ):
                self.add("DATE_UNSOURCED", "提醒日期必须是用户原话里说过的日子", "date")
        if self.facts.active_schedules >= MAX_SCHEDULES:
            self.add("TRIGGER_QUOTA", f"最多 {MAX_SCHEDULES} 个进行中的定时提醒", None)

    def income_create(self, a: Mapping[str, Any]) -> None:
        """每月固定收入（工资、收租）：只认用户自己说的名称、金额与日子。

        它只进预算日历的"预计入账"，不参与可用余额、预留与扣款判断，所以没有收款方、
        没有付款账户，也不接受某一天一次性的写法（`date`）——每月的日子统一用 `day_of_month`。
        """
        self.user_text(a.get("name"), "name", "收入名称", MAX_NOTE_LEN)
        self.amount(a.get("amount"), "amount")
        day = a.get("day_of_month")
        if isinstance(day, bool) or not isinstance(day, int):
            self.add("ARG_INVALID", "day_of_month 须为整数", "day_of_month")
        elif not 1 <= day <= MAX_DAY_OF_MONTH:
            self.add("ARG_INVALID", "每月入账日须在 1–28 日之间", "day_of_month")
        elif not day_mentioned(day, self.texts):
            self.add("DATE_UNSOURCED", "每月几号必须是用户原话里说过的", "day_of_month")
        account = a.get("account_id")
        if account is not None:
            try:
                check_id(account, (IdKind.ACCOUNT,), self.prov.ids)
            except IdProvenanceError as e:
                self.add(e.code, "入账账户必须是本会话查询结果里的账户 ID", "account_id")
        for k in ("payee_id", "date", "from_account_id", "kind", "note"):
            if a.get(k) is not None:
                self.add("ARG_UNKNOWN", f"固定收入不接受 {k}", k)
        if self.facts.active_schedules >= MAX_SCHEDULES:
            self.add("TRIGGER_QUOTA", f"最多 {MAX_SCHEDULES} 个进行中的定时提醒与固定收入", None)

    def savings_create(self, a: Mapping[str, Any]) -> None:
        """自动存钱：只认用户说的用途、目标金额、截止日与"每 N 天"。

        每期金额、期数、逐期日期由 `savings/planner.py` 按这几项算出来（模型多写 `per_amount`
        之类的字段会被判成 `ARG_UNKNOWN`）：分摊结果要进确认框、进账本哈希，不能由大模型给。
        """
        self.user_text(a.get("purpose"), "purpose", "存钱用途", MAX_PURPOSE_LEN)
        self.amount(a.get("target_amount"), "target_amount")
        deadline = self.iso_date(a.get("deadline"), "deadline", SAVINGS_MAX_DAYS)
        if deadline is not None:
            if deadline <= self.today:
                self.add(
                    "DATE_INVALID",
                    "截止日要晚于今天；当天就要用的钱请改成资金预留（reserve_create）",
                    "deadline",
                )
            elif not (
                month_day_mentioned(deadline.month, deadline.day, self.texts)
                or day_mentioned(deadline.day, self.texts)
            ):
                self.add(
                    "DATE_UNSOURCED", "截止日必须是用户原话里说过的日子，请向用户确认", "deadline"
                )
        cadence = a.get("cadence_days")
        if cadence is not None:
            if (
                isinstance(cadence, bool)
                or not isinstance(cadence, int)
                or not 1 <= cadence <= MAX_CADENCE_DAYS
            ):
                self.add(
                    "ARG_INVALID",
                    f"每 N 天存一次的 N 须在 1–{MAX_CADENCE_DAYS} 之间",
                    "cadence_days",
                )
            elif not cadence_mentioned(cadence, self.texts):
                self.add(
                    "DATE_UNSOURCED",
                    "每 N 天存一次必须是用户原话里说过的（每周 = 7 天；没说过就填 null）",
                    "cadence_days",
                )
        account = a.get("account_id")
        if account is not None:
            try:
                check_id(account, (IdKind.ACCOUNT,), self.prov.ids)
            except IdProvenanceError as e:
                self.add(e.code, "付款账户必须是本会话查询结果里的账户 ID", "account_id")
        if isinstance(account, str) and (
            self.facts.savings_by_account.get(account, 0) >= SAVINGS_PER_ACCOUNT
        ):
            self.add(
                "SAVINGS_QUOTA",
                f"每个账户最多 {SAVINGS_PER_ACCOUNT} 个进行中的存钱计划",
                "account_id",
            )
        if self.facts.active_savings >= SAVINGS_PER_USER:
            self.add("SAVINGS_QUOTA", f"最多 {SAVINGS_PER_USER} 个存钱计划", None)
        target = _decimal(a.get("target_amount"))
        step = cadence if isinstance(cadence, int) and not isinstance(cadence, bool) else 1
        if target is not None and deadline is not None and deadline > self.today:
            try:
                savings_schedule(self.today, deadline, target, step)
            except SavingsError as e:
                self.add(e.code, str(e), None)

    def savings_cancel(self, a: Mapping[str, Any]) -> None:
        plan_id = a.get("plan_id")
        if not isinstance(plan_id, str) or plan_id not in self.facts.savings_ids:
            self.add(
                "SAVINGS_UNSEEN",
                "要停用的存钱计划必须是本会话见过的（先调用 savings_list）",
                "plan_id",
            )

    def savings_adjust(self, a: Mapping[str, Any]) -> None:
        """调整计划：只认用户说的新目标金额与新截止日，每期金额与期数仍由代码分摊。"""
        plan_id = a.get("plan_id")
        if not isinstance(plan_id, str) or plan_id not in self.facts.savings_ids:
            self.add(
                "SAVINGS_UNSEEN",
                "要调整的存钱计划必须是本会话见过的（先调用 savings_list）",
                "plan_id",
            )
        target, raw = a.get("target_amount"), a.get("deadline")
        if target is None and raw is None:
            self.add("ARG_MISSING", "调整计划至少要给新的目标金额或新的截止日", None)
            return
        if target is not None:
            self.amount(target, "target_amount")
        if raw is not None:
            deadline = self.iso_date(raw, "deadline", SAVINGS_MAX_DAYS)
            if deadline is not None:
                if deadline <= self.today:
                    self.add(
                        "DATE_INVALID",
                        "新的截止日要晚于今天；不想继续攒的话可以直接停用计划",
                        "deadline",
                    )
                elif not (
                    month_day_mentioned(deadline.month, deadline.day, self.texts)
                    or day_mentioned(deadline.day, self.texts)
                ):
                    self.add(
                        "DATE_UNSOURCED",
                        "新的截止日必须是用户原话里说过的日子，请向用户确认",
                        "deadline",
                    )

    def aa_track(self, a: Mapping[str, Any]) -> None:
        self.user_text(a.get("title"), "title", "AA 名称", MAX_TITLE_LEN)
        people = a.get("participants")
        if not isinstance(people, list) or not 1 <= len(people) <= MAX_PARTICIPANTS:
            self.add("ARG_INVALID", f"participants 须为 1–{MAX_PARTICIPANTS} 人", "participants")
            people = []
        names: set[str] = set()
        for p in people:
            if not isinstance(p, Mapping) or set(p) != {"name", "amount"}:
                self.add("ARG_INVALID", "每位参与人只写 name 与 amount", "participants")
                continue
            self.person(p["name"], "participants", "参与人称呼")
            self.amount(p["amount"], "participants")
            if p["name"] in names:
                self.add("ARG_INVALID", "参与人重复", "participants")
            names.add(str(p["name"]))
        if a.get("until") is not None:
            self.iso_date(a["until"], "until", AA_MAX_DAYS)
        if self.facts.active_aa >= MAX_AA:
            self.add("TRIGGER_QUOTA", f"最多 {MAX_AA} 个进行中的 AA 跟踪", None)

    def trigger_cancel(self, a: Mapping[str, Any]) -> None:
        if a.get("trigger_id") not in self.facts.trigger_ids:
            self.add(
                "TRIGGER_UNSEEN",
                "要取消的提醒必须是本会话见过的（先调用 trigger_list）",
                "trigger_id",
            )


def check_local_args(
    tool: str,
    args: Mapping[str, Any],
    *,
    prov: ProvenanceContext,
    facts: LocalFacts,
    today: date,
    add: AddIssue,
) -> None:
    r = _Rules(prov, facts, today, add)
    rules: Mapping[str, Callable[[Mapping[str, Any]], None]] = {
        "remember_relation": r.remember_relation,
        "remember_preference": r.remember_preference,
        "forget_memory": r.forget_memory,
        "schedule_create": r.schedule_create,
        "income_create": r.income_create,
        "savings_create": r.savings_create,
        "savings_adjust": r.savings_adjust,
        "savings_cancel": r.savings_cancel,
        "aa_track": r.aa_track,
        "trigger_cancel": r.trigger_cancel,
    }
    rule = rules.get(tool)
    if rule is not None:
        rule(args)
