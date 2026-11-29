"""预算日历的逐日推算内核（`docs/实施计划.md` S12、`docs/Agent详细设计.md` §10.8）。

对话里的"某个日子能不能攒出这笔钱"与预算日历页用的是同一份数据：银行代扣、Aurix 定时转账
提醒、每月固定收入、Aurix 预留。这里只做纯计算：输入一份 `Snapshot`，输出逐日余额与可支配，
以及针对某个目标的判定（`assess`）。没有 I/O、不调大模型，金额全程 `Decimal`。

两套口径是刻意的，不能混用：

- **安全口径**（`spendable`）= 银行余额 − 仍有预留的剩余占用 − 自动存钱计划的期次占用
  − 无 `fund_from` 的未终态扣款（与 `ReservationLedger.aurix_available` 同一口径，
  `docs/Agent详细设计.md` §17.3、`docs/自动存钱设计.md` §3.2）。没到账的固定收入**不算**——
  §10.7：没到账的钱不能当成已经有的钱。存钱的期次不改变银行余额（钱还在账户里），只减可支配；
  它也不进 `net`（不是花掉，是自己的钱挪进信封）；
- **含预计收入口径**：只用于告诉用户"如果工资按时到账就够"，不能当成可花的钱。有两个粒度——
  `Day.spendable_with_income` 是**当天**那笔预计入账（页面展示口径），
  `Goal.available_on_target_with_income` 是**累计到目标日**的所有预计入账（判定口径）：
  "工资 12 月 10 日到账、12 月 20 日想花"只能用后者回答。

某一天的可支配只说明"那天结束时还剩多少能花"；判定能不能拿出 A 元就是
`spendable(目标日) >= A`，目标那笔钱本身不计入可支配。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from typing import Literal

from aurix_agent.provenance import add_months

ZERO = Decimal("0.00")
CENT = Decimal("0.01")
# 与 `reserve.ledger.MAX_DAYS` 一致：再远的日子推算没有意义（也挡住"十年后买房"这类问题）
MAX_HORIZON_DAYS = 366
Direction = Literal["out", "in"]
Verdict = Literal["ok", "ok_with_income", "short"]


def money(value: Decimal) -> str:
    """对外金额：最多两位小数的字符串。"""
    return f"{value.quantize(CENT):f}"


@dataclass(frozen=True)
class Flow:
    """一笔预计收支：一次性，或按月重复（代扣、固定收入）。"""

    id: str
    date: date  # 第一次（或唯一一次）发生的日子，已经推算到今天之后
    amount: Decimal
    account_id: str  # 空串 = 账户未知：只在日历上展示，不计入任何账户的余额预测
    name: str
    source: str
    direction: Direction
    monthly: bool = False
    # 定时转账提醒：到点只提醒、确认后才转出。它不是预留，也没有扣过款
    remind_only: bool = False
    # 银行的"下次扣款日"已经过了，按周期推算出来的日子（日历上要标注"按月推算"）
    projected: bool = False


@dataclass(frozen=True)
class Held:
    """一笔仍占着可支配的额度：一笔资金预留，或自动存钱计划的一期。

    `since` 是开始占用那天（自动存钱的期次用；预留为 `None` 表示一直都在占用）。
    `until` 是到期释放日：当天释放，之前一直占用可支配。期次因此天然不重复计——
    每期只在自己那一段 `[since, until)` 里占用。
    """

    id: str
    account_id: str
    name: str
    amount: Decimal  # remaining / 该期金额
    until: date | None  # 到期释放日：当天释放，之前一直占用可支配
    since: date | None = None  # 开始占用那天（自动存钱期次用）


@dataclass(frozen=True)
class Snapshot:
    """推算所需的全部数据，由 `budget/snapshot.py` 装配，页面与对话共用。"""

    today: date
    accounts: Mapping[str, Decimal] = field(default_factory=dict)
    # 账户 ID → 页面展示用的名字（脱敏尾号），对话里由网关换成引用
    account_labels: Mapping[str, str] = field(default_factory=dict)
    flows: tuple[Flow, ...] = ()
    holds: tuple[Held, ...] = ()
    # 账户 ID → 无 fund_from 的未终态扣款：已 prepare、等用户在确认框里处理的钱
    pending: Mapping[str, Decimal] = field(default_factory=dict)
    # 代扣协议的读取情况（日历上要告诉用户"只读到几条"）
    mandate_received: int | None = None
    mandate_unusable: int = 0


@dataclass(frozen=True)
class Day:
    """某一天的资金去留。数字全部由确定性代码算出，大模型只引用。"""

    date: date
    outflows: tuple[Flow, ...] = ()
    inflows: tuple[Flow, ...] = ()
    # 扣款 / 入账账户未知的流水：日历列在首个账户下供查看，但不计入该账户的余额预测
    unmapped_outflows: tuple[Flow, ...] = ()
    unmapped_inflows: tuple[Flow, ...] = ()
    active_holds: tuple[Held, ...] = ()
    released_holds: tuple[Held, ...] = ()
    outgoing: Decimal = ZERO  # 当天待付（本账户）
    scheduled_out: Decimal = ZERO  # 含账户未知的支出：只用于当天的"净额"
    income: Decimal = ZERO  # 当天预计入账（本账户）：只有展示口径用它
    released: Decimal = ZERO  # 当天到期释放的预留
    reserved: Decimal = ZERO  # 当天仍占着的**资金预留**（remaining 之和，不含自动存钱）
    # 当天刚开始占用的自动存钱期次（自己的钱挪进信封，不是花掉：不进 net）
    savings: Decimal = ZERO
    # 当天结束时仍在占用的自动存钱合计（含之前各期），与 `reserved` 分开算：
    # 大模型能把"预留"与"自动存钱"说成两件事，数字也得是两个（`docs/自动存钱设计.md` §3.4）
    savings_held: Decimal = ZERO
    pending: Decimal = ZERO  # 未终态扣款占用
    balance: Decimal = ZERO  # 当天日末银行余额（不含预计入账）
    spendable: Decimal = ZERO  # 安全口径：余额 − 预留 − 存钱占用 − 未终态扣款
    spendable_with_income: Decimal = ZERO  # 展示口径：含预计入账，不能当成能花的钱
    net: Decimal = ZERO  # 当天净额：预计入账 + 预留释放 − 预计支出

    @property
    def opening(self) -> Decimal:
        """当天日初银行余额（扣当天支出之前）。"""
        return self.balance + self.outgoing


def occurrences(flow: Flow, start: date, end: date) -> tuple[date, ...]:
    """这笔收支在 `[start, end]` 里的所有发生日；按月重复的逐月展开。

    月末的日子（31 日）按目标月最后一天对齐（`add_months` 的口径），每次都从原始日期推算，
    不会因为 2 月被压成 28 日而永远停在 28 日。
    """
    if end < start:
        return ()
    if not flow.monthly:
        return (flow.date,) if start <= flow.date <= end else ()
    months_back = (start.year - flow.date.year) * 12 + start.month - flow.date.month
    days: list[date] = []
    for n in range(max(months_back - 1, 0), max(months_back - 1, 0) + 20):
        day = add_months(flow.date, n)
        if day > end:
            break
        if day >= start:
            days.append(day)
    return tuple(days)


def project(snapshot: Snapshot, account_id: str, until: date) -> tuple[Day, ...]:
    """逐日推算到 `until`（含当天）。只算这一个账户，不跨账户合并。"""
    if account_id not in snapshot.accounts:
        raise KeyError(account_id)
    start = snapshot.today
    if until < start:
        raise ValueError("目标日期不能早于银行今天")
    if (until - start).days > MAX_HORIZON_DAYS:
        raise ValueError(f"最多推算 {MAX_HORIZON_DAYS} 天")

    pending = snapshot.pending.get(account_id, ZERO)
    holds = tuple(h for h in snapshot.holds if h.account_id == account_id)
    buckets: dict[date, list[Flow]] = {}
    for flow in snapshot.flows:
        # 账户未知的流水也装进来：日历列在首个账户下供查看，但不进余额
        if flow.account_id not in (account_id, ""):
            continue
        for day in occurrences(flow, start, until):
            buckets.setdefault(day, []).append(flow)

    balance = snapshot.accounts[account_id]
    out: list[Day] = []
    for offset in range((until - start).days + 1):
        day = start + timedelta(days=offset)
        flows = buckets.get(day, [])
        mine = [f for f in flows if f.account_id == account_id]
        other = [f for f in flows if f.account_id == ""]
        outflows = tuple(f for f in mine if f.direction == "out")
        inflows = tuple(f for f in mine if f.direction == "in")
        unmapped_outflows = tuple(f for f in other if f.direction == "out")
        unmapped_inflows = tuple(f for f in other if f.direction == "in")
        outgoing = _sum(outflows)
        # 账户未知的支出只进"当天净额"，不进本账户的余额：否则会把别的账户的钱算进来
        scheduled_out = outgoing + _sum(unmapped_outflows)
        income = _sum(inflows)
        active = tuple(
            h
            for h in holds
            if (h.until is None or h.until > day) and (h.since is None or h.since <= day)
        )
        released = tuple(h for h in holds if h.until == day)
        released_amount = _sum_holds(released)
        # 自动存钱（`since` 非空）与资金预留（`since` 为空）分开算：两者都占可支配，
        # 但"预留"和"自己的钱挪进存钱计划"是两件事，回复里的数字必须分得开。
        # 存钱不进 net（不是花掉），只从可支配里扣（已经算在 `active` 里）。
        saving_holds = tuple(h for h in active if h.since is not None)
        savings_held = _sum_holds(saving_holds)
        savings = _sum_holds(tuple(h for h in saving_holds if h.since == day))
        balance -= outgoing
        spendable = balance - _sum_holds(active) - pending
        out.append(
            Day(
                date=day,
                outflows=outflows,
                inflows=inflows,
                unmapped_outflows=unmapped_outflows,
                unmapped_inflows=unmapped_inflows,
                active_holds=active,
                released_holds=released,
                outgoing=outgoing,
                scheduled_out=scheduled_out,
                income=income,
                released=released_amount,
                reserved=_sum_holds(active) - savings_held,
                savings=savings,
                savings_held=savings_held,
                pending=pending,
                balance=balance,
                spendable=spendable,
                spendable_with_income=spendable + income,
                net=released_amount + income - scheduled_out,
            )
        )
    return tuple(out)


@dataclass(frozen=True)
class Goal:
    """ "某个日子想花一笔钱"的判定结果。`verdict` 由代码判定，大模型只负责解释。"""

    account_id: str
    today: date
    target: date
    amount: Decimal | None
    max_affordable: Decimal  # 安全口径下那天最多能拿出多少（负数按 0）
    # ok = 安全口径就够；ok_with_income = 只有预计入账按时到账才够；short = 两个口径都不够
    verdict: Verdict | None  # 没给目标金额时只回答"那天最多能拿出多少"，不判定
    available_on_target: Decimal  # 安全口径：目标日结束时的可支配
    available_on_target_with_income: Decimal  # 累计口径：目标日为止预计入账都到账时的可支配
    shortfall: Decimal
    shortfall_with_income: Decimal
    min_available: Decimal
    min_available_date: date
    min_available_with_income: Decimal
    min_available_with_income_date: date
    needs_income: tuple[Flow, ...]  # 判定依赖的预计入账（未到账）：回复里必须说明靠的是它
    earliest_date: date | None  # 只给了金额时：窗口内最早够用的那天
    horizon_days: int
    days: tuple[Day, ...]


def assess(
    snapshot: Snapshot,
    account_id: str,
    *,
    amount: Decimal | None = None,
    on: date | None = None,
) -> Goal:
    """判定"某个日子能不能拿出这笔钱"；金额与日期至少要给一个。

    只给金额时在 366 天窗口里找**最早**够用的那天（`earliest_date`）；只给日期时只报那天
    最多能拿出多少。两种用法都不猜：缺的那一半由调用方去问用户。
    """
    if amount is None and on is None:
        raise ValueError("需要目标金额或目标日期中的至少一个")
    if amount is not None and amount <= ZERO:
        raise ValueError("目标金额必须大于 0")
    start = snapshot.today
    if on is not None and on < start:
        raise ValueError("目标日期不能早于银行今天")
    if on is not None and (on - start).days > MAX_HORIZON_DAYS:
        raise ValueError(f"最多推算 {MAX_HORIZON_DAYS} 天")

    if on is not None:
        days = project(snapshot, account_id, on)
        earliest: date | None = None
    else:
        days = project(snapshot, account_id, start + timedelta(days=MAX_HORIZON_DAYS))
        if amount is None:  # 参数校验已排除，这里只是给类型收窄
            raise ValueError("需要目标金额")
        earliest = next((d.date for d in days if d.spendable >= amount), None)
        on = earliest or days[-1].date
    target_day = next(day for day in days if day.date >= on)
    window = tuple(day for day in days if day.date <= on)
    # 目标判定的"含预计收入"是**累计**口径：到目标日为止，所有预计入账都按时到账时手上最多有多少。
    # 单个 `Day.spendable_with_income` 只算当天那笔入账（页面展示口径），回答不了"工资在
    # 目标日之前到账"这种问题。
    cumulative = ZERO
    with_income: dict[date, Decimal] = {}
    for day in window:
        cumulative += day.income
        with_income[day.date] = day.spendable + cumulative
    low = min(window, key=lambda day: day.spendable)  # 同值时取最早的那天
    low_income = min(window, key=lambda day: with_income[day.date])
    available = target_day.spendable
    available_income = with_income[target_day.date]

    verdict: Verdict | None
    needs: tuple[Flow, ...]
    shortfall: Decimal
    shortfall_income: Decimal
    if amount is None:
        verdict, shortfall, shortfall_income, needs = None, ZERO, ZERO, ()
    else:
        if available >= amount:
            verdict = "ok"
        elif available_income >= amount:
            verdict = "ok_with_income"
        else:
            verdict = "short"
        shortfall = max(amount - available, ZERO)
        shortfall_income = max(amount - available_income, ZERO)
        # 判定靠的是预计入账时，把依赖的那几笔列出来：回复里必须说明"未到账"
        needs = (
            tuple(f for day in window for f in day.inflows)
            if verdict is not None and verdict != "ok"
            else ()
        )
    return Goal(
        account_id=account_id,
        today=start,
        target=on,
        amount=amount,
        max_affordable=max(available, ZERO),
        verdict=verdict,
        available_on_target=available,
        available_on_target_with_income=available_income,
        shortfall=shortfall,
        shortfall_with_income=shortfall_income,
        min_available=low.spendable,
        min_available_date=low.date,
        min_available_with_income=with_income[low_income.date],
        min_available_with_income_date=low_income.date,
        needs_income=needs,
        earliest_date=earliest,
        horizon_days=(on - start).days,
        days=window,
    )


def _sum(flows: tuple[Flow, ...]) -> Decimal:
    total = ZERO
    for flow in flows:
        total += flow.amount
    return total


def _sum_holds(holds: tuple[Held, ...]) -> Decimal:
    total = ZERO
    for hold in holds:
        total += hold.amount
    return total
