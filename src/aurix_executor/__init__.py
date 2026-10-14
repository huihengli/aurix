"""确认执行器：独立进程，唯一持有 executor_token、唯一调用 /api/exec 的组件。

设计见 docs/确认执行器设计.md。本包不得依赖 aurix_agent。
"""
