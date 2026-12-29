# =============================================================================
# Collect-GatewayLogs.ps1
# Label: [ADAPTED-FROM-FPM]
#
# Pain points addressed:
#   #1 - No real-time gateway health alerting (heartbeat data collection)
#   #2 - Opaque refresh failure triage (QueryExecution error rows)
#   #4 - PBIT breaks on upgrade (this script is schema-agnostic at read time;
#        schema-adaptive parsing occurs in 01_bronze_ingest.py)
#   #5 - Mashup memory bloat visibility (SystemCounter rows)
#
# Signals collected: S1 (QueryExecution, QueryStart, Aggregation, SystemCounter)
#                    S3 (PerfMon via SystemCounter supplement)
#
# Adapted from:
#   FPM Run-UploadGatewayLogs pattern:
#     https://github.com/microsoft/fabric-toolbox/tree/main/monitoring/fabric-platform-monitoring
#   RuiRomano/pbigtwmonitor UploadGatewayLogs.ps1 incremental upload pattern:
#     https://github.com/RuiRomano/pbigtwmonitor
#
# [Unverified] - This script has NOT been tested on a live gateway host.
#                Requires a gateway pilot to validate source and staging paths.
#
# Known issues to resolve in Phase 5:
#   - Get-DataGatewayInfo returns 401 with service principals in some tenants.
#     Reference: https://community.fabric.microsoft.com/t5/Real-Time-Intelligence/
#       Fabric-Platform-Monitoring-accelerator-Gateways-module/m-p/4884544
#   - Log path varies if gateway runs under a non-default service account.
#     Default: $env:USERPROFILE\AppData\Local\Microsoft\On-premises data gateway\Report
#     Override via -LogRootPath parameter.
#
# Recommended scheduling: Windows Scheduled Task every 5 minutes.
# =============================================================================

[CmdletBinding()]
param(
    [Parameter(Mandatory = $false)]
    [string]$ConfigPath = "$PSScriptRoot\..\config\config.json",

    # Override log root if gateway service account is not PBIEgwService
    [Parameter(Mandatory = $false)]
    [string]$LogRootPath = "",

    # Local staging directory. This script does not upload files.
    [Parameter(Mandatory = $false)]
    [string]$OutputPath = "$PSScriptRoot\..\output",

    # Retained for compatibility with older scheduled tasks.
    [Parameter(Mandatory = $false)]
    [string]$KeyVaultSecretName = "gateway-monitor-sp-secret"
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot 'CollectorHealth.ps1')
$gatewayHostName = Get-CollectorHostName
if ($PSBoundParameters.ContainsKey('KeyVaultSecretName') -and $KeyVaultSecretName) {
    Write-Warning 'KeyVaultSecretName is ignored. This collector only stages logs locally.'
}
$OutputPath = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($OutputPath)

# ---------------------------------------------------------------------------
# Load configuration
# [Unverified] Config file structure matches config.sample.json
# ---------------------------------------------------------------------------
if (-not (Test-Path $ConfigPath)) {
    Write-Error "Config file not found: $ConfigPath. Copy config.sample.json to config.json and fill in your values."
    exit 1
}
$config = Get-Content $ConfigPath -Raw | ConvertFrom-Json

# ---------------------------------------------------------------------------
# Resolve gateway log path
# [ADAPTED-FROM-FPM] FPM uses a similar path resolution in Run-UploadGatewayLogs
# Reference: https://github.com/microsoft/fabric-toolbox/tree/main/monitoring/fabric-platform-monitoring
# ---------------------------------------------------------------------------
if ([string]::IsNullOrWhiteSpace($LogRootPath)) {
    # Read the configured path. config.sample.json models it as the NESTED key
    # gateway.logPath -- reading the flat $config.gatewayLogPath (the old code)
    # THROWS under Set-StrictMode -Version Latest when that flat key is absent,
    # so an operator on a custom service account who set gateway.logPath got a
    # crashed collector instead of their path. Read the nested key StrictMode-safely
    # (via PSObject.Properties) and tolerate a legacy flat key for back-compat.
    $cfgLogPath = $null
    $gwProp = $config.PSObject.Properties['gateway']
    if ($gwProp -and $gwProp.Value -and $gwProp.Value.PSObject.Properties['logPath']) {
        $cfgLogPath = $gwProp.Value.logPath
    }
    elseif ($config.PSObject.Properties['gatewayLogPath']) {
        $cfgLogPath = $config.gatewayLogPath   # legacy flat key
    }

    if (-not [string]::IsNullOrWhiteSpace($cfgLogPath)) {
        $LogRootPath = $cfgLogPath
    }
    else {
        # [Assumption] Default service account is PBIEgwService -- will not match a
        # custom service account; set gateway.logPath in config.json to override.
        $LogRootPath = "$env:SystemDrive\Users\PBIEgwService\AppData\Local\Microsoft\On-premises data gateway\Report"
    }
}

Write-Verbose "Gateway log path: $LogRootPath"

