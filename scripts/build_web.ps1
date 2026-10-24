<#
.SYNOPSIS
    构建 S9 前端：聊天应用 → 运行时 static/，确认应用 → 执行器 static/（docs/前端设计.md §4）。

.DESCRIPTION
    两个应用各自独立构建，产物不入库。首次运行会按 web/package-lock.json 安装依赖。
    构建后启动运行时与执行器即可：聊天页 http://localhost:8100/ ，确认窗口 http://127.0.0.1:8200/ 。

.EXAMPLE
    ./scripts/build_web.ps1
.EXAMPLE
    ./scripts/build_web.ps1 -Check   # 额外跑类型检查与前端测试
#>
param([switch]$Check)

$ErrorActionPreference = "Stop"
$web = Join-Path $PSScriptRoot "..\web"
Push-Location $web
try {
    if (-not (Test-Path "node_modules")) { npm ci; if ($LASTEXITCODE) { exit $LASTEXITCODE } }
    if ($Check) {
        npx tsc --noEmit; if ($LASTEXITCODE) { exit $LASTEXITCODE }
        npx vitest run; if ($LASTEXITCODE) { exit $LASTEXITCODE }
    }
    npm run build; if ($LASTEXITCODE) { exit $LASTEXITCODE }
} finally {
    Pop-Location
}
