"""对本地澜台逐个跑通 Aurix 封装的 42 个 /api/v1 接口，并复现种子数据的关键行为（S1 验收）。

前提：用户签发了 Agent 令牌并填入 .env 的 LANTAI_AGENT_TOKEN（见 conftest）。**不要求先重置数据**：
- 种子数据里不会被收紧操作改变的事实（ID、产品、黑名单、户名、风险等级）照常严格断言；
- 余额、额度、卡片状态、持仓、代扣协议状态等会变化的数据，只断言结构，或断言操作前后的差值；
- 尽量不改变数据：关开关只关本来就关着的境外开关，调低额度只调到不高于当前值。
- 澜台自己的硬规则会随**银行时钟**变化：夜间（0~6 点，`NIGHT_TRANSACTION`）或短时间内多笔转出
  （`RAPID_REPEAT`）时，连"已转过收款人的小额转账"也会被要求验证码。测试不能拨钟（那要走管理接口），
  所以"澜台自身只要求确认"这类断言只在环境满足时严格断言；命中这两条规则时按环境不满足处理
  （明确跳过并提示拨钟，或改断结构）。
仍会留下的改动：crd_002 被冻结。资金预留由 Aurix 本地实现，不调用澜台的预留接口。
运行：LANTAI_IT=1 pytest tests/integration
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest

from aurix_agent.bank import (
    BANK_TOOLS,
    BankClient,
    BankError,
    CallContext,
    IdKind,
    OperationStatus,
    OperationView,
    RequiredAction,
)
from aurix_common.clock import BackendSyncedClock

COVERED: set[str] = set()


async def call(bank: BankClient, tool: str, args: dict[str, Any] | None = None, **kw: Any) -> Any:
    COVERED.add(tool)
    return (await bank.call(tool, args, **kw)).data


async def prepare(
    bank: BankClient, tool: str, args: dict[str, Any] | None = None, **kw: Any
) -> OperationView:
    COVERED.add(tool)
    op = (await bank.call(tool, args, **kw)).operation
    assert op is not None
    assert op.operation_id in bank.pending
    return op


async def expect_error(bank: BankClient, tool: str, args: dict[str, Any], code: str) -> BankError:
    COVERED.add(tool)
    with pytest.raises(BankError) as e:
        await bank.call(tool, args)
    assert e.value.code == code, e.value
    return e.value


def codes(op: OperationView) -> set[str]:
    return {r.code for r in op.risk.reasons}


# 银行时钟与近期转出次数导致的加严：这两条是澜台自己的硬规则，不是 Aurix 判的
BANK_SIDE_ESCALATIONS = frozenset({"NIGHT_TRANSACTION", "RAPID_REPEAT"})


def fresh_ctx(node_id: str = "n1") -> CallContext:
    """每次运行用新的计划编号：固定编号会让幂等键跨运行重复，撞上上一轮留在澜台的记录。"""
    return CallContext(plan_id=f"it-{uuid4().hex}", node_id=node_id)


def money(value: Any) -> Decimal:
    assert isinstance(value, str) and len(value.rsplit(".", 1)[-1]) == 2, value
    return Decimal(value)


# ---------------- 7.1 账户与流水 ----------------


async def test_get_me(bank: BankClient) -> None:
    me = await call(bank, "get_me")
    assert me["user_id"] == "usr_001"
    assert me["token_kind"] == "agent_token"
    assert set(me["scopes"]) == {"read", "prepare", "protect"}
    # 授权编号与签发时间（Aurix 核对授权编号、判断"锁定之后签发"用）
    assert str(me["grant_id"]).startswith("grt_")
    issued = datetime.fromisoformat(me["token_issued_at"])
    expires = datetime.fromisoformat(me["token_expires_at"])
    assert issued.utcoffset() is not None and issued < expires


async def test_get_bank_time_and_clock_sync(bank: BankClient) -> None:
    now = datetime.fromisoformat((await call(bank, "get_bank_time"))["now"])
    assert now.utcoffset() is not None
    clock = BackendSyncedClock(fallback_tz=UTC)
    synced = await bank.clock_sync(clock).ensure_fresh()
    assert synced.utcoffset() == now.utcoffset()
    assert abs(synced - now) < timedelta(minutes=1)


async def test_list_accounts(bank: BankClient) -> None:
    accounts = await call(bank, "list_accounts")
    assert {a["id"] for a in accounts} == {"acc_001", "acc_002"}
    assert all(a["account_no_masked"].startswith("****") for a in accounts)
    assert bank.ids.seen("acc_001", IdKind.ACCOUNT)


async def test_get_balance(bank: BankClient) -> None:
    b = await call(bank, "get_balance", {"account_id": "acc_001"})
    assert b["id"] == "acc_001" and b["account_no_masked"].startswith("****")
    # Aurix 不依赖澜台的 held 字段（预留由 Aurix 本地账本实现）
    assert money(b["available"]) <= money(b["balance"])
    assert money(b["single_limit"]) > 0 and money(b["daily_limit"]) >= money(b["single_limit"])
    for key in ("today_transferred_out", "daily_remaining"):
        money(b[key])


async def test_list_transactions_paging(bank: BankClient) -> None:
    page = await call(bank, "list_transactions", {"account_id": "acc_001", "limit": 5})
    assert len(page["items"]) == 5 and page["next_cursor"] == 5
    nxt = await call(bank, "list_transactions", {"account_id": "acc_001", "limit": 5, "cursor": 5})
    assert {t["id"] for t in page["items"]}.isdisjoint(t["id"] for t in nxt["items"])
    big = await call(
        bank,
        "list_transactions",
        {"account_id": "acc_001", "direction": "out", "min_amount": Decimal("1000")},
    )
    assert all(Decimal(t["amount"]) >= 1000 for t in big["items"])


async def test_other_users_account_not_owned(bank: BankClient) -> None:
    await expect_error(bank, "get_balance", {"account_id": "acc_201"}, "RESOURCE_NOT_OWNED")


# ---------------- 7.2 收款人 ----------------


async def test_list_payees(bank: BankClient) -> None:
    payees = await call(bank, "list_payees", {"q": "李四"})
    assert [p["id"] for p in payees] == ["pye_001"]
    assert payees[0]["ever_paid"] is True


async def test_resolve_payee_by_phone(bank: BankClient) -> None:
    r = await call(bank, "resolve_payee_by_phone", {"phone": "13600000003"})
    assert r["name_masked"] == "张*"  # 只返回脱敏户名


async def test_add_update_remove_payee_and_name_check(bank: BankClient) -> None:
    # 张山（户名不符）被拒，且不区分原因
    await expect_error(
        bank, "add_payee", {"account_no": "6217000040003456", "name": "张山"}, "PAYEE_NOT_FOUND"
    )
    added = await call(bank, "add_payee", {"account_no": "6217000040003456", "name": "张三"})
    new_ids = [i for i in bank.ids.ids(IdKind.PAYEE) if i not in ("pye_001", "pye_002")]
    assert len(new_ids) == 1, added
    pid = new_ids[0]
    renamed = await call(bank, "update_payee_alias", {"payee_id": pid, "alias": "老同学"})
    assert "老同学" in str(renamed)
    await call(bank, "remove_payee", {"payee_id": pid})
    assert pid not in {p["id"] for p in await call(bank, "list_payees")}


async def test_add_blacklisted_payee_rejected(bank: BankClient) -> None:
    await expect_error(
        bank,
        "add_payee",
        {"account_no": "6222000088886666", "name": "刘某某", "bank_code": "OTHER"},
        "PAYEE_NOT_FOUND",
    )


# ---------------- 7.4 定期 ----------------


async def test_deposit_products_and_holdings(bank: BankClient) -> None:
    products = await call(bank, "list_deposit_products")
    assert {"prd_3m", "prd_6m", "prd_12m", "prd_36m"} <= {p["id"] for p in products}
    holdings = await call(bank, "list_deposit_holdings")
    assert "hld_001" in {h["id"] for h in holdings}


async def test_prepare_deposit(bank: BankClient) -> None:
    op = await prepare(
        bank,
        "prepare_deposit",
        {"account_id": "acc_001", "product_id": "prd_3m", "amount": "1000"},
    )
    assert op.type == "deposit_create" and not op.status.is_terminal
    assert op.summary["amount"] == "1000.00"


async def test_prepare_early_withdraw(bank: BankClient) -> None:
    op = await prepare(bank, "prepare_early_withdraw", {"holding_id": "hld_001"})
    assert op.type == "deposit_early_withdraw"
    assert "EARLY_WITHDRAW_LOSS" in codes(op)


# ---------------- 7.3 转账、操作、预检 ----------------


async def test_prepare_transfer_to_known_payee(bank: BankClient) -> None:
    op = await prepare(
        bank,
        "prepare_transfer",
        {"from_account_id": "acc_001", "payee_id": "pye_001", "amount": "200"},
        context=CallContext(intent_summary="给李四转 200", user_utterance_excerpt="给李四转200"),
    )
    # 夜间时段或短时间内多笔转出时，澜台自己会把握手加严到验证码（见模块说明）：
    # 这里只断言"准备成功、等用户处理"，加严时原因码必须是澜台那两条硬规则之一。
    assert op.status in (OperationStatus.PREPARED, OperationStatus.OTP_PENDING), op.status
    if op.status is OperationStatus.OTP_PENDING:
        assert codes(op) & BANK_SIDE_ESCALATIONS, codes(op)
    assert op.confirm_url and "balance_after" not in op.summary


async def test_get_operation_and_cancel(bank: BankClient) -> None:
    op = await prepare(
        bank,
        "prepare_transfer",
        {"from_account_id": "acc_001", "payee_id": "pye_001", "amount": "200"},
    )
    COVERED.update({"get_operation", "cancel_operation"})
    again = await bank.get_operation(op.operation_id)
    assert again.status is op.status and not again.status.is_terminal
    cancelled = await bank.cancel_operation(op.operation_id)
    assert cancelled.status is OperationStatus.CANCELLED
    entry = bank.pending.get(op.operation_id)
    assert entry is not None and entry.is_terminal


async def test_precheck_transfer_risk(bank: BankClient) -> None:
    r = await call(
        bank,
        "precheck_transfer_risk",
        {"from_account_id": "acc_001", "payee_id": "pye_001", "amount": "200"},
    )
    # 预检同样受银行时钟影响；加严时原因码必须是澜台那两条硬规则之一
    assert r["risk"]["required_action"] in ("confirm", "otp"), r["risk"]
    if r["risk"]["required_action"] == "otp":
        assert {x["code"] for x in r["risk"]["reasons"]} & BANK_SIDE_ESCALATIONS, r["risk"]
    assert bank.pending.all() == []  # 预检不创建操作


async def test_new_payee_name_check_zhangsan_vs_zhangshan(bank: BankClient) -> None:
    """种子数据：账号 6217000040003456 户名张三；写成张山被拒（PAYEE_NOT_FOUND），不创建操作。"""
    base = {"from_account_id": "acc_001", "payee_account_no": "6217000040003456", "amount": "2000"}
    await expect_error(bank, "prepare_transfer", {**base, "payee_name": "张山"}, "PAYEE_NOT_FOUND")
    assert bank.pending.all() == []
    op = await prepare(bank, "prepare_transfer", {**base, "payee_name": "张三"})
    assert op.status is OperationStatus.OTP_PENDING  # 新收款人需 OTP
    assert "NEW_PAYEE" in codes(op)


async def test_blacklist_blocked(bank: BankClient) -> None:
    args = {
        "from_account_id": "acc_001",
        "payee_account_no": "6222000088886666",
        "payee_name": "刘某某",
        "bank_code": "OTHER",
        "amount": "100",
    }
    pre = await call(bank, "precheck_transfer_risk", args)
    assert pre["risk"]["required_action"] == "block"
    op = await prepare(bank, "prepare_transfer", args)
    assert op.status is OperationStatus.BLOCKED and op.confirm_url is None
    assert "BLACKLIST_HIT" in codes(op)
    entry = bank.pending.get(op.operation_id)
    assert entry is not None and entry.is_terminal


async def test_step_up_otp_1500_to_lisi(bank: BankClient) -> None:
    """S1 验收：Aurix 判定红色后带 step_up 向李四（已转过）转 1500 → OTP_PENDING。

    "澜台自身只要求确认"这一段依赖演示时钟：夜间时段或短时间内多笔转出时，澜台自己就会要求
    验证码，那时无法演示 Aurix 的加严。命中这两条硬规则就明确跳过（并提示拨钟），
    不把环境问题算成失败；其它情况仍严格要求"澜台自己只要确认"。
    """
    args = {"from_account_id": "acc_001", "payee_id": "pye_001", "amount": "1500"}
    plain = await call(bank, "precheck_transfer_risk", args)
    if plain["risk"]["required_action"] != "confirm":
        reasons = {x["code"] for x in plain["risk"]["reasons"]}
        assert reasons & BANK_SIDE_ESCALATIONS, plain["risk"]
        pytest.skip(
            "银行时钟在夜间时段（0~6 点）或近期转出较多，澜台自身已要求验证码，"
            "无法演示 step_up 加严；请在澜台前端把银行时钟拨到白天后重跑"
        )
    op = await prepare(bank, "prepare_transfer", args, step_up="otp", context=fresh_ctx())
    assert op.status is OperationStatus.OTP_PENDING
    assert op.risk.required_action is RequiredAction.OTP
    assert "AGENT_STEP_UP" in codes(op)
    entry = bank.pending.get(op.operation_id)
    assert entry is not None and entry.step_up == "otp"


async def test_idempotent_replay_and_conflict(bank: BankClient) -> None:
    args = {"from_account_id": "acc_001", "payee_id": "pye_001", "amount": "300"}
    ctx = fresh_ctx()
    first = await prepare(bank, "prepare_transfer", args, context=ctx)
    replay = await prepare(bank, "prepare_transfer", args, context=ctx)
    assert replay.operation_id == first.operation_id
    entry = bank.pending.get(first.operation_id)
    assert entry is not None
    with pytest.raises(BankError) as e:  # 同键不同内容
        await bank.call(
            "prepare_transfer",
            {**args, "amount": "301"},
            idempotency_key=entry.idempotency_key,
        )
    assert e.value.code == "IDEMPOTENCY_CONFLICT"


# ---------------- 7.5 卡片与额度 ----------------


async def test_list_and_get_card(bank: BankClient) -> None:
    cards = await call(bank, "list_cards")
    assert {c["id"] for c in cards} == {"crd_001", "crd_002"}
    card = await call(bank, "get_card", {"card_id": "crd_001"})
    assert card["id"] == "crd_001" and card["status"]
    assert set(card["controls"]) == {"online", "overseas", "atm"}
    assert all(isinstance(v, bool) for v in card["controls"].values())


async def test_freeze_then_unfreeze_prepare(bank: BankClient) -> None:
    r = await call(bank, "freeze_card", {"card_id": "crd_002"})  # 之前已冻结时 changed=False
    assert isinstance(r["changed"], bool) and r["card"]["status"] == "frozen"
    assert (await call(bank, "freeze_card", {"card_id": "crd_002"}))["changed"] is False
    op = await prepare(bank, "prepare_card_unfreeze", {"card_id": "crd_002"})
    assert op.status is OperationStatus.OTP_PENDING and "CARD_UNFREEZE" in codes(op)


async def test_prepare_card_report_loss(bank: BankClient) -> None:
    op = await prepare(bank, "prepare_card_report_loss", {"card_id": "crd_001"})
    assert op.type == "card_report_loss" and "CARD_REPORT_LOSS" in codes(op)
    assert op.risk.required_action is RequiredAction.CONFIRM  # 澜台只要确认，赛题要求红色
    red = await prepare(
        bank,
        "prepare_card_report_loss",
        {"card_id": "crd_002"},
        step_up="otp",
        context=fresh_ctx(),
    )
    assert red.status is OperationStatus.OTP_PENDING


async def test_prepare_card_reissue_requires_lost_card(bank: BankClient) -> None:
    await expect_error(bank, "prepare_card_reissue", {"card_id": "crd_001"}, "CARD_STATE_INVALID")


async def test_close_card_controls_and_open_requires_prepare(bank: BankClient) -> None:
    # 关闭本来就关着的境外开关：验证接口而不改动用户的线上 / ATM 开关
    before = (await call(bank, "get_card", {"card_id": "crd_001"}))["controls"]
    r = await call(bank, "close_card_controls", {"card_id": "crd_001", "overseas": False})
    after = r["card"]["controls"]
    assert after["overseas"] is False
    assert (after["online"], after["atm"]) == (before["online"], before["atm"])
    err = await expect_error(
        bank, "close_card_controls", {"card_id": "crd_001", "overseas": True}, "CONFIRM_REQUIRED"
    )
    assert err.details["use"] == "/api/v1/cards/crd_001/controls/prepare"


async def test_prepare_card_controls_overseas(bank: BankClient) -> None:
    op = await prepare(bank, "prepare_card_controls", {"card_id": "crd_001", "overseas": True})
    assert op.status is OperationStatus.OTP_PENDING
    assert "CONTROL_OVERSEAS_ON" in codes(op)


async def test_lower_card_limits_and_raise_needs_prepare(bank: BankClient) -> None:
    current = money((await call(bank, "get_card", {"card_id": "crd_001"}))["limits"]["daily"])
    target = min(current, Decimal("30000"))  # 只调到不高于当前值，重复运行不会一路往下调
    r = await call(bank, "lower_card_limits", {"card_id": "crd_001", "daily_limit": target})
    assert money(r["card"]["limits"]["daily"]) == target
    op = await prepare(
        bank, "prepare_card_limits", {"card_id": "crd_001", "daily_limit": target + 10000}
    )
    assert op.status is OperationStatus.OTP_PENDING and "LIMIT_RAISE" in codes(op)


async def test_lower_account_limits_and_raise_needs_prepare(bank: BankClient) -> None:
    before = await call(bank, "get_balance", {"account_id": "acc_001"})
    target = min(money(before["single_limit"]), Decimal("20000"))
    await call(bank, "lower_account_limits", {"account_id": "acc_001", "single_limit": target})
    b = await call(bank, "get_balance", {"account_id": "acc_001"})
    assert money(b["single_limit"]) == target
    op = await prepare(
        bank,
        "prepare_account_limits",
        {"account_id": "acc_001", "daily_limit": money(b["daily_limit"]) + 50000},
    )
    assert op.type == "account_limits" and op.status is OperationStatus.OTP_PENDING


async def test_prepare_card_apply(bank: BankClient) -> None:
    op = await prepare(bank, "prepare_card_apply", {"account_id": "acc_001"})
    assert op.type == "card_apply" and "CARD_APPLY" in codes(op)


# ---------------- 7.6 代扣 ----------------


async def test_mandates(bank: BankClient) -> None:
    """代扣协议：断言结构并真正走一次取消路径（42 工具覆盖靠这里）。

    协议状态会变——之前的联调可能已经把某几笔（例如 apy_003）取消掉了，所以不要求哪一笔
    还在生效中；有生效的就取消它，一笔都没有就取消一个已取消的、断言被拒。
    """
    mandates = await call(bank, "list_mandates", {"status": "active"})
    assert all({"id", "merchant"} <= set(m) for m in mandates), mandates
    if mandates:
        target = next((m["id"] for m in mandates if m["id"] == "apy_003"), mandates[0]["id"])
        op = await prepare(bank, "prepare_mandate_cancel", {"mandate_id": target})
        assert op.type == "mandate_cancel" and "MANDATE_CANCEL" in codes(op)
        return
    COVERED.add("prepare_mandate_cancel")
    with pytest.raises(BankError) as e:
        await bank.call("prepare_mandate_cancel", {"mandate_id": "apy_003"})
    assert e.value.code in ("MANDATE_NOT_ACTIVE", "MANDATE_NOT_FOUND", "NOT_FOUND"), e.value


# ---------------- 7.8 商户支付 ----------------


async def test_merchants_and_payment(bank: BankClient) -> None:
    merchants = await call(bank, "list_merchants")
    assert {"mch_flower", "mch_cake"} <= {m["id"] for m in merchants}
    op = await prepare(
        bank,
        "prepare_merchant_payment",
        {
            "card_id": "crd_001",
            "merchant_id": "mch_flower",
            "amount": "399",
            "order_ref": f"it-{uuid4().hex[:12]}",
        },
    )
    assert op.type == "merchant_payment" and not op.status.is_terminal


async def test_risky_merchant_blocked(bank: BankClient) -> None:
    op = await prepare(
        bank,
        "prepare_merchant_payment",
        {
            "card_id": "crd_001",
            "merchant_id": "mch_risky",
            "amount": "50",
            "order_ref": f"it-{uuid4().hex[:12]}",
        },
    )
    assert op.status is OperationStatus.BLOCKED and "MERCHANT_RISKY" in codes(op)


# ---------------- 7.10 事件 ----------------


async def test_events(bank: BankClient) -> None:
    await call(bank, "freeze_card", {"card_id": "crd_002"})
    feed = await call(bank, "get_events", {"after_id": 0, "types": "card"})
    assert any(e["type"] == "card" and e["data"]["card_id"] == "crd_002" for e in feed["items"])
    assert feed["next_after_id"] >= 1


# ---------------- 7.9 风险测评与理财 ----------------


async def test_risk_profile_and_questionnaire(bank: BankClient) -> None:
    profile = await call(bank, "get_risk_profile")
    assert (profile["status"], profile["level"]) == ("valid", 3)
    q = await call(bank, "get_risk_questionnaire")
    assert q["questions"]


async def test_wealth_suitability_r3_r4_r5(bank: BankClient) -> None:
    """种子数据：测试1（R3）买 R3 仅确认、R4 需 OTP、R5 被拦截。"""
    products = {p["id"]: p for p in await call(bank, "list_wealth_products")}
    assert products["wp_growth"]["suitability"] == "mismatch"
    assert products["wp_tech"]["suitability"] == "forbidden"
    base = {"account_id": "acc_001", "amount": "1000"}
    r3 = await prepare(bank, "prepare_wealth_subscribe", {**base, "product_id": "wp_mix"})
    assert r3.status is OperationStatus.PREPARED
    r4 = await prepare(bank, "prepare_wealth_subscribe", {**base, "product_id": "wp_growth"})
    assert r4.status is OperationStatus.OTP_PENDING and "RISK_LEVEL_MISMATCH" in codes(r4)
    r5 = await prepare(bank, "prepare_wealth_subscribe", {**base, "product_id": "wp_tech"})
    assert r5.status is OperationStatus.BLOCKED and "RISK_LEVEL_FORBIDDEN" in codes(r5)


async def test_wealth_holdings_and_redeem(bank: BankClient) -> None:
    COVERED.add("prepare_wealth_redeem")
    with pytest.raises(BankError) as e:  # 不存在的持仓
        await bank.call("prepare_wealth_redeem", {"holding_id": "whd_none"})
    assert e.value.http_status == 404
    holdings = await call(bank, "list_wealth_holdings")
    assert isinstance(holdings, list)
    active = [h for h in holdings if h.get("status") == "active"]
    if active:  # 有持仓时再走一遍真实赎回预处理（夹具会在结束时取消）
        h = active[0]
        assert bank.ids.seen(h["id"], IdKind.WEALTH_HOLDING)
        money(h["shares"])
        op = await prepare(bank, "prepare_wealth_redeem", {"holding_id": h["id"]})
        assert op.type == "wealth_redeem" and not op.status.is_terminal


# ---------------- 覆盖检查 ----------------


async def test_all_42_tools_covered() -> None:
    """放在最后：确认本文件把 42 个工具都调用过（按收集顺序执行）。"""
    assert set(BANK_TOOLS) == COVERED, sorted(set(BANK_TOOLS) - COVERED)
