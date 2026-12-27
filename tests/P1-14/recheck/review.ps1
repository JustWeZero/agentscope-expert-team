#Requires -Version 7.2
param(
    [ValidateSet('controlled', 'live')]
    [string]$Mode = 'controlled',
    [switch]$Smoke,
    [string]$Python = 'C:/work/project/agentscope-expert-team/.venv/Scripts/python.exe'
)

$ErrorActionPreference = 'Stop'
$root = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '../../..')).Path
$runtime = Join-Path $root '.runtime'
$env:TMP = Join-Path $runtime 'tmp'
$env:TEMP = $env:TMP
$env:npm_config_cache = Join-Path $runtime 'npm-cache'
$env:npm_config_offline = 'true'
$env:npm_config_update_notifier = 'false'
$env:PYTHONDONTWRITEBYTECODE = '1'
$env:AET_WEB_DIST = Join-Path $runtime ('p114-review-' + [guid]::NewGuid().ToString('N'))
$null = New-Item -ItemType Directory -Path $env:TMP -Force

Push-Location -LiteralPath $root
try {
    if (!(Test-Path -LiteralPath $Python -PathType Leaf)) { throw '找不到锁定依赖的 Python。' }
    if (!(Test-Path -LiteralPath 'web/node_modules/.bin/vite.cmd' -PathType Leaf)) {
        throw '请先准备本地锁定前端依赖 web/node_modules。'
    }
    if (!(Test-Path -LiteralPath 'deploy/runner/offline/runner-amd64.id' -PathType Leaf)) {
        throw '请先准备本机离线执行镜像的 ID 文件。'
    }
    if ($Mode -eq 'live' -and (!$env:AET_TEST_VLLM_PORT -or !$env:AET_TEST_VLLM_KEY_FILE)) {
        throw '请先为已授权的本机 Qwen 设置回环端口和密钥文件路径。'
    }
    npm --prefix web run build -- --outDir $env:AET_WEB_DIST
    if ($LASTEXITCODE) { throw '正式前端构建失败。' }
    $options = @($Mode)
    if ($Smoke) { $options += '--smoke' }
    & $Python -X utf8 (Join-Path $PSScriptRoot 'manual.py') @options
    exit $LASTEXITCODE
} finally {
    Pop-Location
}
