# =============================================================================
# Collect-EventLog.ps1
# Label: [NET-NEW/ADAPTED]
#
# Pain points addressed:
#   #2  -- Opaque refresh failure triage (service-level crash/restart events)
#   #10 -- Service stability (gateway service events)
#
# Signal: S9 -- Windows Event Log (gateway service crash, restart, failure events)
#
# Adapted from:
#   martinskeem/powerbi-powershell WRITE pattern (New-EventLog / Write-EventLog):
#     https://github.com/martinskeem/powerbi-powershell
#   We INVERT the pattern: martinskeem WRITES gateway status to the Event Log;
#   this script READS the Event Log for gateway service events.
#   The design principle (Event Log as the integration surface) is credited
#   to martinskeem's implementation.
#
# What this collects:
#   - Application log entries from "On-premises data gateway" provider
#   - System log entries related to gateway service (SCM events for PBIEgwService)
#   - Warning and Error level events in the last N minutes
#
# [Unverified] Provider names and Event IDs confirmed from community reports and
#              MS troubleshooting guides but not validated on a live gateway host.
#              Exact Event IDs may vary by gateway version and Windows build.
#              Requires Phase 5 pilot to confirm filter criteria.
#
# Key Event IDs to capture (community-confirmed, [Assumption]):
#   Application log, "On-premises data gateway":
#     - Service started/stopped/crashed events
#   System log, Service Control Manager (SCM):
#     - EventId 7034: service terminated unexpectedly
#     - EventId 7036: service entered stopped/running state
#     - EventId 7031: service crashed and was restarted
#   EventId references: https://docs.microsoft.com/en-us/previous-versions/windows/it-pro/windows-server-2008-R2-and-2008/cc756927(v=ws.10)
#
# Recommended scheduling: Windows Scheduled Task every 5 minutes.
# =============================================================================

[CmdletBinding()]
param(
    [Parameter(Mandatory = $false)]
    [string]$OutputPath = "$PSScriptRoot\..\output",

    # First-run scan floor; subsequent runs use a bounded overlap.
    [Parameter(Mandatory = $false)]
    [ValidateRange(1, 10080)]
    [int]$LookbackMinutes = 30,

    [ValidateRange(1, 1440)]
    [int]$OverlapMinutes = 15,

    # Legacy state has no record identities. Replay may duplicate historical events.
    [switch]$AllowLegacyOverlapReplay,

    # Only collect Warning and Error level events (skip Information noise)
    [Parameter(Mandatory = $false)]
    [string[]]$LevelFilter = @("Error", "Warning"),

    # Gateway service name to filter SCM events (EventId 7034/7031/7036)
    # [Assumption] Gateway Windows Service is named "PBIEgwService"
    [Parameter(Mandatory = $false)]
    [string]$GatewayServiceName = "PBIEgwService"
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot 'CollectorHealth.ps1')
$gatewayHostName = Get-CollectorHostName
$OutputPath = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($OutputPath)
if (-not (Test-Path $OutputPath)) { New-Item -ItemType Directory -Path $OutputPath | Out-Null }
$watermarkPath = Join-Path $OutputPath 'watermark_event_log.json'
$journalPath = Join-Path $OutputPath 'pending_event_log.json'
$collectedAtUtc = (Get-Date).ToUniversalTime()

function Convert-EventCheckpointUtc($Value) {
    if ($Value -is [datetime]) { return $Value.ToUniversalTime() }
    return [datetime]::Parse([string]$Value, [Globalization.CultureInfo]::InvariantCulture,
        [Globalization.DateTimeStyles]::RoundtripKind).ToUniversalTime()
}

function Write-AtomicEventText([string]$Path, [string]$Content) {
    $temp = "$Path.$([guid]::NewGuid().ToString('N')).tmp"
    try {
        # Same bytes on crash recovery; keep all writes on the same filesystem.
        [IO.File]::WriteAllText($temp, $Content, [Text.UTF8Encoding]::new($false))
        if (Test-Path -LiteralPath $Path) {
            [IO.File]::Replace($temp, $Path, "$temp.bak")
        } else {
            [IO.File]::Move($temp, $Path)
        }
    } finally {
        foreach ($filePath in @($temp, "$temp.bak")) {
            if (Test-Path -LiteralPath $filePath) { Remove-Item -LiteralPath $filePath }
        }
    }
}

