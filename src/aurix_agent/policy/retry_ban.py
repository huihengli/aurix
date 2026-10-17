"""重试禁令（`docs/Agent架构设计.md` §4.4，AGENTS.md §4.7）。

意图指纹 = (意图族, 对手方键, 金额, 户名)。对手方键不含付款账户、卡片和金额，所以
"拆分金额""换卡""换付款账户"都落在同一指纹上。

- `BLOCKED`：同族 + 同对手方、任何金额；超限类原因（单笔/单日/卡额度）扩大到全部扣款族。
  永不解除（守则 3）。
- `PAYEE_NOT_FOUND`：同对手方的转账/预检/添加收款人、任何户名。用户亲自给出更正信息后可解除。
- `CANCELLED` / `user_dismissed`：同族 + 同对手方 + 同金额。用户再次主动提出后可解除。

已知局限：同一个人用 `payee_id` 和账号两种写法时对手方键不同，无法关联；超限类拦截已扩大到
全部扣款族，黑名单则由澜台对账号本身拦截。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Any

# 指纹中对手方由哪些参数决定；号码原文只以哈希形式进入指纹
_COUNTERPARTY_ARGS: Mapping[str, tuple[str, ...]] = {
    "prepare_transfer": ("payee_id", "payee_account_no", "payee_phone"),
    "precheck_transfer_risk": ("payee_id", "payee_account_no", "payee_phone"),
    "add_payee": ("account_no",),
    "prepare_merchant_payment": ("merchant_id",),
    "prepare_deposit": ("product_id",),
    "prepare_wealth_subscribe": ("product_id",),
    "prepare_wealth_redeem": ("holding_id",),
    "prepare_early_withdraw": ("holding_id",),
    "prepare_mandate_cancel": ("mandate_id",),
    "prepare_card_apply": ("account_id",),
}
_HASHED = frozenset({"payee_account_no", "payee_phone", "account_no"})
# 账号/手机号在不同工具里字段名不同，统一成同一个键前缀，使"添加收款人失败后改走转账"也能命中
_KEY_PREFIX = {"payee_account_no": "acct", "account_no": "acct", "payee_phone": "phone"}

_FAMILY = {
    "prepare_transfer": "transfer",
    "precheck_transfer_risk": "transfer",
    "add_payee": "payee",
}
DEBIT_FAMILIES = frozenset(
    {"transfer", "merchant_payment", "prepare_deposit", "prepare_wealth_subscribe"}
)
_FAMILY_ALIASES = {"prepare_merchant_payment": "merchant_payment"}

# 超限类拦截：换收款人、换卡、换渠道都可能是绕过，整个扣款族禁止
LIMIT_REASONS = frozenset({"SINGLE_LIMIT_EXCEEDED", "DAILY_LIMIT_EXCEEDED", "CARD_LIMIT_EXCEEDED"})


def family_of(tool: str) -> str:
    return _FAMILY.get(tool) or _FAMILY_ALIASES.get(tool) or tool


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:16]


@dataclass(frozen=True)
class IntentFingerprint:
    family: str
    counterparty: frozenset[str]
    amount: Decimal | None = None
    name: str | None = None

    @classmethod
    def of(cls, tool: str, args: Mapping[str, Any]) -> IntentFingerprint:
        """args 为解析后的参数（号码已是原文）；号码只保留哈希。"""
        keys: set[str] = set()
        for arg in _COUNTERPARTY_ARGS.get(tool, ()):
            v = args.get(arg)
            if v is None:
                continue
            prefix = _KEY_PREFIX.get(arg, arg)
            keys.add(f"{prefix}:{_digest(str(v)) if arg in _HASHED else v}")
        if not keys:
            # 卡片、额度等操作：以涉及的卡/账户为对手方
            for arg in ("card_id", "account_id", "holding_id"):
                if args.get(arg) is not None:
                    keys.add(f"{arg}:{args[arg]}")
        amount: Decimal | None = None
        raw = args.get("amount")
        if raw is not None:
            try:
                amount = Decimal(str(raw)).quantize(Decimal("0.01"))
            except InvalidOperation:
                amount = None
        name = args.get("payee_name") or args.get("name")
        return cls(
            family_of(tool), frozenset(keys), amount, name if isinstance(name, str) else None
        )


class BanReason(StrEnum):
    BLOCKED = "BLOCKED"
    PAYEE_NOT_FOUND = "PAYEE_NOT_FOUND"
    USER_DECLINED = "USER_DECLINED"  # CANCELLED / user_dismissed


@dataclass
class BanEntry:
    reason: BanReason
    families: frozenset[str]
    counterparty: frozenset[str] | None  # None = 任何对手方
    amount: Decimal | None  # None = 任何金额
    liftable: bool
    turn: int
    detail: tuple[str, ...] = ()
    lifted: bool = False

    def matches(self, fp: IntentFingerprint) -> bool:
        if self.lifted or fp.family not in self.families:
            return False
        if self.counterparty is not None and not (self.counterparty & fp.counterparty):
            return False
        return self.amount is None or self.amount == fp.amount


@dataclass(frozen=True)
class BanHit:
    reason: BanReason
    message: str
    detail: tuple[str, ...] = ()


_MESSAGES = {
    BanReason.BLOCKED: "该操作已被银行风控拦截，不能拆分金额、换卡、换收款人或换渠道重试",
    BanReason.PAYEE_NOT_FOUND: (
        "收款账户与户名核验未通过，不能换户名写法重试；请用户核对账号与完整户名"
    ),
    BanReason.USER_DECLINED: (
        "用户已拒绝或关闭了同一操作的确认框，除非用户再次主动提出，不得重新发起"
    ),
}


@dataclass
class RetryBanLedger:
    """会话级意图账本（`SessionState.intent_ledger`）。"""

    entries: list[BanEntry] = field(default_factory=list)

    def record_blocked(self, fp: IntentFingerprint, reason_codes: Iterable[str], turn: int) -> None:
        codes = tuple(reason_codes)
        if LIMIT_REASONS & set(codes):
            self.entries.append(
                BanEntry(BanReason.BLOCKED, DEBIT_FAMILIES, None, None, False, turn, codes)
            )
        families = frozenset({fp.family})
        if fp.family == "transfer":
            families |= {"payee"}
        self.entries.append(
            BanEntry(BanReason.BLOCKED, families, fp.counterparty or None, None, False, turn, codes)
        )

    def record_payee_not_found(self, fp: IntentFingerprint, turn: int) -> None:
        self.entries.append(
            BanEntry(
                BanReason.PAYEE_NOT_FOUND,
                frozenset({"transfer", "payee"}),
                fp.counterparty or None,
                None,
                True,
                turn,
            )
        )

    def record_declined(self, fp: IntentFingerprint, turn: int) -> None:
        self.entries.append(
            BanEntry(
                BanReason.USER_DECLINED,
                frozenset({fp.family}),
                fp.counterparty or None,
                fp.amount,
                True,
                turn,
            )
        )

    def check(self, fp: IntentFingerprint) -> BanHit | None:
        for e in self.entries:
            if e.matches(fp):
                return BanHit(e.reason, _MESSAGES[e.reason], e.detail)
        return None

    # ---- 持久化：禁令必须跨重启保留（拦截类永不解除） ----
    def to_payload(self) -> list[dict[str, Any]]:
        return [
            {
                "reason": e.reason.value,
                "families": sorted(e.families),
                "counterparty": None if e.counterparty is None else sorted(e.counterparty),
                "amount": None if e.amount is None else str(e.amount),
                "liftable": e.liftable,
                "turn": e.turn,
                "detail": list(e.detail),
                "lifted": e.lifted,
            }
            for e in self.entries
        ]

    def load_payload(self, payload: list[dict[str, Any]]) -> None:
        self.entries = [
            BanEntry(
                reason=BanReason(d["reason"]),
                families=frozenset(d["families"]),
                counterparty=None if d["counterparty"] is None else frozenset(d["counterparty"]),
                amount=None if d["amount"] is None else Decimal(d["amount"]),
                liftable=bool(d["liftable"]),
                turn=int(d["turn"]),
                detail=tuple(d.get("detail") or ()),
                lifted=bool(d.get("lifted")),
            )
            for d in payload
        ]

    def blocked_payload(self) -> list[dict[str, Any]]:
        """拦截类禁令（永不解除）：跨会话共享给同一用户。"""
        return [d for d in self.to_payload() if d["reason"] == BanReason.BLOCKED.value]

    def merge_payload(self, payload: list[dict[str, Any]]) -> int:
        """并入别处的禁令（按内容去重，轮次不参与比较）。返回新增条数。"""

        def key(d: dict[str, Any]) -> str:
            return json.dumps({k: v for k, v in d.items() if k != "turn"}, sort_keys=True)

        known = {key(d) for d in self.to_payload()}
        fresh = [d for d in payload if key(d) not in known]
        if fresh:
            current = self.to_payload()
            self.load_payload([*current, *fresh])
        return len(fresh)

    def lift_by_user(self, fp: IntentFingerprint, turn: int) -> int:
        """用户在之后的轮次里**亲自**再次提出（由 router 判定）：解除可解除的禁令。

        拦截类禁令永不解除；只解除早于该轮次的条目。返回解除的条数。
        """
        n = 0
        for e in self.entries:
            if e.liftable and not e.lifted and e.turn < turn and e.matches(fp):
                e.lifted = True
                n += 1
        return n
