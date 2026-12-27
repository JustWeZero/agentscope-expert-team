#requires -Version 7.4
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
New-Item -ItemType Directory -Force "$PSScriptRoot/.runtime" | Out-Null
$log = "$PSScriptRoot/.runtime/replay.jsonl"
uv run --no-project --python 3.12 --with 'psycopg[binary]==3.3.11' --with boto3==1.45.8 "$PSScriptRoot/run.py" > $log
Get-Content -LiteralPath $log -Tail 2
