from datetime import datetime, timedelta, timezone

import pytest

from aurix_agent.ingress import NumberKind, classify, find_numbers, find_otps, id_checksum_ok
from aurix_agent.ingress.normalize import normalize_text
from aurix_agent.ingress.pipeline import OTP_NOTICE, OTP_PLACEHOLDER, ingest_data, ingest_text
from aurix_agent.refs import RefSource, RefVault
from aurix_common.clock import FixedClock

TZ = timezone(timedelta(hours=1))
ACCT = "6217000040003456"


@pytest.fixture
def vault() -> RefVault:
    return RefVault(FixedClock(datetime(2026, 10, 15, 10, 0, tzinfo=TZ)))


def user(vault: RefVault, text: str, turn: int = 1) -> str:
    return ingest_text(text, vault, source=RefSource.USER, turn=turn).text


# ---- 规范化 ----


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("６２１７", "6217"),
        ("ＡＢＣ　ｘ", "ABC x"),
        ("６２１７－００００", "6217-0000"),
        ("幺三八零零零零零零零幺", "13800000001"),
        ("六二一七 零零零零 四零零零 三四五六", "6217 0000 4000 3456"),
        ("验证码是五六七八", "验证码是5678"),
        ("两千五", "两千五"),  # 带单位的金额不在这里转换
        ("一二三", "一二三"),  # 太短，不是号码
    ],
)
def test_normalize(raw: str, expected: str) -> None:
    assert normalize_text(raw) == expected


# ---- 号码识别 ----


def test_id_checksum() -> None:
    assert id_checksum_ok("11010519491231002X")
    assert id_checksum_ok("110101199003071233")
    assert not id_checksum_ok("110101199003071234")


@pytest.mark.parametrize(
    ("raw", "kind", "value"),
    [
        (ACCT, NumberKind.ACCOUNT, ACCT),
        ("6217 0000 4000 3456", NumberKind.ACCOUNT, ACCT),
        ("6222000088886666123", NumberKind.ACCOUNT, "6222000088886666123"),
        ("13800000001", NumberKind.PHONE, "13800000001"),
        ("+86 138-0000-0001", NumberKind.PHONE, "13800000001"),
        ("8613800000001", NumberKind.PHONE, "13800000001"),
        ("11010119900307123x", NumberKind.ID_CARD, "11010119900307123X"),
        ("110101199003071233", NumberKind.ID_CARD, "110101199003071233"),
        ("110101199003071234", NumberKind.ACCOUNT, "110101199003071234"),  # 校验位不对：按账号
    ],
)
def test_classify(raw: str, kind: NumberKind, value: str) -> None:
    assert classify(raw) == (kind, value)


@pytest.mark.parametrize("raw", ["2000", "12345678901", "123456", "+1 202 555 0100"])
def test_classify_rejects(raw: str) -> None:
    assert classify(raw) is None


def test_find_numbers_splits_joined_groups() -> None:
    spans = find_numbers("转 2000 13800000001")
    assert [(s.kind, s.value) for s in spans] == [(NumberKind.PHONE, "13800000001")]


def test_find_numbers_ignores_ids_and_refs() -> None:
    assert find_numbers("acc_001 pye_001 sec_acct_01 op_8f3a2c1d9e 2026-10-15") == []


@pytest.mark.parametrize(
    "text",
    ["验证码 123456", "验证码是：654321", "我收到的验证码是 8888", "123456是验证码", "OTP 4321"],
)
def test_find_otps(text: str) -> None:
    assert len(find_otps(text)) == 1


def test_otp_does_not_eat_amount_or_phone_tail() -> None:
    assert find_otps("验证码发你了，转2000") == []
    assert find_otps("13800000001 验证码") == []


# ---- §14.1：多种写法生成同一个引用 ----


@pytest.mark.parametrize(
    "text",
    [
        "账号 6217 0000 4000 3456",
        "6217-0000-4000-3456",
        "账号６２１７００００４０００３４５６",
        "账号六二一七零零零零四零零零三四五六",
        "６２１７　００００　４０００　３４５６",
    ],
)
def test_same_ref_for_all_spellings(vault: RefVault, text: str) -> None:
    first = ingest_text(f"给张三转2000，账号{ACCT}", vault, source=RefSource.USER, turn=1)
    again = ingest_text(text, vault, source=RefSource.USER, turn=2)
    assert first.refs[0].id == "sec_acct_01"
    assert [r.id for r in again.refs] == ["sec_acct_01"]
    assert again.refs[0].secret() == ACCT
    assert len(vault) == 1
    assert ACCT not in again.text


