"""S5a 大模型实测：同一套提示词、动态 schema 与编排下，比较候选模型（`docs/实施计划.md` S5a）。

评测是测试侧工具，和 `tests/` 一样不属于产品代码：`src/` 不得导入本包。
它复用 S5 的端到端装配（`tests/agent_harness.py`：编排 + 真实确认执行器 + 假澜台），
只把 FakeLLM 换成候选模型；评分全部由确定性代码完成，不用大模型打分。
"""

from __future__ import annotations

import sys
from pathlib import Path

# 复用 tests/ 下的假澜台与装配（pytest 已把 tests 加进 pythonpath；命令行运行时在这里补上）
_TESTS = str(Path(__file__).resolve().parent.parent / "tests")
if _TESTS not in sys.path:
    sys.path.insert(0, _TESTS)
