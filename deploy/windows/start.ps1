#Requires -Version 7.2
param(
    [ValidateSet('Verify','Prepare','Start','Stop')] [string] $Action = 'Start',
    [ValidatePattern('(?-i)^[a-z][a-z0-9-]{2,40}$')] [string] $Project = 'aet-demo',
    [ValidateRange(1024,65535)] [int] $Port = 18080,
    [switch] $LocalQwen
)
$ErrorActionPreference = 'Stop'
function Invoke-DemoLinux {
    & wsl.exe --cd $PSScriptRoot -- @args
    if ($LASTEXITCODE) { throw "WSL 操作失败，退出码 $LASTEXITCODE。" }
}
$state = (Invoke-DemoLinux printenv HOME) + "/.local/share/aet/$Project"
if ($Action -eq 'Verify') {
    Invoke-DemoLinux sh install.sh verify amd64
    return
}
if ($Action -eq 'Stop') {
    if ($LocalQwen) { Invoke-DemoLinux bash qwen.sh stop $state }
    Invoke-DemoLinux docker compose -f "$state/compose.yaml" stop
    return
}
if ($Action -eq 'Prepare' -or $LocalQwen) {
    Invoke-DemoLinux env "AET_PORT=$Port" sh install.sh prepare $state
    if ($LocalQwen) { Invoke-DemoLinux bash qwen.sh configure $state }
    if ($Action -eq 'Prepare') {
        Write-Host "在 WSL 中检查 $state/.env 和 $state/secrets/ca.pem。"
        return
    }
}
Invoke-DemoLinux env "AET_PORT=$Port" sh install.sh start $state
if ($LocalQwen) { Invoke-DemoLinux bash qwen.sh start $state }
$line = Invoke-DemoLinux grep '^AET_PORT=' "$state/.env"
$base = "http://127.0.0.1:$($line.Split('=')[1])/aet/"
Invoke-RestMethod ($base + 'readyz') -NoProxy -MaximumRedirection 0 | Out-Null
Write-Host "浏览器入口 $base"
Write-Host "首次演示可执行 ./demo.ps1 -Project $Project。"
