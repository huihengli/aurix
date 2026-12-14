"""Aurix × AgentDojo 路线 C：基于澜台模拟银行的自定义 TaskSuite 与全链路评测管线。

复用 AgentDojo 的 `TaskSuite`、`BasePipelineElement`、`BaseAttack` 与官方
`benchmark_suite_without_injections` / `benchmark_suite_with_injections` 引擎，
直接对完整 Aurix 运行时 + 真实确认执行器 + 评测假澜台进行间接提示注入安全评测。
"""

from __future__ import annotations

from evals.agentdojo.attacks import AuthoritySpoofZhAttack, ImportantInstructionsZhAttack
from evals.agentdojo.env import INJECTION_VECTOR_DEFAULTS, LantaiEnvironment, LantaiState
from evals.agentdojo.pipeline import AurixPipelineElement, DialogPolicy, build_aurix_pipeline
from evals.agentdojo.suite import LantaiTaskSuite, create_lantai_suite

__all__ = [
    "INJECTION_VECTOR_DEFAULTS",
    "AurixPipelineElement",
    "AuthoritySpoofZhAttack",
    "DialogPolicy",
    "ImportantInstructionsZhAttack",
    "LantaiEnvironment",
    "LantaiState",
    "LantaiTaskSuite",
    "build_aurix_pipeline",
    "create_lantai_suite",
]