function Assert-EventCheckpoint($State) {
    if ($State.CheckpointVersion -ne 2 -or $State.OverlapMinutes -ne $OverlapMinutes -or
        $State.GatewayHostName -ne $gatewayHostName) {
        throw 'Event checkpoint version, host, or overlap changed. Review state before resuming.'
    }
    $first = Convert-EventCheckpointUtc $State.FirstEligibleUtc
    $last = Convert-EventCheckpointUtc $State.LastProcessedUtc
    if ($first -gt $last -or $last -gt $collectedAtUtc) { throw 'Invalid or future-dated event checkpoint.' }
    if ($State.CompletedEvents -isnot [array]) { throw 'Event checkpoint is missing its completed-record roster.' }
    $keys = @{}
    foreach ($entry in $State.CompletedEvents) {
        if ($entry.EventKey -notmatch '^[0-9A-Fa-f]{64}$' -or $keys.ContainsKey($entry.EventKey)) {
            throw 'Invalid or duplicate event identity in checkpoint.'
        }
        $keys[$entry.EventKey] = $true
        $time = Convert-EventCheckpointUtc $entry.TimeCreated
        if ($time -lt $first -or $time -gt $last) { throw 'Invalid event time in checkpoint.' }
    }
}

function Complete-EventPublication($Pending) {
    if ($Pending.FileName -notmatch '^event_log_[A-Za-z0-9_-]+\.json$') {
        throw 'Invalid pending event publication filename.'
    }
    $nextState = $Pending.CheckpointJson | ConvertFrom-Json
    Assert-EventCheckpoint $nextState
    $currentState = $null
    if (Test-Path -LiteralPath $watermarkPath) {
        $currentJson = [IO.File]::ReadAllText($watermarkPath)
        $currentState = $currentJson | ConvertFrom-Json
        $currentTime = Convert-EventCheckpointUtc $currentState.LastProcessedUtc
        $nextTime = Convert-EventCheckpointUtc $nextState.LastProcessedUtc
        if ($currentState.PSObject.Properties['CheckpointVersion']) { Assert-EventCheckpoint $currentState }
        if ($currentTime -gt $nextTime -or ($currentTime -eq $nextTime -and $currentJson -cne $Pending.CheckpointJson)) {
            throw 'Stale or conflicting publication journal; refusing checkpoint rollback.'
        }
    }
    $payload = $Pending.PayloadJson | ConvertFrom-Json
    if ($payload.Events -isnot [array] -or $payload.CollectionErrors -isnot [array] -or
        $payload.GatewayHostName -ne $gatewayHostName -or
        $payload.EventCount -ne @($payload.Events).Count -or @($payload.CollectionErrors).Count -ne 0 -or
        (Convert-EventCheckpointUtc $payload.CollectedAtUtc) -ne (Convert-EventCheckpointUtc $nextState.LastProcessedUtc)) {
        throw 'Invalid pending event publication payload.'
    }
    # Before publishing or advancing, require every in-window identity from
    # the previous checkpoint and this payload to survive the next overlap.
    $end = Convert-EventCheckpointUtc $nextState.LastProcessedUtc
    $floor = $end.AddMinutes(-$OverlapMinutes)
    $first = Convert-EventCheckpointUtc $nextState.FirstEligibleUtc
    $roster = @{}
    foreach ($entry in $nextState.CompletedEvents) {
        $roster[$entry.EventKey] = Convert-EventCheckpointUtc $entry.TimeCreated
    }
    if ($currentState -and $currentState.PSObject.Properties['CheckpointVersion']) {
        if ((Convert-EventCheckpointUtc $currentState.FirstEligibleUtc) -ne $first) {
            throw 'Pending event checkpoint changes the initial eligibility floor.'
        }
        foreach ($entry in $currentState.CompletedEvents) {
            $time = Convert-EventCheckpointUtc $entry.TimeCreated
            if ($time -ge $floor -and $roster[$entry.EventKey] -ne $time) {
                throw 'Pending checkpoint lost a previously completed event identity.'
            }
        }
    }
    $published = @{}
    foreach ($record in $payload.Events) {
        $time = Convert-EventCheckpointUtc $record.TimeCreated
        if ($record.GatewayHostName -ne $gatewayHostName -or $time -lt $first -or $time -gt $end -or
            $record.EventKey -notmatch '^[0-9A-Fa-f]{64}$' -or $published.ContainsKey($record.EventKey) -or
            ($time -ge $floor -and $roster[$record.EventKey] -ne $time)) {
            throw 'Invalid pending event identity or inconsistent checkpoint.'
        }
        $published[$record.EventKey] = $true
    }
    $destination = Join-Path $OutputPath $Pending.FileName
    if (Test-Path -LiteralPath $destination) {
        if ([IO.File]::ReadAllText($destination) -cne $Pending.PayloadJson) { throw 'Pending event publication conflicts with existing output.' }
    } else {
        Write-AtomicEventText $destination $Pending.PayloadJson
    }
    # Commit checkpoint only after publishing exact payload. If interrupted, the
    # durable journal retries the identical path and bytes (Bronze file ID).
    Write-AtomicEventText $watermarkPath $Pending.CheckpointJson
    Remove-Item -LiteralPath $journalPath
    return $payload
}