if (-not (Test-Path $LogRootPath)) {
    Write-CollectorHealth -CollectorName 'Collect-GatewayLogs' -OutputPath $OutputPath -CollectionErrors @("Missing log path: $LogRootPath")
    Write-Warning "Gateway log path does not exist: $LogRootPath"
    Write-Warning "Check that performance logging is enabled and the path is correct."
    Write-Warning "See: https://learn.microsoft.com/en-us/data-integration/gateway/service-gateway-performance"
    exit 1
}

# ---------------------------------------------------------------------------
# Persistent file-version checkpoint
# [ADAPTED-FROM-FPM / pbigtwmonitor] Incremental delta pattern avoids
# re-uploading files already processed. Watermark stored locally.
# Reference: https://github.com/RuiRomano/pbigtwmonitor
# ---------------------------------------------------------------------------
$watermarkPath = (Join-Path $OutputPath 'watermark_gateway_logs.json')
if (-not (Test-Path $OutputPath)) { New-Item -ItemType Directory -Path $OutputPath | Out-Null }

$lock = [System.IO.File]::Open("$watermarkPath.lock", 'OpenOrCreate', 'ReadWrite', 'None')
try {
$initialUtc = (Get-Date).AddDays(-1).ToUniversalTime().ToString("o")
$watermark = @{ LastProcessedUtc = $initialUtc; FirstEligibleUtc = $initialUtc; CompletedFileVersions = @(); CheckpointVersion = 2 }
if (-not (Test-Path $watermarkPath)) {
    $watermark | ConvertTo-Json | Out-File $watermarkPath -Encoding UTF8
}
if (Test-Path $watermarkPath) {
    $watermark = Get-Content $watermarkPath -Raw | ConvertFrom-Json
}
# PowerShell 7.6 can deserialize ISO timestamps as typed DateTimes. Preserve
# both tick precision and UTC kind. A legacy checkpoint has no durable roster:
# use its last watermark as an inclusive migration boundary. One-time replay
# of a boundary file is possible if its old staged output was already removed.
function Convert-CheckpointUtc($value) {
    if ($value -is [datetime]) { return $value.ToUniversalTime() }
    return [datetime]::Parse([string]$value, [System.Globalization.CultureInfo]::InvariantCulture,
        [System.Globalization.DateTimeStyles]::RoundtripKind).ToUniversalTime()
}
$lastProcessedUtc = Convert-CheckpointUtc $watermark.LastProcessedUtc
$firstEligibleUtc = if ($watermark.PSObject.Properties['FirstEligibleUtc']) {
    Convert-CheckpointUtc $watermark.FirstEligibleUtc
} else { $lastProcessedUtc }
Write-Verbose "Checkpoint scan floor: $firstEligibleUtc; newest processed observation: $lastProcessedUtc"

# ---------------------------------------------------------------------------
# Discover files at or after the fixed scan floor; never use a global advancing cutoff.
# Gateway writes: *_QueryExecutionReport_*.log, *_QueryStartReport_*.log,
#                 *_QueryExecutionAggregationReport_*.log, *_SystemCounterReport_*.log
# File naming example: GatewayPerformanceData_QueryExecutionReport_20260101_000000.log
# [Unverified] Exact file name patterns confirmed from MS docs but not live-tested.
# ---------------------------------------------------------------------------
$logPatterns = @(
    "*_QueryExecutionReport_*.log",
    "*_QueryStartReport_*.log",
    "*_QueryExecutionAggregationReport_*.log",
    "*_SystemCounterReport_*.log"
)

$scanErrors = @()
$newFiles = @()
foreach ($pattern in $logPatterns) {
    # Array-wrap: an empty pipeline assigns $null, and `$newFiles += $null`
    # would append a phantom null element (inflating .Count) under StrictMode.
    $files = @(Get-ChildItem -Path $LogRootPath -Filter $pattern -File -Recurse -ErrorAction SilentlyContinue -ErrorVariable +scanErrors |
            Where-Object { $_.LastWriteTimeUtc -ge $firstEligibleUtc } |
            Sort-Object LastWriteTimeUtc)
    $newFiles += $files
}

Write-Verbose "Found $($newFiles.Count) candidate log files since $firstEligibleUtc"

# Preserve the watermark across partial scans. Remember already staged file versions
# while retrying unreadable paths, including paths discovered only after access recovers.
$completed = @{}
if ($watermark.PSObject.Properties['CompletedFileVersions'] -and @($watermark.CompletedFileVersions).Count -gt 0 -and (-not $watermark.PSObject.Properties['CheckpointVersion'] -or $watermark.CheckpointVersion -ne 2)) {
    throw "Legacy metadata-only completed file IDs require an approved checkpoint rebaseline; no files staged."
}
if ($watermark.PSObject.Properties['CompletedFileVersions']) {
    foreach ($id in $watermark.CompletedFileVersions) { $completed[[string]$id] = $true }
}
$maxProcessedUtc = $lastProcessedUtc
$collectionErrors = @($scanErrors | ForEach-Object { "$_" })
$stagedCount = 0
$hash = [System.Security.Cryptography.SHA256]::Create()
foreach ($file in $newFiles) {
    try {
        if ($file.LastWriteTimeUtc -gt $maxProcessedUtc) { $maxProcessedUtc = $file.LastWriteTimeUtc }
        # Hash actual bytes, not size/mtime (which can be preserved by a rewrite).
        # Read through a handle which does not share writes on Windows.
        $source = [System.IO.File]::Open($file.FullName, 'Open', 'Read', 'Read')
        $buffer = [System.IO.MemoryStream]::new()
        try {
            $source.CopyTo($buffer)
            $bytes = $buffer.ToArray()
        } finally {
            $source.Dispose()
            $buffer.Dispose()
        }
        $afterRead = Get-Item -LiteralPath $file.FullName -ErrorAction Stop
        if ($afterRead.LastWriteTimeUtc.Ticks -ne $file.LastWriteTimeUtc.Ticks -or $afterRead.Length -ne $file.Length -or $bytes.Length -ne $file.Length) {
            throw "Source file changed during collection; will retry: $($file.FullName)"
        }
        $digest = [BitConverter]::ToString($hash.ComputeHash($bytes)).Replace('-', '')
        $identity = "$gatewayHostName|$($file.FullName)|$digest"
        $id = [BitConverter]::ToString($hash.ComputeHash([Text.Encoding]::UTF8.GetBytes($identity))).Replace('-', '')
        if ($completed.ContainsKey($id)) { continue }
        $outputFile = Join-Path $OutputPath "gateway_logs_$id.json"
        if (Test-Path -LiteralPath $outputFile) { $completed[$id] = $true; continue }
        $data = [System.IO.MemoryStream]::new($bytes)
        $reader = [System.IO.StreamReader]::new($data, [Text.UTF8Encoding]::new($false, $true), $true)
        try { $rawContent = $reader.ReadToEnd() } finally { $reader.Dispose(); $data.Dispose() }

        # Determine log type from filename
        $logType = switch -Wildcard ($file.Name) {
            "*QueryExecutionReport*" { "QueryExecution" }
            "*QueryStartReport*" { "QueryStart" }
            "*QueryExecutionAggregationReport*" { "QueryAggregation" }
            "*SystemCounterReport*" { "SystemCounter" }
            default { "Unknown" }
        }

        $record = @{
            SourceFile       = $file.FullName
            SourceFileName   = $file.Name
            LogType          = $logType
            GatewayHostName  = $gatewayHostName
            FileLastWriteUtc = $file.LastWriteTimeUtc.ToString("o")
            CollectedAtUtc   = (Get-Date).ToUniversalTime().ToString("o")
            RawCsvContent    = $rawContent
        }
        $tmp = "$outputFile.$([guid]::NewGuid().ToString('N')).tmp"
        try {
            ConvertTo-Json -InputObject @($record) -Depth 5 | Set-Content -LiteralPath $tmp -Encoding UTF8
            [System.IO.File]::Move($tmp, $outputFile)
        } finally {
            if (Test-Path -LiteralPath $tmp) { Remove-Item -LiteralPath $tmp }
        }
        $completed[$id] = $true
        $stagedCount++
    }
    catch {
        # Previously a Write-Warning and nothing else. Under a scheduled task
        # nobody reads warnings, so a log directory the service account cannot
        # read produced an EMPTY staging file and a successful exit -- a gateway
        # with zero observability reported as a gateway with zero problems.
        $errMsg = "Failed to read log file $($file.FullName): $_"
        Write-Warning $errMsg
        $collectionErrors += $errMsg
        # Do not update watermark for failed files -- they will retry next run
    }
}

$hash.Dispose()
# Retain completed identifiers across successful runs as well as partial scans.
# Only LastProcessedUtc is informational; a later-discovered older file or an
# equal timestamp remains eligible. Retain checkpoint alongside staged files.
$next = @{
    LastProcessedUtc = $(if ($collectionErrors.Count -gt 0) { $lastProcessedUtc.ToString("o") } else { $maxProcessedUtc.ToString("o") })
    FirstEligibleUtc = $firstEligibleUtc.ToString("o")
    CompletedFileVersions = @($completed.Keys | Sort-Object)
    CheckpointVersion = 2
}
# The watermark already exists. Publish the replacement only after complete staging.
$checkpointTmp = "$watermarkPath.$([guid]::NewGuid().ToString('N')).tmp"
try {
    $next | ConvertTo-Json | Set-Content -LiteralPath $checkpointTmp -Encoding UTF8
    [System.IO.File]::Replace($checkpointTmp, $watermarkPath, "$checkpointTmp.bak")
} finally {
    foreach ($filePath in @($checkpointTmp, "$checkpointTmp.bak")) {
        if (Test-Path -LiteralPath $filePath) { Remove-Item -LiteralPath $filePath }
    }
}
Write-CollectorHealth -AllowEmpty -CollectorName 'Collect-GatewayLogs' -OutputPath $OutputPath `
    -CollectionErrors $collectionErrors -RecordCount $stagedCount
if ($collectionErrors.Count -gt 0) { exit 1 }
Write-Output "Collect-GatewayLogs: staged $stagedCount file versions."
exit 0
} finally {
    $lock.Dispose()
}
