<#
.SYNOPSIS
    Aurix 全量评测：本地检查 → 主评测（S5a 41 条 + 账单 10 条）→ 辅助模型评测（注入分类与回复校验）。

.DESCRIPTION
    候选模型的名字对应 .env 里的一组 EVAL_<名字>_*（见 .env.example）；env 表示直接用 LLM_*。
    每一步都会先跑理想模型（fake / golden）作为基线：理想模型不满分，说明用例或评分本身有问题，
    后面真实模型的结果就不可信。

    报告写在 var/evals/<时间戳>/summary.md（主评测）与 var/evals/guard-<时间戳>/summary.md
    （辅助模型评测）；结束时把两份报告的路径打印出来。改了确定性代码、想不花钱复核某次结果时：
        .venv/Scripts/python -m evals.replay var/evals/<时间戳>/results.jsonl --issues

    参考花费（S6 实测，每条用例 × 每次重复）：KIMI、千问 约 0.45 元，DeepSeek 约 0.04 元。
    默认三个模型 × 51 条 × 3 次 约 140 元、耗时约 1 小时；先用 -Repeat 1 或 -Cases "L*" 试跑。

.EXAMPLE
    ./scripts/run_full_evals.ps1
.EXAMPLE
    ./scripts/run_full_evals.ps1 -Candidates "DS" -Repeat 1 -SkipGuard
.EXAMPLE
    ./scripts/run_full_evals.ps1 -Cases "L*,B*" -SkipChecks
#>
param(
    # 主评测的候选模型，逗号分隔（对应 EVAL_<名字>_*）
    [string]$Candidates = "QWEN,DS,KIMI",
    # 辅助模型评测的候选（注入分类与回复校验），逗号分隔
    [string]$GuardCandidates = "DS",
    # 每条用例重复次数（看稳定性）
    [int]$Repeat = 3,
    # 主评测的用例编号，可用通配符（如 "L*,B*"）
    [string]$Cases = "*",
    # 同时跑几条用例
    [int]$Concurrency = 4,
    # 跳过本地检查（pytest、ruff、mypy）
    [switch]$SkipChecks,
    # 跳过辅助模型评测
    [switch]$SkipGuard
)

$ErrorActionPreference = "Stop"
Set-Location (Split-Path -Parent $PSScriptRoot)
$py = Join-Path "." ".venv/Scripts/python.exe"
if (-not (Test-Path $py)) { throw "找不到 $py：先按 AGENTS.md 建好 .venv" }
if (-not (Test-Path ".env")) { throw "找不到 .env：候选模型的配置写在 .env 的 EVAL_* 里" }
$env:PYTHONIOENCODING = "utf-8"

# Windows PowerShell 5.1 按控制台代码页（中文系统是 GBK / 936）解码原生命令的输出，而 Python
# 按上面的设置写 UTF-8，中文和 ✓ 都成了乱码。运行期间把控制台切到 UTF-8，结束、失败退出、
# Ctrl+C 中断时都恢复原来的编码，不影响这个窗口之后的其它命令
$script:OriginalEncoding = [Console]::OutputEncoding
$utf8 = New-Object System.Text.UTF8Encoding $false
[Console]::OutputEncoding = $utf8
$OutputEncoding = $utf8

function Restore-Encoding {
    [Console]::OutputEncoding = $script:OriginalEncoding
}

function Invoke-Step([string]$Title, [string[]]$Arguments) {
    Write-Host ""
    Write-Host "==== $Title ====" -ForegroundColor Cyan
    $started = Get-Date
    # PowerShell 5.1 在 ErrorActionPreference=Stop 下会把原生命令写到 stderr 的每一行当成异常、
    # 中断脚本（评测里的警告、单条用例的堆栈都写 stderr）：这一步临时改成 Continue，
    # 把 stderr 并进输出、转成纯文本，成败只看退出码
    $ErrorActionPreference = "Continue"
    & $py @Arguments 2>&1 | ForEach-Object { "$_" } | Tee-Object -Variable output | Out-Host
    $code = $LASTEXITCODE
    $ErrorActionPreference = "Stop"
    $seconds = [int]((Get-Date) - $started).TotalSeconds
    if ($code -ne 0) {
        # 不用 throw：PowerShell 会把它当成脚本自身的异常，打出一大段"所在位置 / CategoryInfo"
        Write-Host ""
        Write-Host "$Title 失败（退出码 $code，用时 $seconds 秒），后面的步骤没有运行。" -ForegroundColor Red
        Restore-Encoding
        exit $code
    }
    Write-Host "（用时 $seconds 秒）" -ForegroundColor DarkGray
    return ($output | Select-String -Pattern "^报告：(.+)$" | ForEach-Object { $_.Matches[0].Groups[1].Value })
}

try {
    $reports = @()

    if (-not $SkipChecks) {
        # 不跑对澜台的联调（lantai 标记）：当前 shell 里留着 LANTAI_IT=1 或执行器令牌时，pytest
        # 会连真实澜台，令牌过期就报错——联调另用 pytest tests/integration 单独跑
        Invoke-Step "本地检查：pytest（不含澜台联调）" @("-m", "pytest", "-q", "-m", "not lantai") | Out-Null
        Invoke-Step "本地检查：ruff" @("-m", "ruff", "check", "src", "tests", "evals") | Out-Null
        Invoke-Step "本地检查：ruff format" @("-m", "ruff", "format", "--check", "src", "tests", "evals") | Out-Null
        Invoke-Step "本地检查：mypy" @("-m", "mypy") | Out-Null
    }

    $reports += Invoke-Step "主评测（理想模型基线 + $Candidates，用例 $Cases × $Repeat 次）" @(
        "-m", "evals",
        "--candidates", "fake,$Candidates",
        "--cases", $Cases,
        "--repeat", "$Repeat",
        "--concurrency", "$Concurrency"
    )

    if (-not $SkipGuard) {
        $reports += Invoke-Step "辅助模型评测（理想模型基线 + $GuardCandidates × $Repeat 次）" @(
            "-m", "evals.guard",
            "--candidates", "golden,$GuardCandidates",
            "--repeat", "$Repeat"
        )
    }

    Write-Host ""
    Write-Host "==== 完成 ====" -ForegroundColor Green
    foreach ($r in $reports) { Write-Host "报告：$r" }
}
finally {
    Restore-Encoding
}