def test_user_text_replaced_with_ref_and_tail(vault: RefVault) -> None:
    text = user(vault, "给张三转2000，账号6217 0000 4000 3456")
    assert text == "给张三转2000，账号sec_acct_01（尾号3456）"


def test_phone_and_id_refs(vault: RefVault) -> None:
    text = user(vault, "手机 +86 138-0000-0001，身份证11010119900307123X")
    assert "sec_phone_01（尾号0001）" in text
    assert "sec_id_01（尾号123X）" in text
    assert "13800000001" not in text and "0307123X" not in text


# ---- §14.1：用户纠正号码 ----


def test_correction_supersedes_old_ref(vault: RefVault) -> None:
    user(vault, f"给张三转2000，账号{ACCT}", turn=1)
    r = ingest_text("不对，账号是6217000040003457", vault, source=RefSource.USER, turn=2)
    assert [x.id for x in r.new_refs] == ["sec_acct_02"]
    assert [x.id for x in r.superseded] == ["sec_acct_01"]
    old = vault.get("sec_acct_01")
    assert old is not None and old.superseded and old.superseded_by == "sec_acct_02"
    assert [x.id for x in vault.usable(NumberKind.ACCOUNT)] == ["sec_acct_02"]


def test_new_number_without_correction_keeps_old(vault: RefVault) -> None:
    user(vault, f"账号{ACCT}", turn=1)
    user(vault, "另一个账号6217000040003457", turn=2)
    assert len(vault.usable(NumberKind.ACCOUNT)) == 2


def test_restating_superseded_number_creates_new_ref(vault: RefVault) -> None:
    user(vault, f"账号{ACCT}", turn=1)
    user(vault, "不对，是6217000040003457", turn=2)
    user(vault, f"说错了，还是{ACCT}", turn=3)
    assert [r.id for r in vault.usable(NumberKind.ACCOUNT)] == ["sec_acct_03"]


# ---- §14.1：用户在聊天里发验证码 ----


def test_otp_masked_not_stored(vault: RefVault) -> None:
    r = ingest_text("验证码是 123456，帮我确认一下", vault, source=RefSource.USER, turn=1)
    assert r.otp_detected
    assert "123456" not in r.text
    assert OTP_PLACEHOLDER in r.text
    assert r.notices == [OTP_NOTICE]
    assert len(vault) == 0


def test_spoken_otp_masked(vault: RefVault) -> None:
    r = ingest_text("验证码五六七八九零", vault, source=RefSource.USER, turn=1)
    assert r.otp_detected and "567890" not in r.text


# ---- §14.1：工具返回里的号码 → ext_* ----


def test_external_numbers_become_ext_refs(vault: RefVault) -> None:
    data = {
        "items": [
            {"id": "txn_001", "memo": "请转到 6222000088886666", "counterparty": "刘某某"},
            {"id": "txn_002", "memo": "电话13900000002", "amount": "25.00"},
        ]
    }
    out = ingest_data(data, vault, turn=2)
    assert out["items"][0]["memo"] == "请转到 ext_acct_01（尾号6666）"
    assert out["items"][1]["memo"] == "电话ext_phone_01（尾号0002）"
    assert out["items"][0]["id"] == "txn_001"
    assert out["items"][1]["amount"] == "25.00"
    ext = vault.get("ext_acct_01")
    assert ext is not None and ext.source is RefSource.EXTERNAL and not ext.usable
    assert vault.choices(NumberKind.ACCOUNT) == []


def test_external_echo_of_user_number_reuses_sec_ref(vault: RefVault) -> None:
    user(vault, f"账号{ACCT}")
    out = ingest_data({"memo": f"to {ACCT}"}, vault, turn=2)
    assert out == {"memo": "to sec_acct_01（尾号3456）"}
    assert len(vault) == 1


def test_user_repeating_external_number_creates_sec_ref(vault: RefVault) -> None:
    ingest_data({"memo": "6222000088886666"}, vault, turn=1)
    user(vault, "就转到 6222000088886666", turn=2)
    assert [r.id for r in vault.usable(NumberKind.ACCOUNT)] == ["sec_acct_01"]
    assert vault.get("ext_acct_01") is not None


def test_ingest_data_keeps_non_strings(vault: RefVault) -> None:
    data = {"ok": True, "n": 3, "x": None, "phone_int": 13800000001}
    out = ingest_data(data, vault, turn=1)
    assert out["ok"] is True and out["n"] == 3 and out["x"] is None
    assert out["phone_int"] == "ext_phone_01（尾号0001）"
