#Requires -Version 7.2
param(
    [ValidatePattern('(?-i)^[a-z][a-z0-9-]{2,40}$')] [string] $Project = 'aet-demo',
    [string] $Provider = 'intranet',
    [string] $Model = 'Qwen3.5-9B',
    [securestring] $Password,
    [securestring] $ModelKey
)
$ErrorActionPreference = 'Stop'
$state = (wsl.exe -- printenv HOME) + "/.local/share/aet/$Project"
$line = wsl.exe -- grep '^AET_PORT=' "$state/.env"
if ($LASTEXITCODE -or $line -notmatch '^AET_PORT=([0-9]+)$') { throw '请先启动演示。' }
$base = "http://127.0.0.1:$($Matches[1])/aet/api/v1/"
$session = [Microsoft.PowerShell.Commands.WebRequestSession]::new()
function Invoke-DemoApi($Path, $Body, $Expected = 200, $Key) {
    $options = @{
        Uri = $base + $Path
        WebSession = $session
        Headers = @{ 'X-Requested-With' = 'aet-web' }
        NoProxy = $true
        MaximumRedirection = 0
        SkipHttpErrorCheck = $true
        TimeoutSec = 180
    }
    if ($Key) { $options.Headers['Idempotency-Key'] = $Key }
    if ($Body) {
        $options.Method = 'POST'
        $options.ContentType = 'application/json; charset=utf-8'
        $options.Body = ConvertTo-Json $Body -Compress
    }
    $result = Invoke-RestMethod @options -StatusCodeVariable status
    if ($status -ne $Expected) { throw "$Path HTTP $status $($result.error.code) $($result.error.request_id)" }
    return $result
}

$info = Invoke-DemoApi 'system/info'
if (-not $Password) { $Password = Read-Host '演示账号密码，8 至 128 位英文字母和数字，两者都要有' -AsSecureString }
$account = @{ email = 'owner@example.test'; password = [PSCredential]::new('owner', $Password).GetNetworkCredential().Password }
if ($info.setup_state -eq 'required') {
    if (-not $info.setup_key_required) { throw '服务未要求一次性安装密钥。' }
    $setup = wsl.exe -- cat "$state/secrets/setup_key"
    if ($LASTEXITCODE -or -not $setup) { throw '缺少安装密钥。' }
    $inputFields = $account + @{setup_key = $setup}
    Invoke-DemoApi 'auth/setup' $inputFields 201 | Out-Null
    $retry = Invoke-DemoApi 'auth/setup' $inputFields 409
    if ($retry.error.code -ne 'already_setup') { throw '安装密钥重复使用检查失败。' }
    Write-Host '首次设置成功，重复设置返回 409 already_setup。'
} else {
    Invoke-DemoApi 'auth/login' $account | Out-Null
}

$catalog = Invoke-DemoApi 'space-models'
$draft = $catalog.models | Where-Object { $_.model -eq $Model -and $_.provider -eq $Provider } | Select-Object -First 1
if (-not $draft) {
    if ($ModelKey) {
        $token = [PSCredential]::new('model', $ModelKey).GetNetworkCredential().Password
    } else {
        $token = wsl.exe -- cat "$state/secrets/qwen-key"
        if ($LASTEXITCODE -or -not $token) { throw '请通过 -ModelKey 提供模型密钥。' }
    }
    $draft = Invoke-DemoApi 'space-models' @{
        model = $Model; provider = $Provider; credential = $token; protocol = 'chat'
        context_limit = 2048; max_output_tokens = 384; temperature = 0; stream = $true
    } 201
}
$path = "space-models/$($draft.id)"
$version = @{version = $draft.version}
if ($draft.status -in 'unknown','verifying','disabled') { throw '模型版本不可用，请先在空间模型中核对状态。' }
if ($draft.status -ne 'published') {
    if ($draft.status -ne 'verified') {
        $checked = Invoke-DemoApi "$path/verify" $version
        if ($checked.status -ne 'verified') { throw "模型验证失败 $($checked.reason)" }
    }
    $published = Invoke-DemoApi "$path/publish" $version
    if ($published.status -ne 'published') { throw '模型未发布。' }
}
$binding = Invoke-DemoApi "$path/bind" $version
$receipt = Invoke-DemoApi 'tasks' @{
    resource_id = $binding.resource_id; version = $binding.version
    command = 'submit'; message = '三加四等于几？只回答阿拉伯数字。'
} 200 ([Guid]::NewGuid().ToString('N'))
Write-Host "已提交任务 $($receipt.root_id)"
for ($i = 0; $i -lt 180; $i++) {
    $task = Invoke-DemoApi "tasks/$($receipt.root_id)"
    if ($task.state -in 'done','failed','cancelled') { break }
    Start-Sleep -Seconds 1
}
if ($task.state -ne 'done' -or ([string]$task.answer).Trim() -ne '7') { throw "任务状态 $($task.state)，请按任务号核对模型与执行池。" }
$again = Invoke-DemoApi "tasks/$($receipt.root_id)"
if ($again.answer -ne $task.answer) { throw '重读结果不一致。' }
Write-Host "单专家答复 $($again.answer)。使用 owner@example.test 登录后可重开。"
