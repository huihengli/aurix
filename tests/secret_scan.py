"""仓库密钥扫描：真实形态的令牌与密钥不得进入仓库。

为什么不用 gitleaks / trufflehog：它们靠熵值判断，而本仓库 `tests/` 里成批写着故意用的
假令牌（`lt_a_test_agent_token_0001` 之类），跑起来要么满屏误报、要么在 CI 里再维护一份
baseline 和一长串白名单；两者都要在流水线里多下一个二进制、多一层网络依赖。这里改按
"形状"判断（澜台令牌前缀、OpenAI 兼容 `sk-`、Bearer、PEM、AWS、JWT、密钥赋值），配上
一份**显式登记的假令牌清单**——新增假令牌必须来这里登记，登记这个动作本身就是
"我确认这不是真密钥"，比白名单正则更难蒙混过去。

同时守住 `.env`：真实密钥只放在本地 `.env`（`.gitignore` 已排除，CI 的干净检出里不存在），
仓库里的 `.env.example` 每一项都必须留空或写占位符。

用法（CI 的 `secrets` job 直接跑这一条，不需要装任何依赖）：

    python tests/secret_scan.py

同样的扫描由 `tests/test_secret_scan.py` 在 pytest 里再跑一遍，并附带规则自身的正反例。
"""

from __future__ import annotations

import re
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class Rule:
    """一条按形状识别的规则。`hint` 是命中时告诉人"这是什么、该怎么处理"。"""

    name: str
    pattern: re.Pattern[str]
    hint: str


RULES: tuple[Rule, ...] = (
    Rule(
        "lantai_agent_token",
        re.compile(r"\blt_a_[A-Za-z0-9_-]{16,}"),
        "澜台 Agent 令牌（lt_a_）：只填本地 .env，不写进代码与文档",
    ),
    Rule(
        "lantai_executor_token",
        re.compile(r"\blt_x_[A-Za-z0-9_-]{16,}"),
        "澜台执行器令牌（lt_x_）：只经授权接入页交付，任何文件里都不该出现",
    ),
    Rule(
        "llm_api_key",
        re.compile(r"\bsk-[A-Za-z0-9_-]{20,}"),
        "大模型 API 密钥（sk-）：只填本地 .env 的 LLM_API_KEY / GUARD_LLM_API_KEY",
    ),
    Rule(
        "bearer_token",
        re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{24,}"),
        "Bearer 头里的真实令牌：文档里写占位符（Bearer <token>），代码里从配置取",
    ),
    Rule(
        "private_key",
        re.compile(r"-----BEGIN (?:[A-Z]+ )*PRIVATE KEY-----"),
        "私钥文件内容：不入库，运行时生成或放在 .env 之外的本地路径",
    ),
    Rule(
        "aws_access_key_id",
        re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
        "云厂商访问密钥：不入库",
    ),
    Rule(
        "jwt",
        re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),
        "JWT 形态的密钥或会话令牌（部分服务商直接拿 JWT 当 API 密钥）",
    ),
    # 配置项被填了真值。分两种写法：`.env` / YAML 那种整行赋值，和代码/JSON 里的字符串字面量。
    # 都要求名字末尾是"像密钥"的词，值至少 16 个字符，占位符（<...>、${...}、***、xxx）不算。
    # 整行赋值那条不接受带点的值：`token = out.approval_token` 这种属性链是代码，不是密钥
    # （JWT 那种带点的值由 jwt 规则单独管）。
    Rule(
        "env_secret_assignment",
        re.compile(
            r"(?im)^\s*(?:export\s+)?[A-Za-z0-9_]*(?:API_KEY|SECRET|TOKEN|LINK_KEY|VAULT_KEY|PASSWORD)"
            r"\s*(?:=|:)\s*[\"']?"
            r"(?!(?:<|\$\{?|\*{3}|xxx|redact|placeholder|none|null|empty|changeme|your))"
            r"([A-Za-z0-9_+/=-]{16,})[\"']?\s*$"
        ),
        "配置项被填了真实值：仓库里只留空值或占位符（真值放本地 .env）",
    ),
    Rule(
        "quoted_secret_assignment",
        re.compile(
            r"(?i)\b[\w.]*(?:api_key|secret|token|password)[\w.]*\s*[=:]\s*"
            r"[\"']([^\"'\s]{16,})[\"']"
        ),
        "代码或测试数据里写死了密钥：改成从配置读，或登记为测试假值",
    ),
)

