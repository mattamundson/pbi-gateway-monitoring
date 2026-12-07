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
#                Requires Phase 5 pilot to validate file paths, authentication,
#                and OneLake upload behavior.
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

    # If set, uploads to OneLake staging path; otherwise writes local JSON
    [Parameter(Mandatory = $false)]
    [string]$OutputPath = "$PSScriptRoot\..\output",

    # Key Vault secret name for SP client secret
    [Parameter(Mandatory = $false)]
    [string]$KeyVaultSecretName = "gateway-monitor-sp-secret"
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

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

. (Join-Path $PSScriptRoot 'CollectorHealth.ps1')
if (-not (Test-Path $LogRootPath)) {
    Write-CollectorHealth -CollectorName 'Collect-GatewayLogs' -OutputPath $OutputPath -CollectionErrors @("Missing log path: $LogRootPath")
    Write-Warning "Gateway log path does not exist: $LogRootPath"
    Write-Warning "Check that performance logging is enabled and the path is correct."
    Write-Warning "See: https://learn.microsoft.com/en-us/data-integration/gateway/service-gateway-performance"
    exit 1
}

# ---------------------------------------------------------------------------
# Incremental watermark
# [ADAPTED-FROM-FPM / pbigtwmonitor] Incremental delta pattern avoids
# re-uploading files already processed. Watermark stored locally.
# Reference: https://github.com/RuiRomano/pbigtwmonitor
# ---------------------------------------------------------------------------
$watermarkPath = (Join-Path $OutputPath 'watermark_gateway_logs.json')
if (-not (Test-Path $OutputPath)) { New-Item -ItemType Directory -Path $OutputPath | Out-Null }

$lock = [System.IO.File]::Open("$watermarkPath.lock", 'OpenOrCreate', 'ReadWrite', 'None')
try {
$watermark = @{ LastProcessedUtc = (Get-Date).AddDays(-1).ToUniversalTime().ToString("o") }
if (-not (Test-Path $watermarkPath)) {
    $watermark | ConvertTo-Json | Out-File $watermarkPath -Encoding UTF8
}
if (Test-Path $watermarkPath) {
    $watermark = Get-Content $watermarkPath -Raw | ConvertFrom-Json
}
# TWO STACKED BUGS, both confirmed live on this host:
#
# 1. ConvertFrom-Json (PS 7.6+) auto-detects an ISO-8601-shaped JSON string
#    and silently coerces it to a [datetime] -- correctly, with Kind=Utc and
#    full tick precision. $watermark.LastProcessedUtc is therefore ALREADY a
#    correct [datetime], not a string, on this PowerShell version.
# 2. The previous code then force-fed that DateTime into
#    [datetime]::Parse(string, ...). PowerShell implicitly stringifies the
#    argument to satisfy the string parameter using the LOCALE DEFAULT
#    ToString() -- which drops sub-second precision AND the UTC marker
#    entirely. Re-parsing that lossy string then reintroduced the exact
#    Local-time misinterpretation this comment used to describe, PLUS lost
#    up to a full second of precision. Net effect: the watermark almost never
#    exactly matched a file's LastWriteTimeUtc, so the "-gt" comparison
#    silently re-staged the same already-processed file on every subsequent
#    run, forever (verified: watermark ticks off by ~0.49s from the file's
#    real ticks after one round trip through the old code).
#
# Fix: use the value AS-IS when ConvertFrom-Json already gave us a correct
# [datetime]; only parse-from-string as a fallback for a hand-edited or
# differently-typed watermark file.
$rawWatermark = $watermark.LastProcessedUtc
$lastProcessedUtc = if ($rawWatermark -is [datetime]) {
    [datetime]::SpecifyKind($rawWatermark, [System.DateTimeKind]::Utc)
}
else {
    [datetime]::Parse([string]$rawWatermark, [System.Globalization.CultureInfo]::InvariantCulture, [System.Globalization.DateTimeStyles]::RoundtripKind)
}

Write-Verbose "Incremental watermark: $lastProcessedUtc"

# ---------------------------------------------------------------------------
# Discover log files newer than watermark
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
    $files = @(Get-ChildItem -Path $LogRootPath -Filter $pattern -Recurse -ErrorAction SilentlyContinue -ErrorVariable +scanErrors |
            Where-Object { $_.LastWriteTimeUtc -gt $lastProcessedUtc } |
            Sort-Object LastWriteTimeUtc)
    $newFiles += $files
}

Write-Verbose "Found $($newFiles.Count) new/modified log files since $lastProcessedUtc"

# Preserve the watermark across partial scans. Remember already staged file versions
# while retrying unreadable paths, including paths discovered only after access recovers.
$completed = @{}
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
        $identity = "$($env:COMPUTERNAME)|$($file.FullName)|$($file.LastWriteTimeUtc.Ticks)|$($file.Length)"
        $id = [BitConverter]::ToString($hash.ComputeHash([Text.Encoding]::UTF8.GetBytes($identity))).Replace('-', '')
        if ($completed.ContainsKey($id)) { continue }
        $outputFile = Join-Path $OutputPath "gateway_logs_$id.json"
        if (Test-Path -LiteralPath $outputFile) { $completed[$id] = $true; continue }
        $rawContent = Get-Content -LiteralPath $file.FullName -Raw -Encoding UTF8 -ErrorAction Stop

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
            GatewayHostName  = $env:COMPUTERNAME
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
$next = if ($collectionErrors.Count -gt 0) {
    @{ LastProcessedUtc = $lastProcessedUtc.ToString("o"); CompletedFileVersions = @($completed.Keys) }
} else {
    @{ LastProcessedUtc = $maxProcessedUtc.ToString("o"); CompletedFileVersions = @() }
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
