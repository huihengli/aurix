import io
import logging

import pytest

from aurix_common.log import RedactingFormatter, configure_logging
from aurix_common.redact import redact


@pytest.mark.parametrize(
    ("raw", "must_not_contain", "expected_fragment"),
    [
        # S0 验收用例
        ("executor token lt_x_abc", "lt_x_abc", "lt_***"),
        ("账号6217000040003456", "6217000040003456", "****3456"),
        ("验证码 123456", "123456", "验证码 ******"),
        # 变体
        ("agent token=lt_a_Zk3-9_q", "lt_a_Zk3-9_q", "lt_***"),
        ("Authorization: Bearer abc.def-123", "abc.def-123", "Bearer ***"),
        ("Incorrect API key provided: sk-proj-Ab12Cd34Ef56", "sk-proj-Ab12Cd34Ef56", "sk-***"),
        ("卡号 6217 0000 4000 3456", "6217 0000 4000 3456", "****3456"),
        ("卡号 6217-0000-4000-3456", "6217-0000-4000-3456", "****3456"),
        ("19位 6222000088886666123", "6222000088886666123", "****6123"),
        ("全角６２１７０００００４０００３４５６", "６２１７０００００４０００３４５６", "****"),
        ("手机 13800000001", "13800000001", "138****0001"),
        ("手机 +86 138-0000-0001", "138-0000-0001", "138****0001"),
        ("身份证 11010119900307123X", "11010119900307123X", "******123X"),
        ("验证码是：654321", "654321", "******"),
        ('{"code": "123456"}', "123456", '"code": "******"'),
        ("OTP 4321", "4321", "OTP ******"),
    ],
)
def test_redacts(raw: str, must_not_contain: str, expected_fragment: str) -> None:
    out = redact(raw)
    assert must_not_contain not in out
    assert expected_fragment in out


@pytest.mark.parametrize(
    "safe",
    [
        "转账金额 20000.00 元",
        "operation_id op_8f3a2c1d9e",
        "2026-10-12T20:05:00+01:00",
        "账户 acc_001 收款人 pye_001",
        "每用户 10 分钟 60 次",
    ],
)
def test_leaves_normal_text(safe: str) -> None:
    assert redact(safe) == safe


def test_formatter_redacts_args_and_exception() -> None:
    stream = io.StringIO()
    logger = logging.getLogger("test.redact")
    handler = logging.StreamHandler(stream)
    handler.setFormatter(RedactingFormatter("%(message)s"))
    logger.addHandler(handler)
    logger.propagate = False
    try:
        logger.warning("token=%s account=%s", "lt_x_secret", "6217000040003456")
        try:
            raise ValueError("bad otp 验证码 998877")
        except ValueError:
            logger.exception("failed")
    finally:
        logger.removeHandler(handler)
    out = stream.getvalue()
    for secret in ("lt_x_secret", "6217000040003456", "998877"):
        assert secret not in out
    assert "Traceback" in out


def test_configure_logging_routes_through_redaction() -> None:
    stream = io.StringIO()
    root = logging.getLogger()
    saved_handlers, saved_level = root.handlers[:], root.level
    try:
        configure_logging("INFO", stream=stream)
        logging.getLogger("uvicorn.error").info("auth lt_x_leak 13800000001")
        out = stream.getvalue()
        assert "lt_x_leak" not in out
        assert "13800000001" not in out
        assert "138****0001" in out
    finally:
        root.handlers[:] = saved_handlers
        root.setLevel(saved_level)


def test_digest_fields_kept_intact() -> None:
    from aurix_common.redact import is_digest, redact_field

    digest = "ab13800000001cd" + "e" * 49  # 十六进制里碰巧有一段像手机号
    assert redact_field("payload_hash", digest) == digest
    assert redact_field("head", digest) == digest
    assert redact_field("sig", "A1b2" * 22) == "A1b2" * 22
    # 不是摘要字段，或值是纯数字 / 太短：照常打码，不能借键名夹带号码
    assert "13800000001" not in redact_field("note", digest)
    assert redact_field("payload_hash", "6217000040003456") == "****3456"
    assert not is_digest("x_hash", "62170000400034561234567890123456")  # 纯数字不算摘要
    assert "13800000001" not in redact_field("hash", "13800000001")
