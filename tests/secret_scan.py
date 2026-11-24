"""仓库密钥扫描：真实形态的令牌与密钥不得进入仓库。

**扫的是"将要提交的内容"**：已追踪的路径读 git 索引里的 blob（不是工作树），未追踪的新文件读
工作树。只看工作树会漏掉最常见的一种意外——先 `git add` 一个带密钥的文件、再把工作树改回干净值，
`git status` 看着没事，提交里却带着密钥。反过来只看索引也不行：本地刚改完还没 `git add` 的文件
就会看不见，所以工作树里"改过但没进索引"的文件也会再扫一遍。

**扫描范围由 git 决定**：索引里的路径 + 尚未被 `.gitignore` 排除的新文件。这件事只有 git
分得清——开发者本机的 `.env` 被 `.gitignore` 排除，所以不在范围内；而一旦有人 `git add -f`
把它强行加进仓库，它就成了已追踪文件，照样会被扫到（`actions/checkout` 也会把它检出到
CI 的工作区）。按路径写死的白名单做不到这一点。

**假令牌只认精确值**：`tests/` 里成批写着故意用的假令牌，这些值逐条登记在 `FIXTURE_VALUES`。
不按"名字里带 test/fake"之类的特征放过——测试环境的凭据同样能访问测试资源，`sk-test-…`
这种写法并不能证明它安全，靠它放行等于给扫描器留了后门。

**每个文件都扫，不打折扣**：逐行流式读取，所以没有"文件太大就不扫"的上限；解码用
`errors="replace"`，所以二进制文件与非 UTF-8 文件里的 ASCII 内容同样参与匹配（把密钥藏在
一个二进制文件里不是绕过办法），带 BOM 的 UTF-16 按 UTF-16 读；真读不了（权限、IO 错误）
就报错，绝不当作"没问题"——把"没读到"当成"干净"是这个门禁最容易犯、也最致命的错。

**跨字面量的拼接也算**：`token = "lt_a_" + "Q3x…"` 与 `token = "lt_a_" "Q3x…"` 都会先拼回
一整行再匹配。彻底的做法是走 Python AST，收益有限：这里覆盖的是"顺手拆一半"这种常见写法
（也覆盖了这种写法被当成绕过手段时的情况），用变量名或函数调用绕的属于刻意伪装的范畴，
不是本门禁要解决的问题。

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
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

ROOT = Path(__file__).resolve().parents[1]
GIT = "git"


@dataclass(frozen=True)
class Rule:
    """一条按形状识别的规则。`hint` 是命中时告诉人"这是什么、该怎么处理"。"""

    name: str
    pattern: re.Pattern[str]
    hint: str


# 配置项名字的"密钥后缀"。两个赋值规则的判定口径必须一致，否则换一种写法就漏了：
# `AWS_SECRET_ACCESS_KEY` 不是 `API_KEY`，`{"INTERNAL_LINK_KEY": …}` 也不是 `SECRET`/`TOKEN`。
# 长的写在前面（正则分支按顺序匹配）。
_SECRET_NAME = (
    r"(?:API_KEY|ACCESS_KEY|SECRET_KEY|CLIENT_SECRET|PRIVATE_KEY|LINK_KEY|VAULT_KEY"
    r"|SECRET|TOKEN|PASSWORD)"
)
# 占位符与脱敏写法不算
_PLACEHOLDER = r"(?!(?:<|\$\{?|\*{3}|xxx|redact|placeholder|none|null|empty|changeme|your))"

# 赋值形态：`.env` 的 `KEY=value`、YAML 的 `KEY: value`、JSON/dict 的 `"KEY": "value"`、
# 代码里的 `api_key = "value"` 都是同一条规则。值后面允许行内注释与 JSON 的收尾字符。
# 名字部分用有界量词：超长行（评测记录单行可达 1 MB）上无界量词会退化成回溯灾难。
_ASSIGNMENT = re.compile(
    r"(?i)(?<![\w.])[\"']?[\w.-]{0,64}"
    + _SECRET_NAME
    + r"[\w.-]{0,64}[\"']?\s*[=:]\s*[\"']?"
    + _PLACEHOLDER
    + r"([A-Za-z0-9_+/=-]{16,})(?=[\"'\s,;}\]#]|$)"
)

# 只在这几个名字附近去找赋值：行很长时先定位名字，再在小窗口里判，避免整行跑嵌套正则。
_NAME_HINTS = re.compile(
    r"(?i)api_key|access_key|secret_key|client_secret|private_key|link_key|vault_key"
    r"|secret|token|password"
)
_WINDOW_BEFORE = 64
_WINDOW_AFTER = 256

SHAPE_RULES: tuple[Rule, ...] = (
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
        "云厂商访问密钥 ID：不入库（配对的 secret access key 由赋值规则抓）",
    ),
    Rule(
        "jwt",
        re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),
        "JWT 形态的密钥或会话令牌（部分服务商直接拿 JWT 当 API 密钥）",
    ),
)

# 赋值（.env / YAML / JSON / dict / 代码字面量）。**一条规则覆盖所有写法**，口径不可能分叉：
# 名字可带引号（`"api_key"`），分隔符可以是 `=` 或 `:`，值可带引号，值后面允许跟 `# 注释`
# 与 JSON 的 `,` `}` `]` 等边界；名字部分有界，超长行上不会退化成回溯灾难。
ASSIGNMENT_RULE = Rule(
    "secret_assignment",
    _ASSIGNMENT,
    "配置项被填了真实值：仓库里只留空值或占位符（真值放本地 .env）",
)

RULES: tuple[Rule, ...] = (*SHAPE_RULES, ASSIGNMENT_RULE)

# 七条形状规则合成一条正则：每条都带字面前缀（lt_a_ / sk- / Bearer / -----BEGIN / AKIA / eyJ），
# 合起来扫一遍，等价于各扫一遍但只付一次字节遍历的代价。命中后用组名取回是哪条规则。
_SHAPE_COMBINED = re.compile(
    "|".join(f"(?P<{rule.name}>{rule.pattern.pattern})" for rule in SHAPE_RULES)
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
        "test-client-secret-0123456789abcdefgh",  # tests/fake_lantai.py：一键授权客户端密钥
    }
)

# 相邻字符串字面量的拼法：`"a" + "b"` 与 `"a" "b"`（含链式 `"a" + "b" + "c"`）。
# 一条正则同时认带 + 和不带 + 的写法：把中间的引号连同 + 一起去掉就是拼回去的样子。
_QUOTED_BREAK = re.compile(r"""(["'])\s*\+?\s*(["'])""")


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


def _variants(line: str) -> list[str]:
    """原行 + 把相邻字面量拼回去的行：拆成两半写不构成绕过。

    绝大多数行没有这种拼法（一次 search 就够了），只有真的拼了才复制一行出来。
    """
    if not _QUOTED_BREAK.search(line):
        return [line]
    collapsed = _QUOTED_BREAK.sub("", line)
    return [line] if collapsed == line else [line, collapsed]


def _name_windows(line: str) -> Iterator[str]:
    """以"像密钥的名字"为中心开小窗。

    行可以很长（评测记录的单行有 1 MB），整行跑带量词的赋值规则会慢几个数量级；
    先定位名字再在窗口中判，开销与行的长度无关。窗口里连分隔符都没有就没必要跑正则。
    """
    for hint in _NAME_HINTS.finditer(line):
        start = max(0, hint.start() - _WINDOW_BEFORE)
        window = line[start : hint.end() + _WINDOW_AFTER]
        if "=" in window or ":" in window:
            yield window


def scan_line(line: str, path: str, lineno: int) -> list[Finding]:
    findings: dict[tuple[str, str], Finding] = {}
    for variant in _variants(line):
        # 形状规则合成一条正则跑一遍：分七条扫同一行只是把同样的字节数乘七。
        for match in _SHAPE_COMBINED.finditer(variant):
            name = match.lastgroup or ""
            value = match.group(0)
            if not name or _is_fixture(value):
                continue
            finding = Finding(name, path, lineno, mask(value))
            findings.setdefault((name, value), finding)
    # 赋值规则只在原行的小窗里找：拆字面量是写密钥时才会出现的写法，配置项不会有这个问题。
    for window in _name_windows(line):
        for match in ASSIGNMENT_RULE.pattern.finditer(window):
            value = match.group(1)
            if _is_fixture(value):
                continue
            finding = Finding(ASSIGNMENT_RULE.name, path, lineno, mask(value))
            findings.setdefault((ASSIGNMENT_RULE.name, value), finding)
    return list(findings.values())


def scan_text(text: str, path: str = "<text>") -> list[Finding]:
    findings: list[Finding] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        findings.extend(scan_line(line, path, lineno))
    return findings


def scan_stream(raw: BinaryIO, path: str) -> list[Finding]:
    """按行扫描一个二进制流：不整块读进内存，也就不存在"太大所以不扫"。

    解码用 `errors="replace"`：读不懂的字节变成替换字符，其中的 ASCII 部分照常参与匹配。
    带 BOM 的 UTF-16 按 UTF-16 读（编辑器"另存为"很容易得到这种文件，不认等于留一条绕过路）。
    """
    head = raw.read(2)
    raw.seek(0)
    encoding = "utf-16" if head in (b"\xff\xfe", b"\xfe\xff") else "utf-8"
    findings: list[Finding] = []
    text = io.TextIOWrapper(raw, encoding=encoding, errors="replace", newline="")
    try:
        for lineno, line in enumerate(text, start=1):
            findings.extend(scan_line(line.rstrip("\r\n"), path, lineno))
    finally:
        text.detach()  # 底层流归调用方关闭
    return findings


def scan_bytes(data: bytes, path: str) -> list[Finding]:
    return scan_stream(io.BytesIO(data), path)


@contextmanager
def _git_output(root: Path, args: list[str], *, stdin: Path | None = None) -> Iterator[Path]:
    """跑一条 git 命令，stdout 落到临时文件：不经过管道，任何环境下都能跑。

    产出 stdout 文件的路径，生命周期就是这个上下文。
    """
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "stdout"
        fh_in = stdin.open("rb") if stdin is not None else subprocess.DEVNULL
        try:
            with out.open("wb") as fh_out:
                proc = subprocess.run(  # noqa: S603  固定参数、不经 shell、没有外部输入
                    [GIT, *args],
                    cwd=root,
                    stdin=fh_in,
                    stdout=fh_out,
                    stderr=subprocess.DEVNULL,
                )
        except OSError as e:
            raise RuntimeError(
                f"密钥扫描需要 git（找不到 {GIT}）：扫描范围由 git 决定，请确认在仓库目录里运行"
            ) from e
        finally:
            if stdin is not None:
                fh_in.close()
        if proc.returncode != 0:
            raise RuntimeError(
                f"`{GIT} {' '.join(args)}` 失败（退出码 {proc.returncode}）："
                f"{root} 可能不是 git 仓库，扫描范围无法确定"
            )
        yield out


def _split_z(data: bytes) -> list[str]:
    names = data.decode("utf-8", "surrogateescape").split("\0")
    return sorted(name for name in names if name)


def _ls_files(root: Path, *args: str) -> list[str]:
    with _git_output(root, ["ls-files", "-z", *args]) as out:
        return _split_z(out.read_bytes())


def repo_paths(root: Path = ROOT) -> tuple[list[str], list[str], list[str]]:
    """（索引里的路径, 索引之外还改过的工作树文件, 未被忽略的新文件）。

    取不到清单就报错，不当作"没问题"。
    """
    return (
        _ls_files(root, "--cached"),
        _ls_files(root, "--modified", "--exclude-standard"),
        _ls_files(root, "--others", "--exclude-standard"),
    )


def index_blobs(root: Path, paths: list[str]) -> Iterator[tuple[str, bytes]]:
    """逐份产出索引里的内容（`git cat-file --batch`）：提交看到的就是它。"""
    if not paths:
        return
    with tempfile.TemporaryDirectory() as tmp:
        ask = Path(tmp) / "ask"
        ask.write_text("".join(f":{p}\n" for p in paths), encoding="utf-8", newline="\n")
        with _git_output(root, ["cat-file", "--batch"], stdin=ask) as out, out.open("rb") as fh:
            for rel in paths:
                header = fh.readline().split()
                if len(header) != 3:
                    raise RuntimeError(f"读不出 {rel} 的索引内容：{b' '.join(header)!r}")
                data = fh.read(int(header[2]))
                fh.read(1)  # 每条记录后面跟一个换行
                yield rel, data


def scan_repo(root: Path = ROOT) -> list[Finding]:
    tracked, modified, untracked = repo_paths(root)
    findings: dict[tuple[str, str, int, str], Finding] = {}

    def add(items: list[Finding]) -> None:
        for item in items:
            findings.setdefault((item.rule, item.path, item.line, item.masked), item)

    # 索引里的内容：提交之后仓库里有的就是它
    for rel, data in index_blobs(root, tracked):
        add(scan_bytes(data, rel))
    # 工作树里还没进索引的内容：改过但没 add 的文件、以及新文件。
    # 少扫这一段，本地"改完就跑一遍"会看不到刚写的密钥（CI 里索引与工作树一致，看不出来）。
    for rel in dict.fromkeys([*modified, *untracked]):
        try:
            with (root / rel).open("rb") as fh:
                add(scan_stream(fh, rel))
        except FileNotFoundError:
            continue  # 列出来之后被删了，没有内容可扫
        except OSError as e:
            # 读不了就是"不知道"，不能当成"没问题"：报错让人来看
            raise RuntimeError(f"无法读取 {rel}：{e}") from e
    return list(findings.values())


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
