"""事件轮询 + 调度器 + 实时提醒（`docs/Agent详细设计.md` §10、§17.5）。

运行时每次轮询调用一次 `tick()`（默认 5 秒），按用户运行：

- **事件**（`get_events`，游标按用户持久化；首次从最新事件之后开始，不补历史）：
  - `txn_in` → AA 跟踪：对方名称包含参与人称呼、金额等于应收 → 记为已收，汇报进度；
  - `txn_out` → 实时异常提醒（境外、大额、首次商户；夜间只作辅助信号，与 `bill_anomalies` 同一
    口径），附"冻结卡片"的快捷回复；有预留的账户再查一次预留缺口；
  - `deposit` → 定期到期兑付通知；
  - `risk_profile` → 用户在澜台完成风险测评后提醒一次（测评只能由用户本人提交，S8）。
- **调度**（按银行日期）：续费提醒（代扣日前 3 天，附代扣预测）、定时转账 / 普通提醒到点、
  生日联动（生日所在月提醒预留、生日前两天提醒订花订蛋糕并带上预留余额）、预留到期释放通知、
  AA 跟踪到期、自动存钱计划的逐期占用与到期释放（`_savings_due`）、每天一次的预留缺口检查。

自动存钱（`docs/自动存钱设计.md` §8）与定时转账的区别：它动的是 **Aurix 本地账本里的占用**，
不是银行写操作，所以能按用户创建时确认过的日程自动推进；到截止日占用释放，真正把钱转出去
仍要用户点确认框。

**到点只提醒，不办理**（§10.3）：这里只调用只读接口，没有 prepare、没有确认框；用户回应提醒后
走正常的计划流程（校验、分级、确认框）。所有文案是模板，数字来自澜台数据或本地存储里用户确认过的
值；银行数据里的商户名、对方名称先做注入检查与号码打码再放进提醒。同一件事只提醒一次
（`TriggerStore.notify_once`，重启后也不重复）。
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from aurix_agent.analysis.cache import Txn, TxnCache, parse_txn
from aurix_agent.analysis.reports import LOOKBACK_DAYS, anomaly_reasons
from aurix_agent.analysis.subscriptions import (
    is_essential,
    mandate_amount,
    mandate_date,
    mandate_group,
)
from aurix_agent.audit import AuditEvent, AuditLog
from aurix_agent.bank import BankClient, BankError
from aurix_agent.bank.labels import account_kind_name
from aurix_agent.memory import MemoryStore
from aurix_agent.reserve import ReservationLedger
from aurix_agent.reserve.ledger import ReservationStatus
from aurix_agent.reserve.monitor import ShortfallMonitor, mandate_gap
from aurix_agent.savings import InstallmentStatus, SavingsStore
from aurix_agent.savings.model import PlanStatus, SavingsPlan
from aurix_agent.triggers.store import Notice, Schedule, TriggerStore, money, safe_name
from aurix_agent.wealth.facts import risk_level
from aurix_common.clock import Clock

log = logging.getLogger(__name__)

Deliver = Callable[[Notice], None]

RENEWAL_DAYS = 3  # 代扣日前 3 天内提醒
BIRTHDAY_SOON_DAYS = 2  # 生日前两天提醒订花、订蛋糕
BIRTHDAY_EARLY_DAYS = 7  # 生日在月初时，至少提前一周提醒预留
MAX_EVENT_PAGES = 20
CURSOR_KEY = "event_cursor"
DAILY_KEY = "daily_scan"
FREEZE_OPTION = "冻结卡片"
SAVINGS_CATCH_UP = 3  # 离线多日后一次最多补几期（`docs/自动存钱设计.md` §3.3）
SAVINGS_WARN_DAYS = 3  # 到期前 3 天开始看"按现在的进度只攒到多少"（M3 预警）


def _day_word(days: int) -> str:
    return {0: "今天", 1: "明天", 2: "后天"}.get(days, f"{days} 天后")


def _md(d: date) -> str:
    return f"{d.month}月{d.day}日"


def _tail(text: object) -> str | None:
    digits = "".join(c for c in str(text or "") if c.isdigit())
    return digits[-4:] if len(digits) >= 4 else None


def _decimal(value: Any) -> Decimal | None:
    try:
        d = Decimal(str(value))
    except InvalidOperation:
        return None
    return d if d.is_finite() else None


def next_birthday(md: str, today: date) -> date:
    """MM-DD 的下一个生日（今天就是生日时返回今天）；2 月 29 日在平年按 2 月 28 日算。"""
    month, day = int(md[:2]), int(md[3:])

    def on(year: int) -> date:
        try:
            return date(year, month, day)
        except ValueError:
            return date(year, month, 28)

    this = on(today.year)
    return this if this >= today else on(today.year + 1)


class TriggerEngine:
    def __init__(
        self,
        user_id: str,
        *,
        bank: BankClient,
        clock: Clock,
        memory: MemoryStore,
        triggers: TriggerStore,
        ledger: ReservationLedger,
        audit: AuditLog,
        deliver: Deliver | None = None,
        clock_sync: Callable[[], Awaitable[Any]] | None = None,
        savings: SavingsStore | None = None,
    ) -> None:
        self.user_id = user_id
        self.bank = bank
        self.clock = clock
        self.memory = memory
        self.triggers = triggers
        self.ledger = ledger
        self.audit = audit
        self.deliver = deliver
        self.savings = savings
        self.monitor = ShortfallMonitor(ledger, triggers, user_id, savings)
        self._clock_sync = clock_sync
        self._accounts: dict[str, dict[str, Any]] = {}
        self._payees: dict[str, dict[str, Any]] | None = None

    # ======================================================================
    # 入口
    # ======================================================================

    async def ensure_clock(self) -> None:
        if self._clock_sync is not None:
            await self._clock_sync()

    async def tick(self) -> list[Notice]:
        """跑一轮：事件 → 调度。返回本轮新发出的主动消息。银行出错只记日志，下一轮再试。"""
        out: list[Notice] = []
        try:
            await self.ensure_clock()
        except BankError as e:
            log.warning("银行时钟同步失败：%s", e.code)
        self._payees = None
        try:
            await self._events(out)
            await self._scheduled(out)
        except BankError as e:
            log.warning("提醒引擎查询银行失败：%s", e.code)
        return out

    def _emit(self, out: list[Notice], notice: Notice) -> None:
        if not self.triggers.notify_once(self.user_id, notice):
            return
        self.audit.append(
            AuditEvent.NOTICE, {"kind": notice.kind, "key": notice.key, "text": notice.text}
        )
        out.append(notice)
        if self.deliver is not None:
            self.deliver(notice)

    # ======================================================================
    # 事件
    # ======================================================================

    async def _events(self, out: list[Notice]) -> None:
        raw = self.triggers.get_state(self.user_id, CURSOR_KEY)
        if raw is None:
            # 首次接入：从最新事件之后开始，只关心之后发生的事（接口文档 §6）
            self.triggers.set_state(self.user_id, CURSOR_KEY, str(await self._latest_event_id()))
            return
        after = int(raw)
        debits: dict[str, list[Mapping[str, Any]]] = {}
        for _ in range(MAX_EVENT_PAGES):
            data = await self.read_bank("get_events", {"after_id": after, "limit": 200})
            for ev in data.get("items") or []:
                if not isinstance(ev, Mapping) or not isinstance(ev.get("data"), Mapping):
                    continue
                kind, d = ev.get("type"), ev["data"]
                if kind == "txn_in":
                    self._aa_incoming(out, ev, d)
                elif kind == "txn_out" and isinstance(d.get("account_id"), str):
                    debits.setdefault(d["account_id"], []).append(ev)
                elif kind == "deposit" and d.get("status") == "matured":
                    self._deposit(out, ev, d)
                elif kind == "risk_profile":
                    self._risk_profile(out, ev, d)
            nxt = data.get("next_after_id")
            if isinstance(nxt, int) and not isinstance(nxt, bool) and nxt > after:
                after = nxt
                self.triggers.set_state(self.user_id, CURSOR_KEY, str(after))
            if not data.get("has_more"):
                break
        for account, evs in debits.items():
            await self._anomalies(out, account, evs)
            if account in self.monitor.accounts():
                last = evs[-1]["data"]
                cause = f"{safe_name(last.get('counterparty'))} {money(last.get('amount') or 0)} 元"
                await self._shortfall(out, account, cause)

    async def _latest_event_id(self) -> int:
        latest = 0
        for _ in range(MAX_EVENT_PAGES * 5):
            data = await self.read_bank("get_events", {"after_id": latest, "limit": 200})
            if isinstance(data.get("latest_id"), int):
                return int(data["latest_id"])
            nxt = data.get("next_after_id")
            if isinstance(nxt, int) and not isinstance(nxt, bool) and nxt > latest:
                latest = nxt
            if not data.get("has_more"):
                break
        return latest

    def _aa_incoming(self, out: list[Notice], ev: Mapping[str, Any], d: Mapping[str, Any]) -> None:
        amount = _decimal(d.get("amount"))
        who = str(d.get("counterparty") or "")
        if amount is None or not who:
            return
        for tracker, person in self.triggers.mark_paid(self.user_id, who, amount, event_time(ev)):
            view = tracker.view()
            self.audit.append(
                AuditEvent.TRIGGER,
                {"aa": tracker.id, "paid": person["name"], "event": ev.get("id")},
            )
            done = "全部收齐了！" if tracker.status == "completed" else ""
            progress = (
                f"已收 {view['paid_count']}/{view['count']} 人，共 {view['received_total']} 元"
            )
            text = (
                f"💰 AA「{tracker.title}」：{person['name']} 已转来 {person['amount']} 元"
                f"（{progress}）。{done}"
            )
            self._emit(out, Notice(f"aa:{tracker.id}:{person['name']}", "aa_progress", text))

    def _deposit(self, out: list[Notice], ev: Mapping[str, Any], d: Mapping[str, Any]) -> None:
        holding = str(d.get("holding_id") or "")
        parts = [
            f"{label} {money(d[key])} 元"
            for key, label in (("principal", "本金"), ("interest", "利息"))
            if _decimal(d.get(key)) is not None
        ]
        detail = f"：{'，'.join(parts)}" if parts else ""
        text = f"🏦 定期存款 {holding} 已到期自动兑付{detail}。"
        self._emit(out, Notice(f"deposit:{holding}:{ev.get('id')}", "deposit_matured", text))

    def _risk_profile(self, out: list[Notice], ev: Mapping[str, Any], d: Mapping[str, Any]) -> None:
        level = risk_level(d.get("level"))
        label = safe_name(d.get("label")) if d.get("label") else ""
        tag = f"R{level}" if level else ""
        what = f"「{label}」（{tag}）" if label and tag else (f"「{label}」" if label else tag)
        result = f"已更新为{what}" if what else "已完成"
        text = (
            f"📝 你的风险测评{result}。之后买理财会按新的测评结果判断适合度，"
            "需要的话我可以帮你看看适合的产品。"
        )
        self._emit(out, Notice(f"risk_profile:{ev.get('id')}", "risk_profile", text))

    async def _anomalies(
        self, out: list[Notice], account: str, evs: list[Mapping[str, Any]]
    ) -> None:
        """一批扣款里命中异常规则的，逐笔提醒并附"冻结卡片"的快捷回复。"""
        pairs = [(ev, t) for ev in evs if (t := _event_txn(ev, account)) is not None]
        if not pairs:
            return
        last = max(t.day for _, t in pairs)
        cache = TxnCache()

        async def fetch(args: dict[str, Any]) -> Any:
            return await self.read_bank("list_transactions", args)

        window = await cache.window(account, last - timedelta(days=LOOKBACK_DAYS), last, fetch)
        for ev, t in pairs:
            reasons = anomaly_reasons(t, window.rows)
            if not reasons:
                continue
            label = await self._account_label(account)
            when = f"{t.occurred_at[5:10]} {t.occurred_at[11:16]}"
            text = (
                f"⚠️ 异常交易提醒：{label}{when} 在「{safe_name(t.counterparty)}」"
                f"消费 {money(t.amount)} 元（{'；'.join(reasons)}）。"
                f"如果不是你本人操作，请立即冻结卡片：回复「{FREEZE_OPTION}」，我会马上发起冻结，"
                "需要你在确认框里确认。"
            )
            self._emit(
                out, Notice(f"anomaly:{ev.get('id')}", "txn_anomaly", text, (FREEZE_OPTION,))
            )

    async def _shortfall(self, out: list[Notice], account: str, cause: str | None) -> None:
        bal = await self.read_bank("get_balance", {"account_id": account})
        available = _decimal(bal.get("available"))
        if available is None:
            return
        label = await self._account_label(account)
        notice = self.monitor.evaluate(account, available, label=label, cause=cause)
        if notice is not None:
            self._emit(out, notice)

    # ======================================================================
    # 调度（按银行日期）
    # ======================================================================

    async def _scheduled(self, out: list[Notice]) -> None:
        today = self.clock.now().date()
        self._expired_reservations(out)
        self._expired_aa(out, today)
        await self._savings_due(out, today)
        for s in self.triggers.due_schedules(self.user_id, today):
            await self._schedule_due(out, s, today)
        self._birthdays(out, today)
        if self.triggers.get_state(self.user_id, DAILY_KEY) != today.isoformat():
            await self._renewals(out, today)
            for account in self.monitor.accounts():
                await self._shortfall(out, account, None)
            self.triggers.set_state(self.user_id, DAILY_KEY, today.isoformat())

    def _expired_reservations(self, out: list[Notice]) -> None:
        """到期的预留由账本关闭（创建时用户已同意到期日），这里通知用户剩余已释放。"""
        self.ledger.expire_due()
        for r in self.ledger.find(user_id=self.user_id, active_only=False):
            if r.status is not ReservationStatus.EXPIRED:
                continue
            text = (
                f"⌛ 你在 Aurix 为「{r.purpose}」的预留已于 {r.until} 到期，"
                f"剩余 {money(r.remaining)} 元已释放，回到可用余额。"
            )
            self._emit(out, Notice(f"reserve_expired:{r.id}", "reserve_expired", text))

    def _expired_aa(self, out: list[Notice], today: date) -> None:
        for a in self.triggers.expire_aa(self.user_id, today):
            unpaid = "、".join(p["name"] for p in a.participants if not p.get("paid"))
            view = a.view()
            text = (
                f"⌛ AA「{a.title}」的收款跟踪已到期：已收 {view['paid_count']}/{view['count']} 人"
                + (f"，{unpaid} 还没有转来。" if unpaid else "。")
            )
            self._emit(out, Notice(f"aa_expired:{a.id}", "aa_expired", text))

    # ---- 自动存钱（`docs/自动存钱设计.md` §8）----

    async def _savings_due(self, out: list[Notice], today: date) -> None:
        """逐期占用 / 顺延 / 攒满 / 到期释放：只动本地账本，不调任何银行写接口。

        每期占用是用户创建计划时确认过的日程（确认框里写着每期金额与期数），与预留"创建时同意
        到期日、到点自动释放"同一性质；`at_risk` 的计划不再自动推进，等用户决定。
        """
        store = self.savings
        if store is None:
            return
        for plan in store.release_due(today):
            self._emit(out, self._savings_release(plan))
        for plan in store.find(user_id=self.user_id):
            if not store.verify(plan):
                store.mark_at_risk(plan.id)
                self.audit.append(
                    AuditEvent.SAVINGS, {"plan": plan.id, "paused": "approved_hash_mismatch"}
                )
                self._emit(
                    out,
                    Notice(
                        f"savings_paused:{plan.id}",
                        "savings_paused",
                        f"⚠️ 存钱计划「{plan.purpose}」的设置与你在确认框里同意的不一致，"
                        "我已暂停自动存钱。要恢复请重新设置一个计划。",
                    ),
                )
                continue
            await self._savings_progress(out, plan, today)
        # 已暂停（at_risk）的计划不再自动推进，但到期前要提醒一次"到那天只能攒到多少"
        for paused in store.find(user_id=self.user_id, states=(PlanStatus.AT_RISK,)):
            self._savings_warning(out, paused, today)

    async def _savings_progress(self, out: list[Notice], plan: SavingsPlan, today: date) -> None:
        store = self.savings
        if store is None:  # 调用方已检查，这里只是给类型收窄
            return
        if store.due_installments(plan.id, today):
            bal = await self.read_bank("get_balance", {"account_id": plan.account_id})
            available = _decimal(bal.get("available"))
            if available is not None:
                occupied = store.occupied_total(plan.account_id, today)
                capacity = self.ledger.aurix_available(plan.account_id, available, occupied)
                held, left = store.hold(plan.id, today, capacity, limit=SAVINGS_CATCH_UP)
                if held:
                    self.audit.append(
                        AuditEvent.SAVINGS,
                        {
                            "plan": plan.id,
                            "held": [i.seq for i in held],
                            "amount": money(sum((i.amount for i in held), Decimal("0.00"))),
                        },
                    )
                deferred, missed = store.defer_unaffordable(plan.id, today, affordable=left)
                if deferred:
                    self.audit.append(
                        AuditEvent.SAVINGS,
                        {
                            "plan": plan.id,
                            "deferred": {str(i.seq): i.due_date.isoformat() for i in deferred},
                        },
                    )
                if missed:
                    store.mark_at_risk(plan.id)
                    short = sum((i.amount for i in missed), Decimal("0.00"))
                    self.audit.append(
                        AuditEvent.SAVINGS,
                        {"plan": plan.id, "missed": [i.seq for i in missed]},
                    )
                    self._emit(
                        out,
                        Notice(
                            f"savings_at_risk:{plan.id}:{missed[-1].seq}",
                            "savings_at_risk",
                            f"⚠️ 存钱计划「{plan.purpose}」有 {len(missed)} 期没存上"
                            f"（要 {money(short)} 元，可用余额不够，后面的日子也排不下）。"
                            "你可以：1) 等余额恢复后我接着补 2) 把目标或期限调整一下"
                            " 3) 停用这个计划。停用后剩下的额度会回到可用余额。",
                        ),
                    )
                    return
        done = store.complete_if_done(plan.id)
        if done is not None:
            self.audit.append(
                AuditEvent.SAVINGS, {"plan": done.id, "status": PlanStatus.COMPLETED.value}
            )
            self._emit(
                out,
                Notice(
                    f"savings_done:{done.id}",
                    "savings_done",
                    f"🎉 存钱计划「{done.purpose}」已攒满 {money(done.target)} 元，"
                    f"{done.deadline} 当天会释放回可用余额。",
                ),
            )
            return
        self._savings_warning(out, plan, today)

    def _savings_warning(self, out: list[Notice], plan: SavingsPlan, today: date) -> None:
        """到期前预警：按现在的进度（已占用 + 还排得上的期次）到截止日只能攒到多少。

        正常推进时排着的期次加起来正好等于目标，不会触发；触发的是"有期次被跳过后仍未转 at_risk"
        或"目标被调大但期次没排满"这类情况——提前几天说，比到点才说"没攒满"有用。
        """
        days_left = (plan.deadline - today).days
        if not 0 <= days_left <= SAVINGS_WARN_DAYS:
            return
        current = self.savings.get(plan.id) if self.savings is not None else None
        if current is None or current.status in (PlanStatus.CANCELLED, PlanStatus.EXPIRED):
            return
        planned = current.saved + sum(
            (i.amount for i in current.installments if i.status is InstallmentStatus.PENDING),
            Decimal("0.00"),
        )
        if planned >= current.target:
            return
        short = current.target - planned
        self._emit(
            out,
            Notice(
                f"savings_short:{current.id}:{current.deadline.isoformat()}",
                "savings_short",
                f"⚠️ 存钱计划「{current.purpose}」还有 {max(1, days_left)} 天到截止日。"
                f"按现在的进度，到 {current.deadline} 只能攒到 {money(planned)} 元"
                f"（目标 {money(current.target)}，差 {money(short)}）。"
                "要调整目标或期限吗？也可以停用，剩下的额度会回到可用余额。",
            ),
        )

    @staticmethod
    def _savings_release(plan: SavingsPlan) -> Notice:
        if plan.status is PlanStatus.COMPLETED:
            text = (
                f"⌛ 存钱计划「{plan.purpose}」已到 {plan.deadline}，攒满的 {money(plan.saved)} 元"
                "占用已释放，回到可用余额。要转到你的储蓄账户吗？转账需要你在确认框里确认。"
            )
        else:
            text = (
                f"⌛ 存钱计划「{plan.purpose}」到 {plan.deadline} 只攒到 {money(plan.saved)} 元"
                f"（目标 {money(plan.target)}），没有攒满，占用已释放。"
            )
        return Notice(f"savings_released:{plan.id}", "savings_released", text)

    async def _schedule_due(self, out: list[Notice], s: Schedule, today: date) -> None:
        if s.kind == "income":
            # 每月固定收入只进预算日历：到点不推消息、不办理任何操作，只把下次入账日推进。
            # 也不因为"日期到了"就说钱到账了——是否到账只能看流水（§4.6）。
            self.triggers.advance(s, today)
            self.audit.append(
                AuditEvent.TRIGGER,
                {"schedule": s.id, "kind": "income", "fired": s.next_date.isoformat()},
            )
            return
        key = f"schedule:{s.id}:{s.next_date.isoformat()}"
        if s.kind == "transfer":
            payee = (await self._payee_map()).get(str(s.payee_id))
            if payee is None:
                who = "收款人（已不在收款人列表中，需要重新确认）"
            else:
                tail = _tail(payee.get("account_no_masked"))
                who = f"{safe_name(payee.get('name'))}" + (f"（尾号{tail}）" if tail else "")
            text = (
                f"⏰ 定时提醒：该给{who}转「{s.note}」{s.amount} 元了。现在办理吗？"
                "回复「现在转账」我就发起转账，需要你在确认框里确认；到点我只提醒，不会自动转账。"
            )
            notice = Notice(key, "schedule_transfer", text, ("现在转账",))
        else:
            notice = Notice(key, "schedule_reminder", f"⏰ 提醒：{s.note}。")
        self._emit(out, notice)
        self.triggers.advance(s, today)
        self.audit.append(AuditEvent.TRIGGER, {"schedule": s.id, "fired": s.next_date.isoformat()})

    def _birthdays(self, out: list[Notice], today: date) -> None:
        """生日联动（场景 6）：生日所在月提醒预留；生日前两天提醒订花订蛋糕，带上预留余额。"""
        for r in self.memory.relations(self.user_id):
            if not r.birthday:
                continue
            b = next_birthday(r.birthday, today)
            days = (b - today).days
            who = f"{r.label}（{r.name}）" if r.name else r.label
            funds = self._birthday_funds(r.label)
            if days <= BIRTHDAY_SOON_DAYS:
                text = f"🎂 {_day_word(days)}（{_md(b)}）是{who}的生日。要订花或蛋糕吗？"
                if funds:
                    text += f"你在 Aurix {funds}，可以从这笔预留里支出。"
                key = f"birthday:{r.label}:{b.isoformat()}:soon"
                self._emit(out, Notice(key, "birthday_soon", text))
            elif today >= b.replace(day=1) or days <= BIRTHDAY_EARLY_DAYS:
                text = f"📅 {who}的生日在 {_md(b)}（还有 {days} 天）。"
                text += (
                    f"你在 Aurix {funds}。"
                    if funds
                    else "要不要先在 Aurix 里为礼物预留一笔钱？告诉我金额就行，"
                    "预留的钱我发起的其它扣款不会动用。"
                )
                key = f"birthday:{r.label}:{b.isoformat()}:month"
                self._emit(out, Notice(key, "birthday_month", text))

    def _birthday_funds(self, label: str) -> str:
        """与这个生日有关的有效预留（用途里提到关系或"生日"）。"""
        found = [
            r
            for r in self.ledger.find(user_id=self.user_id)
            if label in r.purpose or "生日" in r.purpose
        ]
        return "；".join(
            f"为「{r.purpose}」预留的钱还剩 {money(r.remaining)} 元" for r in found[:2]
        )

    async def _renewals(self, out: list[Notice], today: date) -> None:
        """续费提醒：代扣日前 3 天内；有预留的账户附代扣预测（这笔会不会挤占预留）。"""
        data = await self.read_bank("list_mandates", {"status": "active"})
        items = data.get("items")
        for m in items if isinstance(items, list) else []:
            if not isinstance(m, Mapping) or m.get("status", "active") != "active":
                continue
            d, amount = mandate_date(m), mandate_amount(m)
            if d is None or amount is None or not 0 <= (d - today).days <= RENEWAL_DAYS:
                continue
            name = safe_name(m.get("merchant"))
            text = (
                f"🔔 续费提醒：{name}的代扣 {money(amount)} 元将于 {_md(d)}"
                f"（{_day_word((d - today).days)}）扣款。"
            )
            if is_essential(name, mandate_group(m)):
                text += "这是房租、还款这类必要扣款，请确保账户余额充足。"
            else:
                text += f"如果不想续费，可以对我说「取消{name}的代扣」。"
            account = m.get("account_id")
            if isinstance(account, str) and account in self.monitor.accounts():
                bal = await self.read_bank("get_balance", {"account_id": account})
                available = _decimal(bal.get("available"))
                gap = (
                    mandate_gap(
                        self.ledger,
                        account,
                        available,
                        amount,
                        savings=self.savings,
                        today=today,
                    )
                    if available is not None
                    else Decimal("0")
                )
                if gap > 0:
                    text += (
                        f"扣款后可用余额会低于你在 Aurix 的预留与自动存钱合计，这笔代扣可能会用到"
                        f"预留的钱（约 {money(gap)} 元）。"
                    )
            key = f"renewal:{m.get('id')}:{d.isoformat()}"
            self._emit(out, Notice(key, "renewal", text))

    # ======================================================================
    # 只读查询
    # ======================================================================

    async def read_bank(self, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        """只读调用。列表型返回包成 `{"items": [...]}`，调用方统一按字典处理。"""
        data = (await self.bank.call(tool, args)).data
        if isinstance(data, list):
            return {"items": data}
        return dict(data) if isinstance(data, Mapping) else {}

    async def _payee_map(self) -> dict[str, dict[str, Any]]:
        if self._payees is None:
            data = await self.read_bank("list_payees", {})
            items = data.get("items") or []
            self._payees = {
                str(p["id"]): dict(p) for p in items if isinstance(p, Mapping) and p.get("id")
            }
        return self._payees

    async def _account_label(self, account: str) -> str:
        if not self._accounts:
            data = await self.read_bank("list_accounts", {})
            for a in data.get("items") or []:
                if isinstance(a, Mapping) and isinstance(a.get("id"), str):
                    self._accounts[a["id"]] = {
                        "type": a.get("type"),
                        "tail": _tail(a.get("account_no_masked")),
                    }
        a = self._accounts.get(account, {})
        kind = account_kind_name(a.get("type")) or "账户"
        return f"{kind}（尾号{a['tail']}）" if a.get("tail") else kind


def event_time(ev: Mapping[str, Any]) -> str:
    """事件发生时间。真实澜台的事件用 `ts`（联调核实），流水编号在顶层 `ref_id`。"""
    return str(ev.get("ts") or ev.get("occurred_at") or "")


def _event_txn(ev: Mapping[str, Any], account: str) -> Txn | None:
    """把 `txn_out` 事件规整成一笔流水（事件不带流水编号时用事件编号）。"""
    d = ev.get("data")
    if not isinstance(d, Mapping):
        return None
    raw = {
        "id": d.get("transaction_id") or ev.get("ref_id") or f"evt_{ev.get('id')}",
        "account_id": account,
        "occurred_at": event_time(ev),
        "direction": "out",
        "category": d.get("category") or "other",
        "merchant_category": d.get("merchant_category"),
        "counterparty": d.get("counterparty"),
        "memo": d.get("memo"),
        "amount": d.get("amount"),
    }
    return parse_txn(raw)
