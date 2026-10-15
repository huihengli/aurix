import ast
import pathlib

from fastapi.testclient import TestClient

from aurix_agent.runtime.app import create_app as create_runtime
from aurix_common.config import ExecutorSettings, RuntimeSettings
from aurix_executor.app import create_app as create_executor

SRC = pathlib.Path(__file__).resolve().parents[1] / "src"


def test_runtime_health() -> None:
    client = TestClient(create_runtime(RuntimeSettings(_env_file=None)))  # type: ignore[call-arg]
    assert client.get("/healthz").json() == {"status": "ok", "service": "runtime", "env": "dev"}


def test_executor_health() -> None:
    client = TestClient(create_executor(ExecutorSettings(_env_file=None)))  # type: ignore[call-arg]
    assert client.get("/healthz").json() == {"status": "ok", "service": "executor", "env": "dev"}


def _imported_modules(pkg: str) -> set[str]:
    found: set[str] = set()
    for path in (SRC / pkg).rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                found.update(a.name for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                found.add(node.module)
    return found


def test_executor_does_not_import_agent() -> None:
    """执行器与运行时进程隔离：执行器代码不得依赖运行时代码。"""
    assert not any(m.startswith("aurix_agent") for m in _imported_modules("aurix_executor"))


def test_agent_does_not_import_executor() -> None:
    assert not any(m.startswith("aurix_executor") for m in _imported_modules("aurix_agent"))


def test_runtime_never_references_other_channels() -> None:
    """运行时只调 /api/v1/*：运行时源码与联调测试里不得出现 /ui/、/admin/、/api/exec 路径。"""
    integration = SRC.parent / "tests" / "integration"
    paths = [*(SRC / "aurix_agent").rglob("*.py"), *integration.rglob("*.py")]
    assert any(p.parent == integration for p in paths)
    for path in paths:
        text = path.read_text(encoding="utf-8")
        for banned in ("/ui/", "/admin/", "/api/exec"):
            assert banned not in text, f"{path.name} 引用了 {banned}"
