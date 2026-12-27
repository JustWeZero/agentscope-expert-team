#requires -Version 7.4
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
& "$PSScriptRoot/../P1-04/replay.ps1" -PrepareOnly
$runtime = Join-Path $PSScriptRoot '.runtime'
New-Item -ItemType Directory -Force -Path $runtime | Out-Null
$log = Join-Path $runtime 'replay.jsonl'
uv run --no-project --python 3.12 --with 'psycopg[binary]==3.3.11' "$PSScriptRoot/run.py" > $log
Get-Content -LiteralPath $log -Tail 2
