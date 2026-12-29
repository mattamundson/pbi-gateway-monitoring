# Linux-only portable Pester lane. All inputs are temp-file or process fixtures.
[CmdletBinding()]
param([string]$ResultPath = '')
if (-not $IsLinux) { throw 'Portable audit is Linux-only; use the Windows Pester job on Windows.' }
$ErrorActionPreference = 'Stop'
$env:COMPUTERNAME = 'GW-AUDIT'
Push-Location (Join-Path $PSScriptRoot '../../..')
try {
    Import-Module Pester -RequiredVersion 6.0.0 -Force
    $cfg = New-PesterConfiguration
    $cfg.Run.Path = @('starter/tests/collectors/Collect-GatewayLogs.Tests.ps1',
        'starter/tests/collectors/GatewayVersion.Tests.ps1',
        'starter/tests/collectors/Collect-MashupProcesses.Tests.ps1')
    $cfg.Run.PassThru = $true
    $cfg.Output.Verbosity = 'Detailed'
    if ($ResultPath) { $cfg.TestResult.Enabled = $true; $cfg.TestResult.OutputPath = $ResultPath }
    $result = Invoke-Pester -Configuration $cfg
    if ($result.Result -ne 'Passed' -or $result.PassedCount -eq 0 -or
        $result.SkippedCount -gt 0 -or $result.NotRunCount -gt 0) { exit 1 }
} finally {
    Pop-Location
}
