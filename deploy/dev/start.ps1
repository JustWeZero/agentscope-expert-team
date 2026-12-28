#Requires -Version 7.2
param([switch]$VerifyModels, [switch]$VerifySpaceModels, [switch]$VerifyDispatch, [switch]$VerifyPresets, [switch]$VerifyTeam)
$ErrorActionPreference = 'Stop'
$root = (Resolve-Path (Join-Path $PSScriptRoot '../..')).Path
$python = Join-Path $root '.venv/Scripts/python.exe'
Push-Location $root
try { $provider = & $python -B -X utf8 -m deploy.dev.model }
finally { Pop-Location }
if ($LASTEXITCODE -or $provider -notin 'deepseek','local-vllm') { throw '无法确认本地模型配置。' }
$official = $provider -eq 'deepseek'
$prefix = if ($official) { 'aet-deepseek-' } else { 'aet-qwen-' }
$run = $prefix + [guid]::NewGuid().ToString('N').Substring(0, 12)
$session = Join-Path $root ".runtime/$run"
$secret = Join-Path $session 'key'
$cid = $null
$wroteKey = $false
$envNames = 'PYTHONPATH', 'AET_TEST_VLLM_KEY_FILE', 'AET_TEST_VLLM_PORT', 'AET_WEB_DIST'
$original = @{}
foreach ($name in $envNames) { $original[$name] = [Environment]::GetEnvironmentVariable($name) }
Push-Location $root
try {
    $env:PYTHONPATH = $root
    if ((docker context show) -ne 'desktop-linux') { throw '需要 Docker Desktop Linux 引擎。' }
    $engine = docker info --format '{{.ID}}'
    if (!$engine -or (!$official -and (wsl.exe -- docker info --format '{{.ID}}') -ne $engine)) {
        throw '请确认 Windows 和 WSL 指向同一台开发用 Docker 引擎。'
    }
    if (!(Test-Path -LiteralPath 'deploy/runner/offline/runner-amd64.id')) {
        throw '请先构建离线 AgentScope 镜像。'
    }
    New-Item -ItemType Directory -Path $session | Out-Null
    $principal = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
    icacls.exe $session /inheritance:r /grant:r ($principal + ':(OI)(CI)F') | Out-Null
    if ($LASTEXITCODE) { throw '无法限制实验目录权限。' }
    $env:AET_WEB_DIST = Join-Path $session 'dist'
    npm --prefix web run build -- --outDir $env:AET_WEB_DIST
    if ($LASTEXITCODE) { throw '前端构建失败。' }
    if ($official) {
        Write-Host '使用 DeepSeek 官方 API，无需启动本机 GPU 模型。'
    } else {
        $key = [Convert]::ToHexString([Security.Cryptography.RandomNumberGenerator]::GetBytes(32))
        [IO.File]::WriteAllText($secret, $key + [char]10, [Text.Encoding]::ASCII)
        $wroteKey = $true
        $env:AET_TEST_VLLM_KEY_FILE = $secret
        $cid = wsl.exe -- bash deploy/dev/qwen.sh ".runtime/$run/key" $run
        if ($LASTEXITCODE -or $cid -notmatch '^[a-f0-9]{64}$') { throw 'vLLM 启动失败。' }
        $address = docker port $cid 8000/tcp
        if ($address -notmatch '^127\.0\.0\.1:([0-9]+)$') { throw '服务未绑定到本机。' }
        $env:AET_TEST_VLLM_PORT = $Matches[1]
        Write-Host "等待本机 Qwen3.5-9B 就绪，容器 $run"
        $deadline = [DateTime]::UtcNow.AddMinutes(12)
        while ($true) {
            if ((docker inspect --format '{{.State.Running}}' $cid) -ne 'true' -or [DateTime]::UtcNow -gt $deadline) {
                docker logs --tail 150 $cid 2>&1 | ForEach-Object {
                    $line = "$_".Replace($key, '[redacted]')
                    if ($line -match 'Error:|out of memory|unrecognized arguments|invalid choice') {
                        Write-Warning $line
                    }
                }
                throw '本机模型未就绪，请检查驱动、可用显存和镜像版本。'
            }
            try {
                $status = Invoke-WebRequest -Uri "http://$address/health" -NoProxy -TimeoutSec 3 -MaximumRedirection 0
                if ($status.StatusCode -eq 200) { break }
            } catch { Start-Sleep -Seconds 3 }
        }
    }
    if ($VerifyTeam) {
        & .venv/Scripts/python.exe -B -X utf8 tests/e2e/p3/live.py
    } elseif ($VerifyPresets) {
        & .venv/Scripts/python.exe -B -X utf8 tests/P2-03/web/verify.py $run --live
    } elseif ($VerifyDispatch) {
        & .venv/Scripts/python.exe -B -X utf8 tests/e2e/p1/first.py $run --live
    } elseif ($VerifySpaceModels) {
        & .venv/Scripts/python.exe -B -X utf8 tests/P1-25/onsite.py $run --live
    } elseif ($VerifyModels) {
        & .venv/Scripts/python.exe -B -X utf8 tests/P1-20/releases_api.py $run --live
    } else {
        uv run --frozen python -X utf8 deploy/dev/first_run.py
    }
    if ($LASTEXITCODE) { throw '请核对本地连接、执行槽和实验依赖。' }
} finally {
    if ($cid -and $cid -match '^[a-f0-9]{64}$' -and (docker inspect --format '{{index .Config.Labels "aet.qwen"}}' $cid) -eq $run) {
        docker rm -fv $cid | Out-Null
    }
    if ($wroteKey -and (Test-Path -LiteralPath $secret)) { Remove-Item -LiteralPath $secret }
    foreach ($name in $envNames) { [Environment]::SetEnvironmentVariable($name, $original[$name]) }
    Pop-Location
}
