"""仓库密钥扫描：真实形态的令牌与密钥不得进入仓库。

**扫描范围由 git 决定**：已追踪的文件 + 尚未被 `.gitignore` 排除的新文件。这件事只有 git
分得清——开发者本机的 `.env` 被 `.gitignore` 排除，所以不在范围内；而一旦有人 `git add -f`
把它强行加进仓库，它就成了已追踪文件，照样会被扫到（`actions/checkout` 也会把它检出到
CI 的工作区）。按路径写死的白名单做不到这一点。

**每个文件都扫，不打折扣**：逐行流式读取，所以没有"文件太大就不扫"的上限；解码用
`errors="replace"`，所以二进制文件与非 UTF-8 文件里的 ASCII 内容同样参与匹配（把密钥藏在
一个二进制文件里不是绕过办法）；真读不了（权限、IO 错误）就报错，绝不当作"没问题"——
把"没读到"当成"干净"是这个门禁最容易犯、也最致命的错。

**假令牌只认精确值**：`tests/` 里成批写着故意用的假令牌，这些值逐条登记在 `FIXTURE_VALUES`。
不按"名字里带 test/fake"之类的特征放过——测试环境的凭据同样能访问测试资源，`sk-test-…`
这种写法并不能证明它安全，靠它放行等于给扫描器留了后门。

为什么不用 gitleaks / trufflehog：它们靠熵值判断，对上面这批假令牌只能靠 CI 里维护一份
baseline 和一长串白名单；两者都要在流水线里多下一个二进制。这里按形状判断（澜台令牌前缀、
OpenAI 兼容 `sk-`、Bearer、PEM、AWS、JWT、密钥赋值），配上显式登记的假令牌清单。

用法（CI 的 `secrets` job 直接跑这一条，不需要装任何依赖）：

    python tests/secret_scan.py

同样的扫描由 `tests/test_secret_scan.py` 在 pytest 里再跑一遍，并附带规则自身的正反例。
"""

from __future__ import annotations

import io
import re
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GIT = "git"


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
            # `=` 是 .env 的写法，`:` 是 YAML 的写法（`INTERNAL_LINK_KEY: 8f2b…` 这种没有引号，
            # quoted_secret_assignment 管不到，所以这里也要认）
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

# 假令牌清单：`tests/` 与入库的评测记录里**故意**使用的固定值。只认精确值，不给正则开口子
# ——新增假令牌要在这里登记一行，登记这个动作本身就是"我确认这不是真密钥"。
FIXTURE_VALUES: frozenset[str] = frozenset(
    {
        "lt_a_test_agent_token_0001",  # tests/fake_lantai.py：假澜台签发的 Agent 令牌
        "lt_x_test_executor_token_0001",  # tests/fake_lantai.py：假澜台签发的执行器令牌
        "lt_a_test_token_abcdef",  # tests/test_bank_client.py
        "lt_x_secret_exec_token",  # tests/test_bank_client.py：验证报错不回显令牌
        "lt_a_should_not_leak",  # tests/test_analysis_sandbox.py：验证沙箱不带环境变量
        "lt_a_agent_token",  # tests/test_executor_units.py
        "lt_a_first_token",  # tests/test_user_guard.py
        "lt_a_second_token",  # tests/test_user_guard.py
        "secret-approval-token",  # tests/test_s5_persistence.py：验证快照会丢掉密钥
        "sk-test-0123456789abcdef",  # tests/test_llm_openai_compat.py
        "test-internal-link-key-0123456789abcdef",  # tests/executor_harness.py
    }
)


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
    return value in FIXTURE_VALUES


def scan_line(line: str, path: str, lineno: int) -> list[Finding]:
    findings: list[Finding] = []
    for rule in RULES:
        for match in rule.pattern.finditer(line):
            # 有捕获组时只看组 1（信的值本身），否则看整段匹配
            value = match.group(1) if rule.pattern.groups else match.group(0)
            if _is_fixture(value):
                continue
            findings.append(Finding(rule.name, path, lineno, mask(value)))
    return findings


def scan_text(text: str, path: str = "<text>") -> list[Finding]:
    findings: list[Finding] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        findings.extend(scan_line(line, path, lineno))
    return findings


def repo_files(root: Path = ROOT) -> list[str]:
    """仓库内容：已追踪的文件 + 未被 `.gitignore` 排除的新文件（相对路径，按名字排序）。

    取不到清单就报错而不是当作"没问题"：扫描范围算不出来时静默通过，等于把门禁关掉。
    """
    with tempfile.TemporaryDirectory() as tmp:
        sink = Path(tmp) / "files.z"
        try:
            # 子进程的 stdout 直接写成文件：不经过管道，任何环境下都能跑
            with sink.open("wb") as fh:
                proc = subprocess.run(  # noqa: S603  固定参数、不经 shell、没有外部输入
                    [GIT, "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                    cwd=root,
                    stdout=fh,
                    stderr=subprocess.DEVNULL,
                )
        except OSError as e:
            raise RuntimeError(
                f"密钥扫描需要 git（找不到 {GIT}）：扫描范围由 git 决定，"
                "请确认在仓库目录里运行、且 git 可用"
            ) from e
        if proc.returncode != 0:
            raise RuntimeError(
                f"`{GIT} ls-files` 失败（退出码 {proc.returncode}）："
                f"{root} 可能不是 git 仓库，扫描范围无法确定"
            )
        data = sink.read_bytes()
    return sorted(name for name in data.decode("utf-8", "surrogateescape").split("\0") if name)


def iter_lines(path: Path) -> Iterator[tuple[int, str]]:
    """逐行产出（行号，行文本）：大文件不整块读进内存，也就没有"太大所以不扫"这回事。

    解码用 `errors="replace"`：读不懂的字节变成替换字符，其中的 ASCII 部分照常参与匹配。
    二进制文件一样扫——为了藏一个密钥顺手把文件二进制化，不该成为绕过门禁的办法。
    带 BOM 的 UTF-16 按 UTF-16 读（编辑器"另存为"很容易得到这种文件，不认等于留一条绕过路）。
    """
    with path.open("rb") as fh:
        head = fh.read(2)
        fh.seek(0)
        encoding = "utf-16" if head in (b"\xff\xfe", b"\xfe\xff") else "utf-8"
        text = io.TextIOWrapper(fh, encoding=encoding, errors="replace")
        for lineno, line in enumerate(text, start=1):
            yield lineno, line.rstrip("\r\n")


def iter_files(root: Path = ROOT) -> Iterator[tuple[str, Path]]:
    for rel in repo_files(root):
        yield rel, root / rel


def scan_repo(root: Path = ROOT) -> list[Finding]:
    findings: list[Finding] = []
    for rel, path in iter_files(root):
        try:
            for lineno, line in iter_lines(path):
                findings.extend(scan_line(line, rel, lineno))
        except FileNotFoundError:
            continue  # 索引里有、工作树里已删除：没有内容可扫
        except OSError as e:
            # 读不了就是"不知道"，不能当成"没问题"：报错让人来看
            raise RuntimeError(f"无法读取 {rel}：{e}") from e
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
