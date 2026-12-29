#requires -Version 7
<#
.SYNOPSIS
    Local PSScriptAnalyzer lint for the kit's PowerShell scripts.

.DESCRIPTION
    Runs PSScriptAnalyzer over scripts, collectors, deployment helpers and the Windows runner using
    PSScriptAnalyzerSettings.psd1. Use this instead of (or alongside) the CI
    workflow — handy when no GitHub Actions runner is available.

    Installs PSScriptAnalyzer for the current user if it's missing.
    Exits 1 if any Error-severity finding is present (warnings are reported
    but non-blocking), so it can also gate a pre-commit hook.

.PARAMETER Path
    Optional file or folder to scan. Defaults to the same paths as CI.

.PARAMETER FailOnWarning
    Also fail (exit 1) on Warning-severity findings, not just Errors.

.EXAMPLE
    pwsh ./scripts/lint.ps1

.EXAMPLE
    pwsh ./scripts/lint.ps1 -FailOnWarning
#>
[CmdletBinding()]
param(
    [string] $Path,
    [switch] $FailOnWarning
)

$ErrorActionPreference = "Stop"

# Resolve paths relative to the repo root (this script lives in ./scripts)
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Definition
$repoRoot  = Split-Path -Parent $scriptDir
$settings = Join-Path $repoRoot "PSScriptAnalyzerSettings.psd1"
$version = [version]'1.24.0'
if (-not (Get-Module -ListAvailable -Name PSScriptAnalyzer | Where-Object Version -EQ $version)) {
    Install-Module -Name PSScriptAnalyzer -RequiredVersion $version -Scope CurrentUser -Force
}
Import-Module PSScriptAnalyzer -RequiredVersion $version -ErrorAction Stop

$targets = if ($Path) { $Path } else {
    'scripts', 'starter/collectors', 'starter/deploy', 'starter/tests/Run-WindowsCollectorValidation.ps1' |
        ForEach-Object { Join-Path $repoRoot $_ }
}
$results = foreach ($target in $targets) {
    if (-not (Test-Path -LiteralPath $target)) { throw "Missing analysis target $target" }
    Write-Host "Analyzing $target ..."
    Invoke-ScriptAnalyzer -Path $target -Recurse -Settings $settings -ErrorAction Stop
}

if (-not $results) {
    Write-Host "No issues found." -ForegroundColor Green
    exit 0
}

$results |
    Sort-Object Severity, ScriptName, Line |
    Format-Table -AutoSize Severity, ScriptName, Line, RuleName, Message |
    Out-String | Write-Host

$errors   = @($results | Where-Object Severity -eq 'Error')
$warnings = @($results | Where-Object Severity -eq 'Warning')
Write-Host ("Summary: {0} error(s), {1} warning(s), {2} info." -f `
    $errors.Count, $warnings.Count, @($results | Where-Object Severity -eq 'Information').Count) -ForegroundColor Gray

if ($errors.Count -gt 0)               { Write-Host "FAIL: error-severity findings present." -ForegroundColor Red; exit 1 }
if ($FailOnWarning -and $warnings.Count -gt 0) { Write-Host "FAIL: warnings present (-FailOnWarning)." -ForegroundColor Red; exit 1 }
Write-Host "PASS." -ForegroundColor Green
exit 0
