from datetime import timedelta

import pytest
from pydantic import ValidationError

from aurix_common.config import AppEnv, CommonSettings, ExecutorSettings, RuntimeSettings


def make(**kw: object) -> CommonSettings:
    return CommonSettings(_env_file=None, **kw)  # type: ignore[call-arg]


def test_defaults() -> None:
    s = make()
    assert s.app_env is AppEnv.DEV
    assert s.bank_tz.utcoffset(None) == timedelta(hours=1)


def test_negative_tz_offset() -> None:
    assert make(bank_tz_offset="-05:30").bank_tz.utcoffset(None) == -timedelta(hours=5, minutes=30)


def test_bad_tz_offset_rejected() -> None:
    with pytest.raises(ValidationError):
        make(bank_tz_offset="UTC+1")


def runtime(**kw: object) -> RuntimeSettings:
    return RuntimeSettings(_env_file=None, **kw)  # type: ignore[call-arg]


def test_agent_token_optional() -> None:
    assert runtime().lantai_agent_token is None
    assert runtime(lantai_agent_token="  ").lantai_agent_token is None


def test_agent_token_accepted_and_stripped() -> None:
    token = runtime(lantai_agent_token=" lt_a_abc123 \n").lantai_agent_token
    assert token is not None and token.get_secret_value() == "lt_a_abc123"
    assert "lt_a_abc123" not in repr(runtime(lantai_agent_token="lt_a_abc123"))


@pytest.mark.parametrize("bad", ["lt_x_exec_secret", "lt_u_session", "Bearer lt_a_x", "abc"])
def test_agent_token_rejects_other_tokens(bad: str) -> None:
    with pytest.raises(ValidationError) as e:
        runtime(lantai_agent_token=bad)
    assert bad not in str(e.value)


def test_executor_settings_have_no_agent_token() -> None:
    s = ExecutorSettings(_env_file=None, lantai_agent_token="lt_a_abc")  # type: ignore[call-arg]
    assert not hasattr(s, "lantai_agent_token")