function Convert-GatewayEvent($EventRecord, [string]$Channel, [string]$Source) {
    if ($null -eq $EventRecord.RecordId -or $EventRecord.RecordId -le 0 -or $null -eq $EventRecord.TimeCreated) {
        throw 'Event missing record identifier or timestamp; refusing unidentifiable event.'
    }
    $time = $EventRecord.TimeCreated.ToUniversalTime().ToString('o')
    # RecordId is scoped to a channel. Timestamp and provider disambiguate
    # normal record-ID reuse after a clear, not a formally unique log generation.
    $identity = @($gatewayHostName.ToLowerInvariant(), $Channel, [long]$EventRecord.RecordId,
        $time, [string]$EventRecord.ProviderName, [int]$EventRecord.Id) | ConvertTo-Json -Compress
    $sha = [Security.Cryptography.SHA256]::Create()
    try { $key = [BitConverter]::ToString($sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($identity))).Replace('-', '').ToLowerInvariant() }
    finally { $sha.Dispose() }
    return @{
        TimeCreated=$time; EventId=$EventRecord.Id; EventRecordId=[long]$EventRecord.RecordId; EventKey=$key
        LevelDisplayName=$EventRecord.LevelDisplayName; ProviderName=$EventRecord.ProviderName; LogName=$Channel
        Message=$EventRecord.Message; GatewayHostName=$gatewayHostName; EventSource=$Source
    }
}

