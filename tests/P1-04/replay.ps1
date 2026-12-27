#requires -Version 7.4
param([switch]$PrepareOnly)

$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
$runtime = Join-Path $PSScriptRoot '.runtime'
New-Item -ItemType Directory -Force -Path $runtime | Out-Null
Push-Location -LiteralPath $runtime
try {
    $archive = 'embedded-postgres-windows-x64-17.12.0-beta.19.tgz'
    if (-not (Test-Path -LiteralPath $archive)) {
        npm pack --silent --ignore-scripts --registry=https://registry.npmjs.org '@embedded-postgres/windows-x64@17.12.0-beta.19'
    }
    $hash = (Get-FileHash -Algorithm SHA512 -LiteralPath $archive).Hash
    $expected = [Convert]::FromBase64String('BAbR0nRsyJZs/4wO7b5fyF3HsrhTevEo74zUr5nmFS+zX1s7MbrIOVSos0fGQoLNmpP1Ljj+Jik0B3JDz6xx9w==')
    if ($hash -ne [Convert]::ToHexString($expected)) {
        throw "PostgreSQL 压缩包校验失败，请检查 $runtime"
    }
    tar -xf $archive
    if ($PrepareOnly) { return }
    uv run --no-project --python 3.12 --with 'psycopg[binary]==3.3.11' "$PSScriptRoot/run.py" > replay.jsonl
    Get-Content -LiteralPath replay.jsonl -Tail 2
} finally {
    Pop-Location
}
