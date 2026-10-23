import ast
import inspect
import pathlib

from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from aurix_agent.runtime.app import create_app as create_runtime
from aurix_common.config import ExecutorSettings, RuntimeSettings
from aurix_executor.app import create_app as create_executor

SRC = pathlib.Path(__file__).resolve().parents[1] / "src"


def test_runtime_health() -> None:
    client = TestClient(
        create_runtime(RuntimeSettings(_env_file=None, runtime_allowed_hosts=["testserver"]))
    )  # type: ignore[call-arg]
    assert client.get("/healthz").json() == {"status": "ok", "service": "runtime", "env": "dev"}


def test_executor_health() -> None:
    client = TestClient(
        create_executor(ExecutorSettings(_env_file=None, executor_allowed_hosts=["testserver"]))
    )  # type: ignore[call-arg]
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


def test_product_code_does_not_import_evals_or_test_doubles() -> None:
    """评测与测试替身只在测试侧：产品代码不得依赖它们（不留测试后门）。"""
    test_side = ("evals", "fake_lantai", "agent_harness", "executor_harness")
    for pkg in ("aurix_common", "aurix_agent", "aurix_executor"):
        mods = _imported_modules(pkg)
        assert not any(m.split(".")[0] in test_side for m in mods), pkg


def test_runtime_never_references_other_channels() -> None:
    """运行时只调 /api/v1/*：运行时源码与联调测试里不得出现 /ui/、/admin/、/api/exec 路径。"""
    integration = SRC.parent / "tests" / "integration"
    paths = [*(SRC / "aurix_agent").rglob("*.py"), *integration.rglob("*.py")]
    assert any(p.parent == integration for p in paths)
    for path in paths:
        text = path.read_text(encoding="utf-8")
        for banned in ("/ui/", "/admin/", "/api/exec"):
            assert banned not in text, f"{path.name} 引用了 {banned}"


def test_executor_only_references_exec_channel() -> None:
    """执行器只调 /api/exec/*：执行器源码里不得出现 /api/v1/、/admin/ 路径。"""
    for path in (SRC / "aurix_executor").rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        for banned in ("/api/v1", "/admin/"):
            assert banned not in text, f"{path.name} 引用了 {banned}"


def test_no_executor_token_literal_in_runtime() -> None:
    """运行时不处理执行器令牌：源码不引用 EXECUTOR_TOKEN_PREFIX（只认 lt_a_，其它一律拒绝）。"""
    for path in (SRC / "aurix_agent").rglob("*.py"):
        assert "EXECUTOR_TOKEN_PREFIX" not in path.read_text(encoding="utf-8"), path.name


def test_http_endpoints_run_on_the_event_loop() -> None:
    """接口一律 async def：同步接口会被 FastAPI 放进线程池，与事件循环里的确认框、主动消息并发
    读写。实测 `/ui/dialogs` 在线程里读到刚登记、还没生成 nonce 的确认框，
    用户点确认报 ACTION_INVALID。"""
    for app in (
        create_runtime(RuntimeSettings(_env_file=None)),  # type: ignore[call-arg]
        create_executor(ExecutorSettings(_env_file=None)),  # type: ignore[call-arg]
    ):
        sync = [
            r.path
            for r in app.routes
            if isinstance(r, APIRoute) and not inspect.iscoroutinefunction(r.endpoint)
        ]
        assert sync == [], sync
