[CmdletBinding()]
param([string]$ResultPath = '')
if (-not $IsLinux) { throw 'Portable audit is Linux-only; use the Windows Pester job on Windows.' }
$env:COMPUTERNAME = 'GW-AUDIT'
Push-Location (Join-Path $PSScriptRoot '../../..')
# Linux-only audit harness. Stub names solely to allow Pester to mock unavailable
# Windows cmdlets / service modules. Any unmocked operation throws, never calls API.
$ErrorActionPreference = 'Stop'
function global:Get-WinEvent { [CmdletBinding()] param([hashtable]$FilterHashtable) throw 'Unmocked Windows event-log operation blocked in local audit' }
function global:Get-Counter { [CmdletBinding()] param([string[]]$Counter,[int]$SampleInterval,[int]$MaxSamples) throw 'Unmocked Windows counter operation blocked in local audit' }
function global:Test-Connection { [CmdletBinding()] param([string[]]$ComputerName,[int]$Count) throw 'Unmocked network operation blocked in local audit' }
function global:Connect-DataGatewayServiceAccount { [CmdletBinding()] param($TenantId,$ApplicationId,$ClientSecret) throw 'Unmocked service operation blocked in local audit' }
function global:Disconnect-DataGatewayServiceAccount { [CmdletBinding()] param() throw 'Unmocked service operation blocked in local audit' }
function global:Get-DataGatewayAvailableUpdates { [CmdletBinding()] param() throw 'Unmocked service operation blocked in local audit' }
function global:Get-DataGatewayCluster { [CmdletBinding()] param($Scope) throw 'Unmocked service operation blocked in local audit' }
function global:Get-DataGatewayClusterDatasource { [CmdletBinding()] param($GatewayClusterId) throw 'Unmocked service operation blocked in local audit' }
function global:Get-DataGatewayClusterDatasourceStatus { [CmdletBinding()] param($GatewayClusterId,$GatewayClusterDatasourceId) throw 'Unmocked service operation blocked in local audit' }
function global:Connect-PowerBIServiceAccount { [CmdletBinding()] param([switch]$ServicePrincipal,$Credential,$Tenant) throw 'Unmocked service operation blocked in local audit' }
function global:Disconnect-PowerBIServiceAccount { [CmdletBinding()] param() throw 'Unmocked service operation blocked in local audit' }
function global:Get-PowerBIDataset { [CmdletBinding()] param($Scope) throw 'Unmocked service operation blocked in local audit' }
function global:Invoke-PowerBIRestMethod { [CmdletBinding()] param($Url,$Method) throw 'Unmocked service operation blocked in local audit' }
Import-Module Pester -RequiredVersion 6.0.0 -Force
$c = New-PesterConfiguration
$c.Run.Path = @("starter/tests/collectors/Collect-EventLog.Tests.ps1","starter/tests/collectors/Collect-NetworkMetrics.Tests.ps1","starter/tests/collectors/Collect-RefreshHistory.Tests.ps1","starter/tests/collectors/Get-GatewayInventory.Tests.ps1")
$c.Run.PassThru = $true
$c.Output.Verbosity = "Detailed"
if ($ResultPath) { $c.TestResult.Enabled = $true; $c.TestResult.OutputPath = $ResultPath }
$r = Invoke-Pester -Configuration $c
Pop-Location
if($r.Result -ne 'Passed' -or $r.PassedCount -eq 0 -or $r.SkippedCount -gt 0 -or $r.NotRunCount -gt 0){exit 1}
