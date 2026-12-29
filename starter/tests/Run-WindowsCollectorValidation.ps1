# Shared clean Windows validation entry point. No live gateway, tenant sign-in,
# cloud deployment, registration or paid services are invoked.
[CmdletBinding()]
param(
    [switch]$InstallDependencies,
    [string]$ResultPath = (Join-Path (Get-Location) 'collector-pester.xml')
)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
if (-not $IsWindows) { throw 'Native collector validation requires Windows, not WSL/Linux.' }
$ResultPath = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($ResultPath)
. (Join-Path $PSScriptRoot '../collectors/CollectorModuleVersions.ps1')
$lock = Get-CollectorModuleLock
$packages = @(@{Name='Pester';Version=$lock.Pester}) + @($lock.Gateway) + @($lock.PowerBI)
$originalPath = $env:PSModulePath
try {
    if ($InstallDependencies) {
        # Do not modify the workstation's installed modules or trust settings.
        # Save exact packages into a fresh directory; the checked-in lock lists
        # their dependencies explicitly, so dependency resolution cannot drift.
        Get-Command Save-PSResource -ErrorAction Stop | Out-Null
        $gallery = Get-PSResourceRepository -Name PSGallery -ErrorAction Stop
        $galleryUri = [uri]$gallery.Uri
        if ($galleryUri.Scheme -ne 'https' -or $galleryUri.Host -notin @('www.powershellgallery.com','powershellgallery.com')) {
            throw 'PSGallery registration does not point to the official HTTPS PowerShell Gallery.'
        }
        foreach ($pkg in $packages) {
            if (Get-Module -Name $pkg.Name) { throw "Start with pwsh -NoProfile; $($pkg.Name) is already loaded." }
        }
        $moduleRoot = Join-Path ([IO.Path]::GetTempPath()) "gwmon-modules-$([guid]::NewGuid().ToString('N'))"
        New-Item -ItemType Directory -Path $moduleRoot | Out-Null
        foreach ($pkg in $packages) {
            Save-PSResource -Name $pkg.Name -Version $pkg.Version -Repository PSGallery -Path $moduleRoot `
                -SkipDependencyCheck -TrustRepository -ErrorAction Stop
        }
        $env:PSModulePath = $moduleRoot + [IO.Path]::PathSeparator + (Join-Path $PSHOME 'Modules')
        Write-Information "Isolated dependency directory (can remove after this process exits): $moduleRoot" -InformationAction Continue
    }
    Import-LockedCollectorModuleSet -Group Gateway
    Import-LockedCollectorModuleSet -Group PowerBI
    Import-Module Pester -RequiredVersion ([version]$lock.Pester) -Global -ErrorAction Stop
    foreach ($pkg in $packages) {
        $loaded = @(Get-Module -Name $pkg.Name)
        if ($loaded.Count -ne 1 -or $loaded[0].Version -ne [version]$pkg.Version) {
            throw "Module version mismatch for $($pkg.Name)."
        }
        Write-Information "$($pkg.Name) $($pkg.Version)" -InformationAction Continue
    }
    # Resolve actual Windows commands and vendor commands; no calls to vendor APIs.
    $requiredCommands = [ordered]@{
        'Get-WinEvent' = @('FilterHashtable')
        'Get-Counter' = @('Counter','SampleInterval','MaxSamples')
        'Get-CimInstance' = @('ClassName','Filter')
        'Get-PSDrive' = @('PSProvider')
        'Test-Connection' = @('ComputerName','Count')
        'Connect-DataGatewayServiceAccount' = @('TenantId','ApplicationId','ClientSecret')
        'Disconnect-DataGatewayServiceAccount' = @()
        'Get-DataGatewayAvailableUpdates' = @()
        'Get-DataGatewayCluster' = @('Scope')
        'Get-DataGatewayClusterDatasource' = @('GatewayClusterId')
        'Get-DataGatewayClusterDatasourceStatus' = @('GatewayClusterId','GatewayClusterDatasourceId')
        'Connect-PowerBIServiceAccount' = @('ServicePrincipal','Credential','Tenant')
        'Disconnect-PowerBIServiceAccount' = @()
        'Get-PowerBIDataset' = @('Scope')
        'Invoke-PowerBIRestMethod' = @('Url','Method')
    }
    foreach ($command in $requiredCommands.GetEnumerator()) {
        Assert-CollectorCommand -Name $command.Key -Parameters $command.Value
    }
    # Native read-only probes: do not print event contents or contact a gateway.
    $logs = @(Get-WinEvent -ListLog Application,System -ErrorAction Stop)
    if ($logs.Count -ne 2) { throw 'Application and System log metadata must both be accessible.' }
    if (@(Get-PSDrive -PSProvider FileSystem).Count -eq 0) { throw 'No native filesystem drives found.' }
    Write-Information "Native Windows compatibility probes passed (log metadata and filesystem)." -InformationAction Continue

    $cfg = New-PesterConfiguration
    $cfg.Run.Path = (Join-Path $PSScriptRoot 'collectors')
    $cfg.Run.PassThru = $true
    $cfg.Output.Verbosity = 'Detailed'
    $cfg.TestResult.Enabled = $true
    $cfg.TestResult.OutputPath = $ResultPath
    $r = Invoke-Pester -Configuration $cfg
    if ($null -eq $r -or $r.Result -ne 'Passed' -or $r.TotalCount -eq 0 -or $r.PassedCount -eq 0 -or
        $r.FailedCount -gt 0 -or $r.NotRunCount -gt 0 -or $r.SkippedCount -gt 0 -or $r.InconclusiveCount -gt 0) {
        throw 'Collector Pester tests failed or were incomplete.'
    }
    $suites = @('Collect-DiskSpool.Tests.ps1','Collect-EventLog.Tests.ps1','Collect-GatewayLogs.Tests.ps1',
        'Collect-MashupProcesses.Tests.ps1','Collect-NetworkMetrics.Tests.ps1','Collect-RefreshHistory.Tests.ps1',
        'GatewayVersion.Tests.ps1','Get-GatewayInventory.Tests.ps1')
    foreach ($suite in $suites) {
        $container = @($r.Containers | Where-Object { (Split-Path $_.Name -Leaf) -eq $suite })
        if ($container.Count -ne 1 -or $container[0].PassedCount -eq 0) { throw "Required suite $suite did not execute." }
    }
    Write-Information "Native Windows Pester: $($r.PassedCount) passed, $($r.FailedCount) failed; report: $ResultPath" -InformationAction Continue
} finally {
    $env:PSModulePath = $originalPath
}
