"""密钥扫描这道门禁自己的测试：规则要抓得住真密钥，也不能把仓库现有的内容判成密钥。

正例里的样本一律拆成两段再拼起来：否则这些字面量本身就会被扫描器抓走，测试文件反而成了
仓库里唯一泄露密钥的地方。
"""

from __future__ import annotations

from pathlib import Path

import pytest

import secret_scan
from secret_scan import mask, scan_repo, scan_text

ROOT = Path(__file__).resolve().parents[1]


def joined(*parts: str) -> str:
    return "".join(parts)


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
                "Bearer eyJhbGciOiJIUzI1NiJ9",
                ".eyJzdWIiOiIxMjM0NTY3ODkwIn0",
                ".dBjftJeZ4CVPmB92K27uhbUJU1p1r_wW1gFWFOEjXk",
            ),
        ),
        ("bearer_token", joined("Authorization: Bearer ", "abcdefghijklmnopqrstuvwxyz012345")),
        ("env_secret_assignment", joined("REF_VAULT_KEY=", "u7nQ2r0YbT1sJm5KlC8xWv3HfG6dA9eZpQ==")),
        (
            "quoted_secret_assignment",
            joined('api_key = "', "8f2b41ad7e6035c1d2b9a8f7e6d5c4b3", '"'),
        ),
    ],
)
def test_each_rule_catches_its_shape(rule: str, text: str) -> None:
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
        # 已脱敏
        "token=lt_***",
        "Bearer <token>",
    ],
)
def test_placeholders_and_code_are_not_flagged(text: str) -> None:
    assert scan_text(text) == [], text


def test_registered_fixtures_are_not_flagged() -> None:
    """假令牌清单里的值、以及名字里带 test/fake 的令牌：不报。"""
    for value in sorted(secret_scan.FIXTURE_VALUES):
        assert scan_text(f'token = "{value}"') == [], value
    assert scan_text('AGENT_TOKEN = "lt_a_dummy_token_1234567890"') == []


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
    """这道门禁本身：仓库里不得出现真实形态的密钥。"""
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
    """扫描按路径跳过本地 .env，所以这里守住那个前提：它必须被 .gitignore 排除。"""
    lines = {
        line.strip() for line in (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    }
    assert ".env" in lines


def test_binary_and_non_utf8_files_are_skipped(tmp_path: Path) -> None:
    (tmp_path / "bin.dat").write_bytes(b"\x00\x01sk-" + b"9f2c8b41ad7e6035c1d2a7")
    (tmp_path / "gbk.txt").write_bytes("账号=lt_a_真实令牌占位".encode("gbk"))
    (tmp_path / "ok.txt").write_text("nothing here", encoding="utf-8")
    assert scan_repo(tmp_path) == []


def test_oversized_files_are_skipped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(secret_scan, "MAX_BYTES", 8)
    (tmp_path / "big.txt").write_text(joined("LLM_API_KEY=sk-", "9f2c8b41ad7e6035c1d2a7"))
    assert scan_repo(tmp_path) == []


def test_scan_walks_into_subdirectories_and_reports_relative_paths(tmp_path: Path) -> None:
    nested = tmp_path / "src" / "pkg"
    nested.mkdir(parents=True)
    (nested / "leak.py").write_text(joined('KEY = "sk-', '9f2c8b41ad7e6035c1d2a7"'), "utf-8")
    (tmp_path / "node_modules").mkdir()
    skipped = joined("sk-", "shouldbeskipped0000000000")
    (tmp_path / "node_modules" / "x.js").write_text(skipped, "utf-8")
    findings = scan_repo(tmp_path)
    assert [f.path for f in findings] == ["src/pkg/leak.py"]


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