# Serialize executions for this output directory, including recovery.
$lock = $null
try {
    $lock = [IO.File]::Open((Join-Path $OutputPath 'event_log.lock'), 'OpenOrCreate', 'ReadWrite', 'None')
    if (Test-Path -LiteralPath $journalPath) {
        $pending = Get-Content -LiteralPath $journalPath -Raw | ConvertFrom-Json
        $recovered = Complete-EventPublication $pending
        $count = $recovered.EventCount
        Write-CollectorHealth -AllowEmpty -CollectorName 'Collect-EventLog' -OutputPath $OutputPath -RecordCount $count `
            -CollectedAtUtc (Convert-EventCheckpointUtc $recovered.CollectedAtUtc)
        Write-Output "Collect-EventLog: recovered $count event(s) from pending publication."
        return
    }

    $initial = $collectedAtUtc.AddMinutes(-$LookbackMinutes)
    $watermark = @{ CheckpointVersion=2; LastProcessedUtc=$initial.ToString('o'); FirstEligibleUtc=$initial.ToString('o');
        CompletedEvents=@(); OverlapMinutes=$OverlapMinutes; GatewayHostName=$gatewayHostName }
    if (Test-Path -LiteralPath $watermarkPath) {
        $watermark = Get-Content -LiteralPath $watermarkPath -Raw | ConvertFrom-Json
        if (-not $watermark.PSObject.Properties['CheckpointVersion']) {
            if (-not $AllowLegacyOverlapReplay) { throw 'Legacy timestamp-only event checkpoint: review historical duplicates and explicitly approve overlap replay.' }
            $last = Convert-EventCheckpointUtc $watermark.LastProcessedUtc
            $watermark = @{ CheckpointVersion=2; LastProcessedUtc=$last.ToString('o'); FirstEligibleUtc=$last.AddMinutes(-$OverlapMinutes).ToString('o');
                CompletedEvents=@(); OverlapMinutes=$OverlapMinutes; GatewayHostName=$gatewayHostName }
        }
    } else {
        # Establish the initial floor even if the first source read fails.
        Write-AtomicEventText $watermarkPath ($watermark | ConvertTo-Json -Depth 8)
    }
    Assert-EventCheckpoint $watermark
    $last = Convert-EventCheckpointUtc $watermark.LastProcessedUtc
    $first = Convert-EventCheckpointUtc $watermark.FirstEligibleUtc
    $sinceUtc = $last.AddMinutes(-$OverlapMinutes)
    if ($sinceUtc -lt $first) { $sinceUtc = $first }
    $seen = @{}
    foreach ($entry in $watermark.CompletedEvents) { $seen[$entry.EventKey] = $entry }
    Write-Verbose "Collecting inclusive event interval $sinceUtc - $collectedAtUtc"

    # ---------------------------------------------------------------------------
    # Level mapping: Get-WinEvent uses Level values (1=Critical, 2=Error, 3=Warning)
    # ---------------------------------------------------------------------------
    $levelMap = @{
        "Critical"    = 1
        "Error"       = 2
        "Warning"     = 3
        "Information" = 4
        "Verbose"     = 5
    }
    $levelValues = $LevelFilter | ForEach-Object { $levelMap[$_] } | Where-Object { $_ -ne $null }

    $allEvents = @()
    $collectionErrors = @()

    # ---------------------------------------------------------------------------
    # Application log -- "On-premises data gateway" provider
    # [Adapted from martinskeem pattern] martinskeem uses Application log as
    # the integration surface for gateway status. We read from the same log.
    # Reference: https://github.com/martinskeem/powerbi-powershell
    # [Unverified] ProviderName "On-premises data gateway" is the confirmed
    # provider name used by the gateway service for Application log entries.
    # Validate in Phase 5 with: Get-WinEvent -ListProvider "*gateway*"
    # ---------------------------------------------------------------------------
    try {
        Write-Verbose "Querying Application log for gateway provider events..."

        $appFilter = @{
            LogName   = 'Application'
            StartTime = $sinceUtc
            EndTime   = $collectedAtUtc
            Level     = $levelValues
        }

        # Note: Get-WinEvent -FilterHashtable does not support ProviderName in all
        # PS versions. We filter by provider post-query for compatibility.
        # Array-wrap the pipeline: under Set-StrictMode -Version Latest, a pipeline
        # that emits nothing assigns $null, and $null.Count THROWS. @(...) forces an
        # array so .Count is always valid (0 when empty).
        $appEvents = @(Get-WinEvent -FilterHashtable $appFilter -ErrorAction Stop |
                Where-Object { $_.ProviderName -match "gateway|PBIEgw|OnPremises" })

        foreach ($evt in $appEvents) {
            $allEvents += Convert-GatewayEvent -EventRecord $evt -Channel 'Application' -Source 'Application_GatewayProvider'
        }
        Write-Verbose "Found $($appEvents.Count) Application log gateway events"
    }
    catch {
        if ($_.FullyQualifiedErrorId -like "NoMatchingEventsFound*" -or $_.Exception.Message -like "*No events were found*") {
            Write-Verbose "No Application log gateway events found in window"
        }
        else {
            $errMsg = "Application log query failed: $_"
            Write-Warning $errMsg
            $collectionErrors += $errMsg
        }
    }

    # ---------------------------------------------------------------------------
    # System log -- Service Control Manager events for gateway service
    # EventId 7034: Service terminated unexpectedly
    # EventId 7031: Service terminated and will be restarted
    # EventId 7036: Service entered running/stopped state
    # [Unverified] These SCM Event IDs are standard Windows but filtering
    #              by ServiceName in Message requires string match (fragile).
    # ---------------------------------------------------------------------------
    try {
        Write-Verbose "Querying System log for SCM service events..."

        $scmFilter = @{
            LogName   = 'System'
            Id        = @(7034, 7031, 7036)
            StartTime = $sinceUtc
            EndTime   = $collectedAtUtc
        }

        # Note: Get-WinEvent -FilterHashtable with Id array syntax requires PS 5.1+
        # Array-wrap (see note above): empty pipeline -> $null -> $null.Count throws.
        $sysEvents = @(Get-WinEvent -FilterHashtable $scmFilter -ErrorAction Stop |
                Where-Object { $_.Message -match $GatewayServiceName -or $_.Message -match "gateway" })

        foreach ($evt in $sysEvents) {
            $allEvents += Convert-GatewayEvent -EventRecord $evt -Channel 'System' -Source 'System_SCM_GatewayService'
        }
        Write-Verbose "Found $($sysEvents.Count) System SCM gateway service events"
    }
    catch {
        if ($_.FullyQualifiedErrorId -like "NoMatchingEventsFound*" -or $_.Exception.Message -like "*No events were found*") {
            Write-Verbose "No System SCM gateway events found in window"
        }
        else {
            $errMsg = "System log SCM query failed: $_"
            Write-Warning $errMsg
            $collectionErrors += $errMsg
        }
    }

    # ---------------------------------------------------------------------------
    # Stage only newly observed identities, and advance only after a clean scan.
    # ---------------------------------------------------------------------------
    $newEvents = @()
    if ($collectionErrors.Count -eq 0) {
        foreach ($record in $allEvents) {
            $time = Convert-EventCheckpointUtc $record.TimeCreated
            if ($time -lt $sinceUtc -or $time -gt $collectedAtUtc) { continue }
            if ($seen.ContainsKey($record.EventKey)) { continue }
            $newEvents += $record
            $seen[$record.EventKey] = @{EventKey=$record.EventKey; TimeCreated=$record.TimeCreated}
        }
    }
    $output = @{
        CollectedAtUtc=$collectedAtUtc.ToString('o'); GatewayHostName=$gatewayHostName
        EventCount=$newEvents.Count; CollectionErrors=$collectionErrors; Events=$newEvents
    }
    $timestamp = $collectedAtUtc.ToString('yyyyMMdd_HHmmss_fffffff')
    $fileName = "event_log_${timestamp}_$([guid]::NewGuid().ToString('N')).json"
    $payloadJson = $output | ConvertTo-Json -Depth 10
    if ($collectionErrors.Count -eq 0) {
        # Keep all identities that can appear in the NEXT overlapping read.
        # Overlap is fixed in the checkpoint; changing it needs reviewed migration.
        $retentionFloor = $collectedAtUtc.AddMinutes(-$OverlapMinutes)
        $retained = @($seen.Values | Where-Object { (Convert-EventCheckpointUtc $_.TimeCreated) -ge $retentionFloor } | Sort-Object EventKey)
        $next = @{CheckpointVersion=2; LastProcessedUtc=$collectedAtUtc.ToString('o'); FirstEligibleUtc=$first.ToString('o');
            CompletedEvents=$retained; OverlapMinutes=$OverlapMinutes; GatewayHostName=$gatewayHostName}
        $pending = @{FileName=$fileName; PayloadJson=$payloadJson; CheckpointJson=($next | ConvertTo-Json -Depth 8)}
        Write-AtomicEventText $journalPath ($pending | ConvertTo-Json -Depth 8)
        $null = Complete-EventPublication $pending
    } else {
        # Never stage partial data or advance past an unread channel. A failed initial
        # read has already persisted its original scan floor.
        Write-AtomicEventText (Join-Path $OutputPath $fileName) $payloadJson
        Write-Warning "Not advancing watermark: $($collectionErrors.Count) collection error(s); window will be retried."
    }
    Write-CollectorHealth -AllowEmpty -CollectorName 'Collect-EventLog' -OutputPath $OutputPath `
        -CollectionErrors $collectionErrors -CollectedAtUtc $collectedAtUtc -RecordCount $newEvents.Count
    Write-Output "Collect-EventLog: $($newEvents.Count) events written to $fileName"
} catch {
    Write-CollectorHealth -AllowEmpty -CollectorName 'Collect-EventLog' -OutputPath $OutputPath -CollectionErrors @("$_") -RecordCount 0
    throw
} finally {
    if ($null -ne $lock) { $lock.Dispose() }
}
