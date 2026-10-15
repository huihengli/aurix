"""敏感数据引用机制（sec_* / ext_*）：Vault、解析、修复、渲染。"""

from aurix_agent.refs.render import RenderAnomaly, RenderResult, mask_value, render_ref, render_text
from aurix_agent.refs.resolver import (
    REF_FIELDS,
    RefErrorCode,
    RefField,
    RefIssue,
    RefRepair,
    RefResolutionError,
    RepairKind,
    Resolved,
    ResolvedArgs,
    resolve_ref,
    resolve_tool_args,
)
from aurix_agent.refs.store import EncryptedVaultStore, new_key
from aurix_agent.refs.vault import Ref, RefChoice, RefSource, RefVault, parse_ref_id

__all__ = [
    "REF_FIELDS",
    "EncryptedVaultStore",
    "Ref",
    "RefChoice",
    "RefErrorCode",
    "RefField",
    "RefIssue",
    "RefRepair",
    "RefResolutionError",
    "RefSource",
    "RefVault",
    "RenderAnomaly",
    "RenderResult",
    "RepairKind",
    "Resolved",
    "ResolvedArgs",
    "mask_value",
    "new_key",
    "parse_ref_id",
    "render_ref",
    "render_text",
    "resolve_ref",
    "resolve_tool_args",
]
