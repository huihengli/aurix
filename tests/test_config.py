from datetime import timedelta

import pytest
from pydantic import ValidationError

from aurix_common.config import AppEnv, CommonSettings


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
