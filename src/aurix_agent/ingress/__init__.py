"""入口处理：文本规范化、敏感号码抽取、注入检测、反诈话术识别、角色边界判定。

`ingest_text` / `ingest_data` 在 `aurix_agent.ingress.pipeline` 里：
它依赖 refs，为避免循环导入不在这里导出。角色边界（`ingress/scope.py`）与注入、反诈同理，
由会话编排直接导入。
"""

from aurix_agent.ingress.extract import (
    NumberKind,
    NumberSpan,
    OtpSpan,
    classify,
    find_numbers,
    find_otps,
    id_checksum_ok,
)
from aurix_agent.ingress.normalize import normalize_text, to_halfwidth

__all__ = [
    "NumberKind",
    "NumberSpan",
    "OtpSpan",
    "classify",
    "find_numbers",
    "find_otps",
    "id_checksum_ok",
    "normalize_text",
    "to_halfwidth",
]
