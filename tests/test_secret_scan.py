"""密钥扫描这道门禁自己的测试：规则要抓得住真密钥，也不能把仓库现有的内容判成密钥。

正例里的样本一律在运行时拼出来（拆分用的片段隔着逗号或变量，不写成相邻字面量）：
否则这些字面量本身就会被扫描器抓走，测试文件反而成了仓库里唯一泄露密钥的地方。
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

import secret_scan
from secret_scan import mask, scan_repo, scan_text

ROOT = Path(__file__).resolve().parents[1]


def joined(*parts: str) -> str:
    """把片段拼成一个字符串（`"".join`，片段之间隔着逗号）。"""
    return "".join(parts)


def concatenated(*parts: str) -> str:
    """拼成源码里 `"a" + "b"` 的形态（片段之间隔着变量，本文件因此不会被自己抓到）。"""
    return " + ".join(f'"{part}"' for part in parts)


def implicitly_joined(*parts: str) -> str:
    """拼成源码里 `"a" "b"` 的隐式拼接形态。"""
    return " ".join(f'"{part}"' for part in parts)


# 样本值也走 `joined()`：写成 `XXX = "<32 位十六进制>"`（或相邻字面量拼接）本身就是一次
# "把密钥写死在文件里"，扫描器会正确地抓出来，那时测试文件就成了唯一命中项。
SECRET_VALUE = joined("8f2b41ad7e6035c1d2b", "9a8f7e6d5c4b3")
VAULT_VALUE = joined("u7nQ2r0YbT1sJm5", "KlC8xWv3HfG6dA9eZpQ==")


def git(root: Path, *args: str) -> None:
    """在临时仓库里跑 git：stdout/stderr 都丢弃，不走管道。"""
    subprocess.run(  # noqa: S603  固定参数、不经 shell、没有外部输入
        [secret_scan.GIT, *args],
        cwd=root,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=True,
    )


def make_repo(root: Path, ignore: str = "") -> None:
    git(root, "init", "--quiet")
    if ignore:
        (root / ".gitignore").write_text(ignore, encoding="utf-8")


@pytest.mark.parametrize(
    ("rule", "text"),
    [
        ("llm_api_key", joined("LLM_API_KEY=sk-", "9f2c8b41ad7e6035c1d2a7")),
        ("lantai_agent_token", joined("token=lt_a_", "Q3x9mT2vLp8ZkR4w")),
        ("lantai_executor_token", joined('x = "lt_x_', 'q8Zr4Tm2Wp7Ln5Xc"')),
        ("private_key", joined("-----BEGIN ", "OPENSSH PRIVATE KEY-----")),
        ("aws_access_key_id", joined("key: AKIA", "ABCDEFGHIJKLMNOP")),
        (
            "jwt",
            joined(
                "sid eyJhbGciOiJIUzI1NiJ9",
                ".eyJzdWIiOiIxMjM0NTY3ODkwIn0",
                ".dBjftJeZ4CVPmB92K27uhbUJU1p1r_wW1gFWFOEjXk",
            ),
        ),
        # 同一个 Bearer 头只报一条（形状规则合成一条正则跑，先命中的那条说了算）
        ("bearer_token", joined("Authorization: Bearer ", "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIx")),
        ("bearer_token", joined("Authorization: Bearer ", "abcdefghijklmnopqrstuvwxyz012345")),
        # 整行赋值：= 与 : 两种写法，值可带引号
        ("secret_assignment", joined("REF_VAULT_KEY=", VAULT_VALUE)),
        ("secret_assignment", joined("INTERNAL_LINK_KEY: ", SECRET_VALUE)),
        ("secret_assignment", joined("  api_key: ", SECRET_VALUE)),
        ("secret_assignment", joined('"REF_VAULT_KEY": "', VAULT_VALUE, '"')),
        # 常见的 ACCESS_KEY 后缀（AWS 的 secret access key 配对的正是它）
        ("secret_assignment", joined("AWS_SECRET_ACCESS_KEY=", "abcdefghijklmnop1234567890")),
        # 值后面跟行内注释，值仍然是凭据
        (
            "secret_assignment",
            joined("INTERNAL_LINK_KEY=", SECRET_VALUE, "  # 2026-11 轮换"),
        ),
        # JSON / dict 形态：键带引号，值带引号
        ("secret_assignment", joined('{"api_key": "', SECRET_VALUE, '"}')),
        ("secret_assignment", joined('{"INTERNAL_LINK_KEY": "', SECRET_VALUE, '"}')),
        ("secret_assignment", joined('{"REF_VAULT_KEY": "', VAULT_VALUE, '"}')),
        ("secret_assignment", joined('{"AWS_SECRET_ACCESS_KEY": "', SECRET_VALUE, '"}')),
        # 拆成两半写的密钥：显式 + 与隐式拼接都拼回整行再判
        ("lantai_agent_token", concatenated(joined("lt_a_"), "Q3x9mT2vLp8ZkR4w")),
        ("lantai_agent_token", implicitly_joined(joined("lt_a_"), "Q3x9mT2vLp8ZkR4w")),
        ("llm_api_key", concatenated(joined("sk-"), "9f2c8b41ad7e6035c1d2a7")),
    ],
)
def test_each_shape_is_caught(rule: str, text: str) -> None:
    found = {f.rule for f in scan_text(text)}
    assert rule in found, f"{rule} 没能抓住样本：{sorted(found)}"


@pytest.mark.parametrize(
    "text",
    [
        # 空值与占位符：.env.example 的正确写法
        "LLM_API_KEY=",
        "REF_VAULT_KEY=",
        "LANTAI_AGENT_TOKEN=",
        "LLM_API_KEY=<在澜台 / 服务商后台取值后填这里>",
        "INTERNAL_LINK_KEY=${LINK_KEY}",
        "GUARD_LLM_API_KEY=xxx",
        "TOKEN=***",
        # 代码里的属性链与函数调用：不是密钥
        "token = out.approval_token",
        "link_key = settings.internal_link_key",
        "token = check_executor_token(token)",
        'logger.info("auth %s", settings.llm_api_key)',
        # 类型注解不是赋值
        "api_key: SecretStr | None = None",
        # 已脱敏
        "token=lt_***",
        "Bearer <token>",
    ],
)
def test_placeholders_and_code_are_not_flagged(text: str) -> None:
    assert scan_text(text) == [], text


def test_registered_fixtures_are_not_flagged() -> None:
    """登记过的假令牌：不报。放过的是具体值，不是一个"看起来像测试"的类别。"""
    for value in sorted(secret_scan.FIXTURE_VALUES):
        assert scan_text(f'token = "{value}"') == [], value


@pytest.mark.parametrize(
    "value",
    [
        # 只是名字里带 test/dummy/example、没有登记：照样报。测试环境的凭据也能访问测试资源，
        # 名字像测试不是"安全"的证据（这正是不能按特征放过的原因）。
        joined("lt_a_", "dummy_token_1234567890"),
        joined("sk-test-", "abcdefghijklmnop0123"),
        joined("lt_x_", "example_executor_9876543210"),
    ],
)
def test_unregistered_fixture_looking_values_are_still_flagged(value: str) -> None:
    findings = scan_text(f'token = "{value}"')
    assert findings, f"{value} 只因为名字像测试就被放过了"


def test_a_real_looking_token_next_to_a_fixture_is_still_flagged() -> None:
    """白名单只放过具体值，不会把整类令牌一起放过。"""
    fixture = "lt_a_test_agent_token_0001"
    real = joined("lt_a_", "Q3x9mT2vLp8ZkR4w")
    findings = scan_text(f'a = "{fixture}"\nb = "{real}"')
    assert [f.line for f in findings] == [2]


def test_finding_never_repeats_the_secret() -> None:
    """报错本身不能把密钥抄一遍：文件名、行号、规则名之外只剩前 4 个字符。"""
    secret = joined("sk-", "9f2c8b41ad7e6035c1d2a7")
    findings = scan_text(f"LLM_API_KEY={secret}", "a.env")
    assert findings  # 同一行会同时命中 llm_api_key 与 env_secret_assignment，两条都要能报
    rendered = "\n".join(f.render() for f in findings)
    assert secret not in rendered
    assert secret[:8] not in rendered
    assert "a.env:1" in rendered and "llm_api_key" in rendered
    assert mask("abcdefghij") == "abcd…（10 字符）"


def test_repository_has_no_secrets() -> None:
    """这道门禁本身：仓库里不得出现真实形态的密钥（扫的是索引里的内容）。"""
    findings = scan_repo(ROOT)
    assert findings == [], "\n".join(f.render() for f in findings)


def test_env_example_never_carries_a_filled_value() -> None:
    """.env.example 是给人复制的模板：所有密钥项必须留空。"""
    filled = []
    for line in (ROOT / ".env.example").read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        name, _, value = stripped.partition("=")
        if name.strip().endswith(("KEY", "TOKEN", "SECRET", "PASSWORD")) and value.strip():
            filled.append(stripped)
    assert filled == [], filled


def test_gitignore_keeps_the_real_dotenv_out_of_the_repo() -> None:
    """本机 `.env` 不在扫描范围内，前提是它被 .gitignore 排除：这条守住那个前提。"""
    lines = {
        line.strip() for line in (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    }
    assert ".env" in lines


def test_force_added_dotenv_is_scanned(tmp_path: Path) -> None:
    """.gitignore 挡不住 `git add -f`：强行加进仓库的 .env 必须被扫到。"""
    make_repo(tmp_path, ignore=".env\n")
    leak = joined("LLM_API_KEY=sk-", "9f2c8b41ad7e6035c1d2a7")
    (tmp_path / ".env").write_text(leak, encoding="utf-8")
    assert scan_repo(tmp_path) == []  # 只是写在本机、没入库：不扫
    git(tmp_path, "add", "--force", ".env")
    assert [f.path for f in scan_repo(tmp_path)] == [".env", ".env"]


def test_staged_content_wins_over_a_clean_worktree(tmp_path: Path) -> None:
    """先 add 带密钥的文件、再把工作树改干净：提交里仍然是密钥，必须扫到。"""
    make_repo(tmp_path)
    path = tmp_path / "config.env"
    path.write_text(joined("LLM_API_KEY=sk-", "9f2c8b41ad7e6035c1d2a7"), encoding="utf-8")
    git(tmp_path, "add", "config.env")
    path.write_text("LLM_API_KEY=\n", encoding="utf-8")  # 工作树看起来没事
    assert [f.path for f in scan_repo(tmp_path)] == ["config.env", "config.env"]


def test_worktree_edits_are_scanned_before_staging(tmp_path: Path) -> None:
    """改完还没 `git add` 的文件也要扫：否则本地"改完跑一遍"会看不到刚写的密钥。"""
    make_repo(tmp_path)
    path = tmp_path / "config.env"
    path.write_text("LLM_API_KEY=\n", encoding="utf-8")
    git(tmp_path, "add", "config.env")
    path.write_text(joined("LLM_API_KEY=sk-", "9f2c8b41ad7e6035c1d2a7"), encoding="utf-8")
    assert [f.path for f in scan_repo(tmp_path)] == ["config.env", "config.env"]


def test_untracked_but_unignored_files_are_scanned(tmp_path: Path) -> None:
    """还没提交的新文件也要扫（它们在工作树里，还没有索引内容）。"""
    make_repo(tmp_path)
    nested = tmp_path / "src" / "pkg"
    nested.mkdir(parents=True)
    (nested / "leak.py").write_text(joined('KEY = "sk-', '9f2c8b41ad7e6035c1d2a7"'), "utf-8")
    (tmp_path / "clean.py").write_text("print('hi')", "utf-8")
    assert [f.path for f in scan_repo(tmp_path)] == ["src/pkg/leak.py"]


def test_gitignored_files_are_not_scanned(tmp_path: Path) -> None:
    """依赖目录、构建产物、本机数据：被 .gitignore 排除就不在仓库内容里。"""
    make_repo(tmp_path, ignore="node_modules/\nvar/\n")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "x.js").write_text(joined("sk-", "shouldbeskipped0000000000"))
    (tmp_path / "var").mkdir()
    (tmp_path / "var" / "audit.log").write_text(joined("lt_a_", "Q3x9mT2vLp8ZkR4w"))
    (tmp_path / "app.py").write_text("print('hi')", "utf-8")
    assert scan_repo(tmp_path) == []


def test_tracked_files_are_scanned_even_if_now_ignored(tmp_path: Path) -> None:
    """先入库、后来才写进 .gitignore 的文件仍属于仓库内容，照样扫。"""
    make_repo(tmp_path)
    leak = joined("LLM_API_KEY=sk-", "9f2c8b41ad7e6035c1d2a7")
    (tmp_path / "old.env").write_text(leak, encoding="utf-8")
    git(tmp_path, "add", "--force", "old.env")
    (tmp_path / ".gitignore").write_text("old.env\n", encoding="utf-8")
    assert [f.path for f in scan_repo(tmp_path)] == ["old.env", "old.env"]


def test_large_files_are_scanned_to_the_end(tmp_path: Path) -> None:
    """没有"文件太大就不扫"的上限：把密钥塞在大文件末尾同样要被抓到。"""
    make_repo(tmp_path)
    padding = "p" * 3_000_000  # 远大于任何按大小跳过的阈值
    (tmp_path / "big.txt").write_text(
        f"{padding}\n{joined('LLM_API_KEY=sk-', '9f2c8b41ad7e6035c1d2a7')}\n", encoding="utf-8"
    )
    assert [f.line for f in scan_repo(tmp_path)] == [2, 2]


def test_binary_files_are_still_scanned(tmp_path: Path) -> None:
    """把文件二进制化不是绕过办法：里面的 ASCII 内容照样参与匹配。"""
    make_repo(tmp_path)
    (tmp_path / "bin.dat").write_bytes(
        b"\x00\x01\x02" + joined("LLM_API_KEY=sk-", "9f2c8b41ad7e6035c1d2a7").encode() + b"\x00"
    )
    (tmp_path / "ok.txt").write_text("nothing here", encoding="utf-8")
    # 行首有二进制字节，整行赋值规则不成立，但 sk- 形状照样命中
    assert [f.path for f in scan_repo(tmp_path)] == ["bin.dat"]


def test_non_utf8_files_do_not_crash_the_scan(tmp_path: Path) -> None:
    """读不懂的字节替换掉继续扫，不中断、也不因此放过别的文件。"""
    make_repo(tmp_path)
    (tmp_path / "gbk.txt").write_bytes("账号=真实号码占位".encode("gbk"))
    (tmp_path / "leak.txt").write_text(joined("lt_a_", "Q3x9mT2vLp8ZkR4w"), encoding="utf-8")
    assert [f.path for f in scan_repo(tmp_path)] == ["leak.txt"]


def test_utf16_files_are_decoded_not_skipped(tmp_path: Path) -> None:
    """另存成 UTF-16 也是绕不过去的：带 BOM 就按 UTF-16 读。"""
    make_repo(tmp_path)
    (tmp_path / "wide.txt").write_text(
        joined("LLM_API_KEY=sk-", "9f2c8b41ad7e6035c1d2a7"), encoding="utf-16"
    )
    assert [f.path for f in scan_repo(tmp_path)] == ["wide.txt", "wide.txt"]


def test_unreadable_file_is_an_error_not_a_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """读不了就是"不知道"：报错，不能因为没读到就当它干净。"""
    make_repo(tmp_path)
    (tmp_path / "locked.txt").write_text("x", encoding="utf-8")

    def boom(raw: object, path: str) -> list[secret_scan.Finding]:
        raise PermissionError("拒绝访问")

    monkeypatch.setattr(secret_scan, "scan_stream", boom)
    with pytest.raises(RuntimeError, match="无法读取"):
        scan_repo(tmp_path)


def test_untracked_file_that_vanished_is_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """列出来之后被删掉的未追踪文件没有内容可扫，不该因此报错。"""
    make_repo(tmp_path)

    def paths(root: Path = secret_scan.ROOT) -> tuple[list[str], list[str], list[str]]:
        return [], [], ["gone.txt"]

    monkeypatch.setattr(secret_scan, "repo_paths", paths)
    assert scan_repo(tmp_path) == []


def test_missing_git_is_an_error_not_a_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    """算不出扫描范围时必须报错：静默通过等于把门禁关掉。"""
    monkeypatch.setattr(secret_scan, "GIT", "git-does-not-exist-a04f")
    with pytest.raises(RuntimeError, match="需要 git"):
        scan_repo(ROOT)


def test_a_directory_that_is_not_a_repository_is_an_error(tmp_path: Path) -> None:
    (tmp_path / "x.txt").write_text("hello", encoding="utf-8")
    with pytest.raises(RuntimeError, match="ls-files"):
        scan_repo(tmp_path)


def test_cli_exit_codes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(secret_scan, "scan_repo", lambda root=ROOT: [])
    assert secret_scan.main() == 0
    assert "没有发现" in capsys.readouterr().out

    leak = secret_scan.Finding("llm_api_key", "a.env", 3, "sk-9…（27 字符）")
    monkeypatch.setattr(secret_scan, "scan_repo", lambda root=ROOT: [leak])
    assert secret_scan.main() == 1
    out = capsys.readouterr().out
    assert "a.env:3" in out and "FIXTURE_VALUES" in out
