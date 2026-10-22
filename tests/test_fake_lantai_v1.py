"""假澜台自身的行为：S6 场景回归依赖它与接口文档一致。

放宽要走 prepare、卡片状态约束、流水分页、户名核验与黑名单。
"""

from __future__ import annotations

import json
from typing import Any

import httpx

from aurix_common.clock import FixedClock
from executor_harness import T0
from fake_lantai import AGENT_TOKEN
from fake_lantai_v1 import BLACKLISTED, NEW_PAYEE_ACCOUNT, FakeLantaiV1
from scenario_bank import ScenarioLantai


def _call(bank: FakeLantaiV1, method: str, path: str, body: Any = None, **params: Any) -> Any:
    req = httpx.Request(
        method,
        f"http://bank/api/v1{path}",
        params=params,
        headers={"authorization": f"Bearer {AGENT_TOKEN}"},
        content=json.dumps(body).encode() if body is not None else b"",
    )
    return bank(req).json()


def _bank() -> FakeLantaiV1:
    return FakeLantaiV1(FixedClock(T0))


def test_loosening_directly_requires_prepare() -> None:
    b = _bank()
    r = _call(b, "PUT", "/cards/crd_001/controls", {"overseas": True})
    assert r["error"]["code"] == "CONFIRM_REQUIRED"
    assert r["error"]["details"]["use"] == "/api/v1/cards/crd_001/controls/prepare"
    r = _call(b, "PUT", "/cards/crd_001/limits", {"daily_limit": "60000"})
    assert r["error"]["code"] == "CONFIRM_REQUIRED"
    r = _call(b, "PUT", "/cards/crd_001/controls", {"atm": False})
    assert r["data"]["changed"] is True and b.cards["crd_001"]["controls"]["atm"] is False


def test_card_state_rules() -> None:
    b = _bank()
    assert _call(b, "POST", "/cards/crd_001/reissue/prepare", {})["error"]["code"] == (
        "CARD_STATE_INVALID"
    )
    assert _call(b, "POST", "/cards/crd_001/unfreeze/prepare", {})["error"]["code"] == (
        "CARD_STATE_INVALID"
    )
    loss = _call(b, "POST", "/cards/crd_001/report-loss/prepare", {})["data"]
    assert loss["status"] == "PREPARED" and loss["risk"]["reasons"][0]["code"] == "CARD_REPORT_LOSS"
    red = _call(b, "POST", "/cards/crd_002/report-loss/prepare", {"step_up": "otp"})["data"]
    assert red["status"] == "OTP_PENDING"


def test_loosen_controls_needs_otp_and_tightening_only_does_not() -> None:
    b = _bank()
    op = _call(b, "POST", "/cards/crd_001/controls/prepare", {"overseas": True})["data"]
    assert op["status"] == "OTP_PENDING"
    assert {x["code"] for x in op["risk"]["reasons"]} == {"CONTROL_OVERSEAS_ON"}
    op = _call(b, "POST", "/cards/crd_001/controls/prepare", {"atm": False})["data"]
    assert op["status"] == "PREPARED" and op["risk"]["reasons"] == []


def test_card_apply_quota() -> None:
    b = _bank()
    b.cards["crd_009"] = {**b.cards["crd_001"], "id": "crd_009"}
    b.cards["crd_010"] = {**b.cards["crd_001"], "id": "crd_010"}
    r = _call(b, "POST", "/cards/apply/prepare", {"account_id": "acc_001"})
    assert r["error"]["code"] == "CARD_QUOTA_REACHED"


def test_add_payee_checks_name_and_blacklist() -> None:
    b = _bank()
    bad = {"account_no": NEW_PAYEE_ACCOUNT, "name": "张山"}
    assert _call(b, "POST", "/payees", bad)["error"]["code"] == "PAYEE_NOT_FOUND"
    black = {"account_no": BLACKLISTED, "name": "刘某某", "bank_code": "OTHER"}
    assert _call(b, "POST", "/payees", black)["error"]["code"] == "PAYEE_NOT_FOUND"
    ok = _call(b, "POST", "/payees", {"account_no": NEW_PAYEE_ACCOUNT, "name": "张三"})["data"]
    assert ok["already_exists"] is False and ok["ever_paid"] is False
    again = _call(b, "POST", "/payees", {"account_no": NEW_PAYEE_ACCOUNT, "name": "张三"})["data"]
    assert again["already_exists"] is True and again["id"] == ok["id"]


def test_resolve_by_phone_returns_only_masked_name() -> None:
    b = _bank()
    assert _call(b, "GET", "/payees/resolve", phone="13600000003")["data"]["name_masked"] == "张*"
    miss = _call(b, "GET", "/payees/resolve", phone="13900000009")
    assert miss["error"]["code"] == "PAYEE_NOT_FOUND"


def test_precheck_reports_blacklist_as_block() -> None:
    b = _bank()
    body = {
        "from_account_id": "acc_001",
        "payee_account_no": BLACKLISTED,
        "payee_name": "刘某某",
        "bank_code": "OTHER",
        "amount": "500",
    }
    risk = _call(b, "POST", "/risk/precheck", body)["data"]["risk"]
    assert risk["required_action"] == "block" and risk["reasons"][0]["code"] == "BLACKLIST_HIT"
    assert b.ops == {}


def test_transactions_are_paged_newest_first() -> None:
    b = ScenarioLantai(FixedClock(T0))
    first = _call(b, "GET", "/accounts/acc_001/transactions", limit=50)["data"]
    assert len(first["items"]) == 50 and first["next_cursor"] == 50
    times = [t["occurred_at"] for t in first["items"]]
    assert times == sorted(times, reverse=True)
    seen = len(first["items"])
    cursor = first["next_cursor"]
    while cursor is not None:
        page = _call(b, "GET", "/accounts/acc_001/transactions", limit=100, cursor=cursor)["data"]
        seen += len(page["items"])
        cursor = page["next_cursor"]
    assert seen == len([t for t in b.transactions if t["account_id"] == "acc_001"])
    bad = _call(b, "GET", "/accounts/acc_001/transactions", limit=101)
    assert bad["error"]["code"] == "VALIDATION_ERROR"
