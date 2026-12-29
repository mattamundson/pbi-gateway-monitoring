# =============================================================================
# Collect-EventLog.Tests.ps1  |  roadmap T11
#
# Get-WinEvent is mocked with -ParameterFilter on LogName so the Application and
# System queries can be independently controlled. Real Get-WinEvent semantics
# are preserved in the mocks: a THROW for "no events were found" is benign (the
# collector catches it by message text, matching live Get-WinEvent behavior),
# any other throw is a real collection failure.
# =============================================================================

BeforeAll {
    $script:TestGatewayHostName = $env:COMPUTERNAME
    if ([string]::IsNullOrWhiteSpace($script:TestGatewayHostName)) {
        $script:TestGatewayHostName = [Environment]::MachineName
    }
    $script:Collector = (Resolve-Path (Join-Path $PSScriptRoot '..\..\collectors\Collect-EventLog.ps1')).Path
    $script:OutRoot = Join-Path ([System.IO.Path]::GetTempPath()) "gwmon_pester_$([guid]::NewGuid().ToString('N').Substring(0,8))"
    [System.IO.Directory]::CreateDirectory($script:OutRoot) | Out-Null

    function New-FakeEvent {
        param([int]$Id = 7034, [string]$Provider = 'On-premises data gateway', [string]$Message = 'gateway service crashed', [string]$Level = 'Error', [long]$RecordId = 1, [datetime]$When = (Get-Date).ToUniversalTime().AddSeconds(-10))
        [pscustomobject]@{
            TimeCreated      = $When
            RecordId         = $RecordId
            Id               = $Id
            LevelDisplayName = $Level
            ProviderName     = $Provider
            Message          = $Message
        }
    }

    function Invoke-Collector {
        param([hashtable]$Params = @{})
        $out = Join-Path $script:OutRoot ([guid]::NewGuid().ToString('N').Substring(0, 8))
        [System.IO.Directory]::CreateDirectory($out) | Out-Null
        $splat = @{ OutputPath = $out } + $Params
        & $script:Collector @splat -WarningAction SilentlyContinue | Out-Null
        $file = [System.IO.Directory]::GetFiles($out, 'event_log_*.json') | Select-Object -First 1
        if (-not $file) { throw "collector produced no output file in $out" }
        return @{
            Result    = ([System.IO.File]::ReadAllText($file) | ConvertFrom-Json)
            OutputDir = $out
        }
    }

    function Get-Watermark {
        param([string]$OutputDir)
        $p = Join-Path $OutputDir 'watermark_event_log.json'
        if (-not (Test-Path $p)) { return $null }
        return (Get-Content $p -Raw | ConvertFrom-Json)
    }

    function Get-ErrorCount {
        param($Result)
        if ($null -eq $Result.CollectionErrors) { return 0 }
        return @($Result.CollectionErrors).Count
    }
}

AfterAll {
    Remove-Variable GW_EVENT_TEST_TIMESTAMP,GW_EVENT_TEST_SECOND_PASS,GW_EVENT_TEST_HOST_FALLBACK_TIMESTAMP -Scope Global -ErrorAction SilentlyContinue
    if (Test-Path $script:OutRoot) { Remove-Item $script:OutRoot -Recurse -Force -ErrorAction SilentlyContinue }
}

