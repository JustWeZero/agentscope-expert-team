# Read-only inventory by typed run ID. Pass one or more evidence.jsonl paths.
param([Parameter(Mandatory=$true)][string[]]$Log)
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true

foreach ($file in $Log) {
    $first = Get-Content -LiteralPath $file -TotalCount 1 | ConvertFrom-Json -AsHashtable
    if ($first.case -ne 'environment' -or $first.pool -cnotmatch '^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$' -or
        $first.control_tag -cnotmatch '^aet\.p102\.run=[0-9a-f]{32}$') {
        throw "Expected a P1-10 experiment log"
    }
    foreach ($tag in @("aet.pool=$($first.pool)", $first.control_tag)) {
        $filter = "label=$tag"
        $containers = @(docker --context desktop-linux ps -a --no-trunc --filter $filter --format '{{.ID}} {{.State}}')
        if ($LASTEXITCODE -ne 0) { throw 'Container inventory unavailable' }
        $networks = @(docker --context desktop-linux network ls --no-trunc --filter $filter --format '{{.ID}}')
        if ($LASTEXITCODE -ne 0) { throw 'Network inventory unavailable' }
        $volumes = @(docker --context desktop-linux volume ls --filter $filter -q)
        if ($LASTEXITCODE -ne 0) { throw 'Volume inventory unavailable' }
        [ordered]@{
            utc = (Get-Date -AsUTC -Format o)
            pool = $first.pool
            filter = $filter
            containers = $containers
            networks = $networks
            volumes = $volumes
        } | ConvertTo-Json -Depth 5 -Compress
        if ($containers.Count + $networks.Count + $volumes.Count -gt 0) {
            throw "Resources remain for $filter"
        }
    }
}