# 假令牌清单：`tests/` 与文档里**故意**使用的固定值。新增假令牌要在这里登记一行，
# 否则扫描会失败——这正是想要的效果（也让评审一眼看清哪些是真、哪些是假）。
FIXTURE_VALUES: frozenset[str] = frozenset(
    {
        "lt_a_test_agent_token_0001",  # tests/fake_lantai.py：假澜台签发的 Agent 令牌
        "lt_x_test_executor_token_0001",  # tests/fake_lantai.py：假澜台签发的执行器令牌
        "lt_a_test_token_abcdef",  # tests/test_bank_client.py
        "lt_x_secret_exec_token",  # tests/test_bank_client.py：验证报错不回显令牌
        "lt_a_agent_token",  # tests/test_executor_units.py
        "lt_a_first_token",  # tests/test_user_guard.py
        "lt_a_second_token",  # tests/test_user_guard.py
        "secret-approval-token",  # tests/test_s5_persistence.py：验证快照会丢掉密钥
    }
)

# 兜底：值里带独立的 test / fake / dummy / example / placeholder 词，一眼是假货
# （真密钥是随机串，不会拼出这些词；要求用 - 或 _ 分隔，进一步压掉巧合）。
FIXTURE_MARKER = re.compile(
    r"(?:^|[-_])(?:test|fake|dummy|example|placeholder|should[-_]not)(?:[-_]|$)", re.IGNORECASE
)

# 不扫的目录：构建产物、依赖、缓存、本地工具目录与运行时数据（都在 .gitignore 里）。
SKIP_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".venv",
        ".claude",
        ".agents",
        ".mimocode",
        "node_modules",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        "var",
        "dist",
        "static",  # 前端构建产物（src/aurix_agent/runtime/static 与 src/aurix_executor/static）
    }
)

# 不扫的相对路径：本地真实密钥文件（.gitignore 已排除）、宣传素材目录（不入库）
SKIP_PATHS: frozenset[str] = frozenset({".env", "docs/宣传"})

MAX_BYTES = 2_000_000


@dataclass(frozen=True)
class Finding:
    rule: str
    path: str
    line: int
    masked: str

    def render(self) -> str:
        return f"{self.path}:{self.line} [{self.rule}] {self.masked}"


def mask(value: str) -> str:
    """命中内容只露前 4 个字符：报错信息本身也不能把密钥抄一遍。"""
    return f"{value[:4]}…（{len(value)} 字符）"


def _is_fixture(value: str) -> bool:
    return value in FIXTURE_VALUES or bool(FIXTURE_MARKER.search(value))


def scan_text(text: str, path: str = "<text>") -> list[Finding]:
    findings: list[Finding] = []
    for rule in RULES:
        for lineno, line in enumerate(text.splitlines(), start=1):
            for match in rule.pattern.finditer(line):
                # 有捕获组时只看组 1（信的值本身），否则看整段匹配
                value = match.group(1) if rule.pattern.groups else match.group(0)
                if _is_fixture(value):
                    continue
                findings.append(Finding(rule.name, path, lineno, mask(value)))
    return findings


def iter_files(root: Path = ROOT) -> Iterator[Path]:
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        if any(rel == skipped or rel.startswith(f"{skipped}/") for skipped in SKIP_PATHS) or any(part in SKIP_DIRS for part in path.relative_to(root).parts):
            continue
        yield path


def _read_text(path: Path) -> str | None:
    """只返回能当文本读的内容；二进制、超大文件返回 None。"""
    try:
        if path.stat().st_size > MAX_BYTES:
            return None
        raw = path.read_bytes()
    except OSError:
        return None
    if b"\x00" in raw:
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def scan_repo(root: Path = ROOT) -> list[Finding]:
    findings: list[Finding] = []
    for path in iter_files(root):
        text = _read_text(path)
        if text is None:
            continue
        findings.extend(scan_text(text, path.relative_to(root).as_posix()))
    return findings


def main() -> int:
    findings = scan_repo()
    if not findings:
        print("没有发现真实形态的令牌或密钥。")
        return 0
    print(f"发现 {len(findings)} 处疑似密钥（内容已隐藏）：")
    for finding in findings:
        print(f"  {finding.render()}")
    print(
        "\n处理方式：真密钥挪到本地 .env（并考虑轮换）；"
        "确实是测试用的假值，登记进 tests/secret_scan.py 的 FIXTURE_VALUES。"
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