Describe 'Collect-EventLog' {

    Context 'happy path' {

        It 'collects Application log gateway events and System SCM events' {
            Mock -CommandName Get-WinEvent -ParameterFilter { $FilterHashtable.LogName -eq 'Application' } -MockWith {
                @(New-FakeEvent -Id 1000 -Provider 'On-premises data gateway' -Message 'started')
            }
            Mock -CommandName Get-WinEvent -ParameterFilter { $FilterHashtable.LogName -eq 'System' } -MockWith {
                @(New-FakeEvent -Id 7034 -Provider 'Service Control Manager' -Message 'The PBIEgwService service terminated unexpectedly')
            }

            $r = (Invoke-Collector).Result
            $r.EventCount | Should -Be 2
            ($r.Events | Where-Object { $_.LogName -eq 'Application' }).Count | Should -Be 1
            ($r.Events | Where-Object { $_.LogName -eq 'System' }).Count | Should -Be 1
        }

        It 'keeps host identity and deduplication when COMPUTERNAME is absent' {
            $original = $env:COMPUTERNAME
            $hostName = [Environment]::MachineName
            $global:GW_EVENT_TEST_HOST_FALLBACK_TIMESTAMP = (Get-Date).ToUniversalTime().AddSeconds(-10)
            Mock Get-WinEvent -ParameterFilter { $FilterHashtable.LogName -eq 'System' } { @() }
            Mock Get-WinEvent -ParameterFilter { $FilterHashtable.LogName -eq 'Application' } {
                New-FakeEvent -RecordId 200 -When $global:GW_EVENT_TEST_HOST_FALLBACK_TIMESTAMP
            }
            try {
                Remove-Item Env:COMPUTERNAME -ErrorAction SilentlyContinue
                $first = Invoke-Collector
                $first.Result.EventCount | Should -Be 1
                $first.Result.Events[0].GatewayHostName | Should -Be $hostName
                (Get-Watermark -OutputDir $first.OutputDir).GatewayHostName | Should -Be $hostName
                $health = Get-ChildItem -LiteralPath $first.OutputDir -Filter 'collector_health_*.json'
                (Get-Content -LiteralPath $health.FullName -Raw | ConvertFrom-Json).GatewayHostName | Should -Be $hostName
                $env:COMPUTERNAME = $hostName
                & $script:Collector -OutputPath $first.OutputDir -WarningAction SilentlyContinue | Out-Null
                $files = Get-ChildItem -LiteralPath $first.OutputDir -Filter 'event_log_*.json'
                $events = @($files | ForEach-Object { (Get-Content -LiteralPath $_.FullName -Raw | ConvertFrom-Json).Events })
                $events.Count | Should -Be 1
            } finally {
                $env:COMPUTERNAME = $original
            }
        }

        It 'filters out System log events that do not mention the gateway service' {
            Mock -CommandName Get-WinEvent -ParameterFilter { $FilterHashtable.LogName -eq 'Application' } -MockWith { @() }
            Mock -CommandName Get-WinEvent -ParameterFilter { $FilterHashtable.LogName -eq 'System' } -MockWith {
                @(New-FakeEvent -Id 7034 -Provider 'Service Control Manager' -Message 'The Print Spooler service terminated unexpectedly')
            }

            $r = (Invoke-Collector).Result
            $r.EventCount | Should -Be 0
        }

        It 'treats "no events were found" as a benign empty result, not an error' {
            Mock -CommandName Get-WinEvent -MockWith { throw 'No events were found that match the specified selection criteria.' }

            $r = (Invoke-Collector).Result
            $r.EventCount | Should -Be 0
            (Get-ErrorCount $r) | Should -Be 0
        }
    }

    Context 'watermark integrity (T10-class regression)' {

        It 'advances the watermark after a clean run' {
            Mock -CommandName Get-WinEvent -MockWith { @() }
            $before = (Get-Date).ToUniversalTime()

            $run = Invoke-Collector
            $wm = Get-Watermark -OutputDir $run.OutputDir
            $wm | Should -Not -BeNullOrEmpty
            ([datetime]$wm.LastProcessedUtc) | Should -BeGreaterOrEqual $before
        }

        It 'does NOT advance the watermark when both log queries fail with a real error' {
            # A persistent failure (permissions revoked, log corrupted, etc) must
            # not silently swallow the time window it failed to cover. Advancing
            # the watermark here means those events are gone forever with no
            # retry -- the collector would report success while data quietly
            # disappeared. Same failure shape as the Collect-GatewayLogs fix:
            # never update the watermark for a window that was not actually read.
            Mock -CommandName Get-WinEvent -MockWith { throw [System.UnauthorizedAccessException]::new('Access to the event log is denied.') }

            $run = Invoke-Collector -Params @{ LookbackMinutes = 5 }
            (Get-ErrorCount $run.Result) | Should -BeGreaterThan 0

            $wmPath = Join-Path $run.OutputDir 'watermark_event_log.json'
            if (Test-Path $wmPath) {
                $wm = Get-Content $wmPath -Raw | ConvertFrom-Json
                # The watermark must still point at (collection time - lookback),
                # i.e. it was never moved forward past the failed window.
                ([datetime]$wm.LastProcessedUtc) | Should -BeLessThan ((Get-Date).ToUniversalTime().AddMinutes(-4)) -Because `
                    'a watermark advanced past a failed collection window permanently loses those events'
            }
        }

        It 'does NOT advance the watermark on a PARTIAL failure (System log fails, Application log succeeds)' {
            Mock -CommandName Get-WinEvent -ParameterFilter { $FilterHashtable.LogName -eq 'Application' } -MockWith { @() }
            Mock -CommandName Get-WinEvent -ParameterFilter { $FilterHashtable.LogName -eq 'System' } -MockWith {
                throw [System.UnauthorizedAccessException]::new('Access to the System event log is denied.')
            }

            $run = Invoke-Collector -Params @{ LookbackMinutes = 5 }
            (Get-ErrorCount $run.Result) | Should -BeGreaterThan 0

            $wmPath = Join-Path $run.OutputDir 'watermark_event_log.json'
            if (Test-Path $wmPath) {
                $wm = Get-Content $wmPath -Raw | ConvertFrom-Json
                ([datetime]$wm.LastProcessedUtc) | Should -BeLessThan ((Get-Date).ToUniversalTime().AddMinutes(-4)) -Because `
                    'both log sources share one watermark; a partial failure must not advance it, or the failed source''s window is silently skipped next run too'
            }
        }
    }

    Context 'bounded overlap and durable record identity' {
        It 'recovers late events inside the overlap and suppresses repeat observations across restarts' {
            $out = Join-Path $script:OutRoot ([guid]::NewGuid().ToString('N'))
            $global:GW_EVENT_TEST_TIMESTAMP = (Get-Date).ToUniversalTime().AddMinutes(-2)
            $global:GW_EVENT_TEST_SECOND_PASS = $false
            Mock Get-WinEvent -ParameterFilter { $FilterHashtable.LogName -eq 'System' } { @() }
            Mock Get-WinEvent -ParameterFilter { $FilterHashtable.LogName -eq 'Application' } {
                $records = @(New-FakeEvent -RecordId 101 -When $global:GW_EVENT_TEST_TIMESTAMP)
                if ($global:GW_EVENT_TEST_SECOND_PASS) { $records += New-FakeEvent -RecordId 102 -When $global:GW_EVENT_TEST_TIMESTAMP }
                $records | Where-Object { $_.TimeCreated -ge $FilterHashtable.StartTime -and $_.TimeCreated -le $FilterHashtable.EndTime }
            }
            & $script:Collector -OutputPath $out -WarningAction SilentlyContinue | Out-Null
            $first = Get-ChildItem $out -Filter 'event_log_*.json' | Select-Object -First 1
            (Get-Content $first.FullName -Raw | ConvertFrom-Json).EventCount | Should -Be 1
            $global:GW_EVENT_TEST_SECOND_PASS = $true
            & $script:Collector -OutputPath $out -WarningAction SilentlyContinue | Out-Null
            & $script:Collector -OutputPath $out -WarningAction SilentlyContinue | Out-Null
            $events = @(Get-ChildItem $out -Filter 'event_log_*.json' | ForEach-Object { (Get-Content $_.FullName -Raw | ConvertFrom-Json).Events })
            $events.Count | Should -Be 2
            @($events.EventRecordId | Sort-Object) | Should -Be @(101,102)
            @($events.EventKey | Select-Object -Unique).Count | Should -Be 2
        }

        It 'does not merge records with the same identifier from distinct channels or a later generation' {
            $global:GW_EVENT_TEST_TIMESTAMP = (Get-Date).ToUniversalTime().AddMinutes(-2)
            Mock Get-WinEvent -ParameterFilter { $FilterHashtable.LogName -eq 'Application' } {
                @(New-FakeEvent -RecordId 15 -When $global:GW_EVENT_TEST_TIMESTAMP
                  New-FakeEvent -RecordId 15 -When ($global:GW_EVENT_TEST_TIMESTAMP.AddSeconds(1)))
            }
            Mock Get-WinEvent -ParameterFilter { $FilterHashtable.LogName -eq 'System' } {
                New-FakeEvent -RecordId 15 -When $global:GW_EVENT_TEST_TIMESTAMP -Provider 'Service Control Manager'
            }
            $r = (Invoke-Collector).Result
            $r.EventCount | Should -Be 3
            @($r.Events.EventKey | Select-Object -Unique).Count | Should -Be 3
        }

        It 'refuses to migrate a legacy timestamp-only checkpoint without explicit replay approval' {
            $out = Join-Path $script:OutRoot ([guid]::NewGuid().ToString('N'))
            New-Item -ItemType Directory -Path $out | Out-Null
            @{ LastProcessedUtc = (Get-Date).ToUniversalTime().AddMinutes(-5).ToString('o') } |
                ConvertTo-Json | Set-Content (Join-Path $out 'watermark_event_log.json')
            Mock Get-WinEvent { @() }
            { & $script:Collector -OutputPath $out } | Should -Throw '*legacy*'
            @(Get-ChildItem $out -Filter 'event_log_*.json').Count | Should -Be 0
        }

        It 'uses the PowerShell working directory for relative output including health' {
            Mock Get-WinEvent { @() }
            Push-Location $script:OutRoot
            try {
                $dir = [guid]::NewGuid().ToString('N')
                & $script:Collector -OutputPath $dir | Out-Null
                @(Get-ChildItem -LiteralPath $dir -Filter 'collector_health_*.json').Count | Should -Be 1
                (Get-Watermark -OutputDir $dir).CheckpointVersion | Should -Be 2
            } finally { Pop-Location }
        }

        It 'refuses to commit when a pending payload loses an in-window identity' {
            Mock Get-WinEvent -ParameterFilter { $FilterHashtable.LogName -eq 'Application' } { New-FakeEvent }
            Mock Get-WinEvent -ParameterFilter { $FilterHashtable.LogName -eq 'System' } { @() }
            $run = Invoke-Collector
            $out = $run.OutputDir
            $wm = Join-Path $out 'watermark_event_log.json'
            $next = Get-Watermark -OutputDir $out
            $next.CompletedEvents.Count | Should -Be 1
            $next.CompletedEvents = @()
            $payload = Get-Content -LiteralPath (Get-ChildItem $out -Filter 'event_log_*.json').FullName -Raw
            Remove-Item -LiteralPath $wm
            $pending = Join-Path $out 'pending_event_log.json'
            @{FileName='event_log_bad.json'; PayloadJson=$payload; CheckpointJson=($next | ConvertTo-Json -Depth 8)} |
                ConvertTo-Json -Depth 8 | Set-Content -LiteralPath $pending
            { & $script:Collector -OutputPath $out } | Should -Throw '*identity*'
            Test-Path $pending | Should -BeTrue
            Test-Path $wm | Should -BeFalse
            Test-Path (Join-Path $out 'event_log_bad.json') | Should -BeFalse
        }

        It 'rejects a stale publication journal instead of rolling a newer checkpoint backward' {
            $out = Join-Path $script:OutRoot ([guid]::NewGuid().ToString('N'))
            New-Item -ItemType Directory -Path $out | Out-Null
            $older = (Get-Date).ToUniversalTime().AddMinutes(-2).ToString('o')
            $newer = (Get-Date).ToUniversalTime().AddMinutes(-1).ToString('o')
            $state = @{ CheckpointVersion=2; LastProcessedUtc=$newer; FirstEligibleUtc=$older; CompletedEvents=@(); OverlapMinutes=15; GatewayHostName=$script:TestGatewayHostName }
            $state | ConvertTo-Json -Depth 8 | Set-Content (Join-Path $out 'watermark_event_log.json')
            $state.LastProcessedUtc = $older
            $payload = @{ CollectedAtUtc=$older; GatewayHostName=$script:TestGatewayHostName; EventCount=0; CollectionErrors=@(); Events=@() } | ConvertTo-Json -Depth 8
            @{ FileName='event_log_stale.json'; PayloadJson=$payload; CheckpointJson=($state | ConvertTo-Json -Depth 8) } |
                ConvertTo-Json -Depth 8 | Set-Content (Join-Path $out 'pending_event_log.json')
            Mock Get-WinEvent { throw 'A stale journal must not query a new window' }
            { & $script:Collector -OutputPath $out } | Should -Throw '*stale*'
            ([datetime](Get-Watermark -OutputDir $out).LastProcessedUtc).ToUniversalTime().Ticks | Should -Be ([datetime]$newer).ToUniversalTime().Ticks
            Test-Path (Join-Path $out 'event_log_stale.json') | Should -BeFalse
        }

        It 'recovers a pending publication with identical bytes before attempting another read' {
            $out = Join-Path $script:OutRoot ([guid]::NewGuid().ToString('N'))
            New-Item -ItemType Directory -Path $out | Out-Null
            $now = (Get-Date).ToUniversalTime().ToString('o')
            $payload = @{ CollectedAtUtc=$now; GatewayHostName=$script:TestGatewayHostName; EventCount=0; CollectionErrors=@(); Events=@() } | ConvertTo-Json -Depth 8
            $next = @{ CheckpointVersion=2; LastProcessedUtc=$now; FirstEligibleUtc=$now; CompletedEvents=@(); OverlapMinutes=15; GatewayHostName=$script:TestGatewayHostName } | ConvertTo-Json -Depth 8
            @{ FileName='event_log_recovery.json'; PayloadJson=$payload; CheckpointJson=$next } |
                ConvertTo-Json -Depth 8 | Set-Content (Join-Path $out 'pending_event_log.json')
            Mock Get-WinEvent { throw 'A recovery run must not query a new window' }
            & $script:Collector -OutputPath $out -WarningAction SilentlyContinue | Out-Null
            [IO.File]::ReadAllText((Join-Path $out 'event_log_recovery.json')) | Should -BeExactly $payload
            (Get-Watermark -OutputDir $out).CheckpointVersion | Should -Be 2
            Test-Path (Join-Path $out 'pending_event_log.json') | Should -BeFalse
        }
    }

    Context 'output contract' {

        It 'emits every field the bronze ingest contract expects, and writes the health sidecar' {
            Mock -CommandName Get-WinEvent -MockWith { @() }
            $run = Invoke-Collector
            foreach ($f in 'CollectedAtUtc', 'GatewayHostName', 'EventCount', 'CollectionErrors', 'Events') {
                $run.Result.PSObject.Properties.Name | Should -Contain $f
            }
            $health = [System.IO.Directory]::GetFiles($run.OutputDir, 'collector_health_Collect-EventLog_*.json') | Select-Object -First 1
            $health | Should -Not -BeNullOrEmpty
            (Get-Content $health -Raw | ConvertFrom-Json).Status | Should -Be 'OK' -Because 'an idle event log is a successful read'
        }
    }
}
