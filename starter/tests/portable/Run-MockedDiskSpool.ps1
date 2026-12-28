[CmdletBinding()]
param([string]$ResultPath = '')
if (-not $IsLinux) { throw 'Portable audit is Linux-only; use the Windows Pester job on Windows.' }
$env:COMPUTERNAME = 'GW-AUDIT'
Push-Location (Join-Path $PSScriptRoot '../../..')
# Isolated Linux audit only: synthetic Windows drive qualifier and CIM command
# name for Pester mocks. No real Windows system or gateway is represented.
$ErrorActionPreference = "Stop"
$env:SystemDrive = "C:"
$driveRoot = Join-Path ([System.IO.Path]::GetTempPath()) ("gwmon_fake_drive_" + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory $driveRoot | Out-Null
New-PSDrive -Name C -PSProvider FileSystem -Root $driveRoot -Scope Global | Out-Null
function global:Get-CimInstance { [CmdletBinding()] param($ClassName,$Filter) throw 'Unmocked CIM blocked in local audit' }
# Retain the real cmdlet for all other calls; the collector sees a synthetic
# drive letter for absolute Linux temp directories in the test fixtures.
function global:Split-Path {
    [CmdletBinding(DefaultParameterSetName='Parent')]
    param(
      [Parameter(Position=0,ParameterSetName='Parent')][Parameter(Position=0,ParameterSetName='Path')][string[]]$Path,
      [Parameter(ParameterSetName='Path')][switch]$Qualifier,
      [Parameter(ParameterSetName='Parent')][switch]$Parent,
      [Parameter(ParameterSetName='Path')][switch]$Leaf,
      [Parameter(ParameterSetName='Path')][switch]$LeafBase,
      [Parameter(ParameterSetName='Path')][switch]$Extension,
      [Parameter(ParameterSetName='Path')][switch]$IsAbsolute,
      [Parameter(ParameterSetName='Path')][switch]$NoQualifier,
      [Parameter(ParameterSetName='Literal')][string[]]$LiteralPath,
      [switch]$Resolve
    )
    if ($Qualifier -and $Path.Count -eq 1 -and $Path[0].StartsWith('/')) { return 'C:' }
    Microsoft.PowerShell.Management\Split-Path @PSBoundParameters
}
try {
    Import-Module Pester -RequiredVersion 6.0.0
    $c=New-PesterConfiguration
    $c.Run.Path="starter/tests/collectors/Collect-DiskSpool.Tests.ps1"
    $c.Run.PassThru=$true
    $c.Output.Verbosity="Detailed"
    if ($ResultPath) { $c.TestResult.Enabled=$true; $c.TestResult.OutputPath=$ResultPath }
    $r=Invoke-Pester -Configuration $c
    if($r.Result -ne 'Passed' -or $r.PassedCount -eq 0 -or $r.SkippedCount -gt 0 -or $r.NotRunCount -gt 0){exit 1}
} finally {
    Remove-PSDrive C -Force -ErrorAction SilentlyContinue
    Remove-Item $driveRoot -Recurse -Force -ErrorAction SilentlyContinue
    Pop-Location
}
