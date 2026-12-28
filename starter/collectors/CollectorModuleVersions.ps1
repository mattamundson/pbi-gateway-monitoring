# Shared source of truth for collector runtime and Windows CI.
function Get-CollectorModuleLock {
    $lock = Get-Content -LiteralPath (Join-Path $PSScriptRoot '../config/collector-modules.json') -Raw | ConvertFrom-Json
    if ($lock.schemaVersion -ne 1 -or $PSVersionTable.PSVersion -lt [version]$lock.minimumPowerShell) {
        throw "Collector module lock requires PowerShell $($lock.minimumPowerShell) or newer."
    }
    return $lock
}

function Import-LockedCollectorModuleSet {
    [CmdletBinding()]
    param([Parameter(Mandatory)][ValidateSet('Gateway','PowerBI')][string]$Group)
    $lock = Get-CollectorModuleLock
    $modules = $lock.$Group
    # Validate every required module before importing anything or signing in.
    foreach ($module in $modules) {
        $version = [version]$module.Version
        $available = @(Get-Module -ListAvailable -Name $module.Name -ErrorAction SilentlyContinue |
            Where-Object Version -EQ $version)
        if ($available.Count -eq 0) { throw "Collector requires version $version of $($module.Name); see starter/tests/README.md." }
        $conflicting = @(Get-Module -Name $module.Name | Where-Object Version -NE $version)
        if ($conflicting.Count -gt 0) { throw "Collector requires version $version of $($module.Name); start a clean PowerShell process." }
    }
    foreach ($module in $modules) {
        Import-Module -Name $module.Name -RequiredVersion ([version]$module.Version) -Global -ErrorAction Stop
    }
    foreach ($module in $modules) {
        $loaded = @(Get-Module -Name $module.Name)
        if ($loaded.Count -ne 1 -or $loaded[0].Version -ne [version]$module.Version) {
            throw "Collector requires version $($module.Version) of $($module.Name); loaded module validation failed."
        }
    }
}
