# =============================================================================
# Get-GatewayInventory.ps1
# Label: [ADAPTED-FROM-SQLvariant]
#
# Pain points addressed:
#   #1  -- Gateway online/offline status (heartbeat)
#   #6  -- Fleet / multi-gateway view
#   #10 -- Credential / datasource state drift (datasource status check)
#
# Signals collected: S2 (config/datasource list), S5 (PS module inventory), S6 (REST APIs)
#
# Adapted from:
#   SQLvariant/GatewayClusters.ps1 gist (Get-DataGatewayCluster -Scope Organization):
#     https://gist.github.com/SQLvariant/fd3b77e597fc6e13118636bf0d682383
#   SQLvariant SQLServerCentral blog on DataGateway PS module:
#     https://www.sqlservercentral.com/blogs/get-the-governance-data-you-need-out-of-your-power-bi-gateways-with-powershell
#
# DataGateway PowerShell module (23 cmdlets):
#   Install-Module DataGateway
#   Documentation: https://learn.microsoft.com/en-us/powershell/module/datagateway/
#
# Known issue:
#   Get-DataGatewayInfo returns 401 Unauthorized with service principals
#   in some tenants, even with Gateway Admin role assigned.
#   Reference: https://community.fabric.microsoft.com/t5/Real-Time-Intelligence/
#     Fabric-Platform-Monitoring-accelerator-Gateways-module/m-p/4884544
#   Workaround attempted here: ensure tenant setting
#   "EnablePowerBIManagementApiForGatewayAdmins" is enabled.
#   [Assumption] This resolves the 401; unconfirmed in live environment.
#   If the 401 persists, fall back to -AsUser parameter (interactive login).
#
# [Unverified] All cmdlet calls require live environment validation (Phase 5).
#              DataGateway module version confirmed as of June 2026; cmdlet
#              parameters may change in future releases.
#
# Recommended scheduling: Windows Scheduled Task every 15 minutes.
# =============================================================================

[CmdletBinding()]
# Justification: Connect-DataGatewayServiceAccount -ClientSecret requires a
# [SecureString], and the SP secret arrives as plaintext from a Key Vault-fetched
# file at runtime. There is no encrypted-at-rest string the cmdlet accepts here
# without a machine-bound DPAPI blob (which breaks portability across gateway
# nodes). The plaintext lives only transiently in memory for the connect call.
[Diagnostics.CodeAnalysis.SuppressMessageAttribute('PSAvoidUsingConvertToSecureStringWithPlainText', '')]
param(
    [Parameter(Mandatory = $false)]
    [string]$ConfigPath = "$PSScriptRoot\..\config\config.json",

    [Parameter(Mandatory = $false)]
    [string]$OutputPath = "$PSScriptRoot\..\output",

    # If true, check datasource connection statuses (may be slow for large tenants)
    [Parameter(Mandatory = $false)]
    [bool]$CheckDatasourceStatus = $true,

    # SP credentials from Key Vault (populated at runtime)
    [Parameter(Mandatory = $false)]
    [string]$TenantId = "",
    [Parameter(Mandatory = $false)]
    [string]$ApplicationId = "",
    [Parameter(Mandatory = $false)]
    [string]$ClientSecretPath = ""   # path to Key Vault fetched secret
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot 'CollectorHealth.ps1')
$gatewayHostName = Get-CollectorHostName

if (-not (Test-Path $OutputPath)) { New-Item -ItemType Directory -Path $OutputPath | Out-Null }

$collectedAtUtc = (Get-Date).ToUniversalTime()

# ---------------------------------------------------------------------------
# Load configuration and resolve SP credentials from Key Vault
# [Assumption] SP has DataGateway.Read.All and PowerBI tenant admin roles
# ---------------------------------------------------------------------------
if (Test-Path $ConfigPath) {
    $config = Get-Content $ConfigPath -Raw | ConvertFrom-Json
    if ([string]::IsNullOrWhiteSpace($TenantId)) { $TenantId = $config.tenantId }
    if ([string]::IsNullOrWhiteSpace($ApplicationId)) { $ApplicationId = $config.applicationId }
}

# ---------------------------------------------------------------------------
# Module check
# [ADAPTED-FROM-SQLvariant] SQLvariant uses Install-Module DataGateway
# Reference: https://gist.github.com/SQLvariant/fd3b77e597fc6e13118636bf0d682383
# ---------------------------------------------------------------------------
. (Join-Path $PSScriptRoot 'CollectorModuleVersions.ps1')
Import-LockedCollectorModuleSet -Group Gateway

# ---------------------------------------------------------------------------
# Authenticate
# [ADAPTED-FROM-FPM] SP authentication pattern from FPM gateway config
# Reference: https://github.com/microsoft/fabric-toolbox/tree/main/monitoring/fabric-platform-monitoring
#
# Known 401 bug: Get-DataGatewayInfo may return 401 with SP even when
# the SP has Gateway Admin role. See header comment.
# [Unverified] The workaround below (Connect-DataGatewayServiceAccount) may
# not resolve the 401 on all tenants.
# ---------------------------------------------------------------------------
try {
    if (-not [string]::IsNullOrWhiteSpace($ClientSecretPath) -and (Test-Path $ClientSecretPath)) {
        # Read the SP client secret from file and connect via service principal.
        $clientSecretRaw = Get-Content $ClientSecretPath -Raw
        $clientSecretSS = $clientSecretRaw.Trim() | ConvertTo-SecureString -AsPlainText -Force

        Connect-DataGatewayServiceAccount -TenantId $TenantId -ApplicationId $ApplicationId `
            -ClientSecret $clientSecretSS -ErrorAction Stop
        Write-Verbose "Authenticated via service principal"
    }
    else {
        # No secret file: fall back to interactive/device-code auth.
        # [Assumption] Not suitable for scheduled tasks -- SP path is required for automation.
        Write-Warning "No client secret file found. Attempting interactive auth (not suitable for scheduled tasks)."
        Connect-DataGatewayServiceAccount -ErrorAction Stop
    }
}
catch {
    Write-Warning "DataGateway SP authentication failed: $_"
    Write-Warning "If this is a 401 error, verify that the SP has Gateway Admin role AND"
    Write-Warning "  the tenant setting 'EnablePowerBIManagementApiForGatewayAdmins' is enabled."
    Write-Warning "Reference: https://community.fabric.microsoft.com/t5/Real-Time-Intelligence/Fabric-Platform-Monitoring-accelerator-Gateways-module/m-p/4884544"
    exit 1
}

# ---------------------------------------------------------------------------
# Enumerate all gateway clusters (tenant-wide)
# [ADAPTED-FROM-SQLvariant] Core pattern from GatewayClusters.ps1 gist
# Reference: https://gist.github.com/SQLvariant/fd3b77e597fc6e13118636bf0d682383
#
# Get-DataGatewayCluster -Scope Organization returns all clusters the SP
# has visibility into via Gateway Admin permissions.
# ---------------------------------------------------------------------------
$inventoryRecords = @()
$datasourceRecords = @()
$inventoryComplete = $true
$datasourceEnumerationComplete = if ($CheckDatasourceStatus) { $true } else { $null }
$collectionErrors = @()

# ---------------------------------------------------------------------------
# Version-expiry ladder (audit gap #3 -- previously unmonitored)
# Get-DataGatewayAvailableUpdates returns the supported version ladder for the
# tenant. It needs no cluster context, so fetch it ONCE up front and use it to
# grade every node's installed version below. A gateway past its ExpiryDate is
# blocked by Microsoft and every refresh through it fails -- the most
# predictable outage in gateway ops, and nothing here watched for it.
# ---------------------------------------------------------------------------
. (Join-Path $PSScriptRoot 'GatewayVersion.ps1')
$availableVersions = @()
$latestAvailableVersion = $null
try {
    $updates = @(Get-DataGatewayAvailableUpdates -ErrorAction Stop)
    $availableVersions = @($updates | ForEach-Object { $_.GatewayInstallerVersion } |
            Where-Object { $_ })
    $latestStale = Get-GatewayVersionStaleness -InstalledVersion '0.0.0' -AvailableVersions $availableVersions
    $latestAvailableVersion = $latestStale.LatestVersion
    Write-Verbose "Available versions: $($availableVersions.Count); latest=$latestAvailableVersion"
}
catch {
    # Non-fatal: inventory still collects, staleness just degrades to 'Unknown'.
    $errMsg = "Get-DataGatewayAvailableUpdates failed; version staleness unavailable: $_"
    Write-Warning $errMsg
    $collectionErrors += $errMsg
}

try {
    Write-Verbose "Enumerating all gateway clusters (Scope: Organization)..."
    # Array-wrap so .Count is valid whether the cmdlet returns 0, 1, or many.
    $clusters = @(Get-DataGatewayCluster -Scope Organization -ErrorAction Stop)

    Write-Verbose "Found $($clusters.Count) gateway cluster(s)"

    foreach ($cluster in $clusters) {
        # ---------------------------------------------------------------------------
        # Enumerate cluster members (nodes)
        # [ADAPTED-FROM-SQLvariant] Extending the gist pattern to collect node details
        # ---------------------------------------------------------------------------
        try {
            # THE ORIGINAL CODE CALLED Get-DataGatewayClusterMember, WHICH DOES NOT
            # EXIST. Verified 2026-07-21 against DataGateway 3000.318.6: the module
            # exposes only Add-/Remove-/Restore-/Update-DataGatewayClusterMember.
            # The call threw CommandNotFoundException into the catch below, which
            # only logged -- so this collector emitted ZERO nodes and exited 0 on
            # every run it has ever made. Gateway heartbeat (pain #1), the fleet
            # view (pain #6), gold_dim_gateway and gold_gateway_health were all
            # silently empty, and nothing said so.
            #
            # No extra call is needed: Get-DataGatewayCluster already returns
            # MemberGateways (IEnumerable<MemberGateway>) on the cluster object.
            # @($null) has one element. Treat a null collection as empty
            # while preserving valid observations from a partial collection.
            $members = @()
            if ($null -ne $cluster.MemberGateways) {
                $members = @($cluster.MemberGateways)
            }

            if ($members.Count -eq 0) {
                # A cluster with no members is either a genuinely empty cluster or
                # a shape change in the API. Either way it is reportable, not
                # something to pass over in silence -- silence is what hid the bug
                # above for the entire life of this collector.
                $inventoryComplete = $false
                $errMsg = "Cluster '$($cluster.Name)' returned 0 member gateways."
                Write-Warning $errMsg
                $collectionErrors += $errMsg
            }

            foreach ($member in $members) {
                if ($null -eq $member) {
                    $inventoryComplete = $false
                    $errMsg = "Cluster '$($cluster.Name)' returned a null member gateway."
                    Write-Warning $errMsg
                    $collectionErrors += $errMsg
                    continue
                }
                # Grade this node's installed version against the supported ladder
                # and its own ExpiryDate. This is the version-expiry signal that
                # was entirely absent -- Expired / ExpiringSoon / Stale / Behind /
                # Current -- computed by the pure, unit-tested helper.
                $memberExpiry = $null
                if ($member.PSObject.Properties['ExpiryDate'] -and $member.ExpiryDate) {
                    $memberExpiry = ConvertTo-GatewayExpiryUtc $member.ExpiryDate
                    if ($null -eq $memberExpiry) { $collectionErrors += "Unrecognized expiry date for gateway $($member.Id)" }
                }
                $staleness = Get-GatewayVersionStaleness `
                    -InstalledVersion "$($member.Version)" `
                    -AvailableVersions $availableVersions `
                    -ExpiryDate $memberExpiry

                $inventoryRecords += @{
                    CollectedAtUtc         = $collectedAtUtc.ToString("o")
                    GatewayClusterId       = $cluster.Id.ToString()
                    GatewayClusterName     = $cluster.Name
                    ClusterScope           = "Organization"
                    GatewayObjectId        = $member.Id.ToString()
                    GatewayNodeName        = $member.Name
                    Status                 = $member.Status         # e.g., Live, Offline
                    Version                = $member.Version
                    # --- version lifecycle (was entirely absent) ---------------
                    # A gateway version is supported for ~6 months; past expiry
                    # Microsoft BLOCKS the gateway and every refresh through it
                    # fails. It is the most predictable outage in gateway
                    # operations and nothing here monitored it -- confirmed the
                    # hard way on 2026-07-21, when registering this very pilot
                    # failed with "Upgrade the gateway version to continue".
                    # These fields ride along on MemberGateway for free.
                    VersionStatus          = if ($member.PSObject.Properties['VersionStatus']) { $member.VersionStatus } else { $null }
                    ExpiryDate             = if ($member.PSObject.Properties['ExpiryDate']) { $member.ExpiryDate }    else { $null }
                    UpdateStatus           = if ($member.PSObject.Properties['OnPremGatewayUpdateStatus']) { "$($member.OnPremGatewayUpdateStatus)" } else { $null }
                    LastUpdateCheckUtc     = if ($member.PSObject.Properties['LastGatewayUpdateStatusCheckTime']) { $member.LastGatewayUpdateStatusCheckTime } else { $null }
                    NodeState              = if ($member.PSObject.Properties['State']) { $member.State }        else { $null }
                    # --- computed version-expiry verdict ---
                    LatestAvailableVersion = $latestAvailableVersion
                    VersionsBehind         = $staleness.VersionsBehind
                    DaysUntilExpiry        = $staleness.DaysUntilExpiry
                    VersionVerdict         = if ($member.PSObject.Properties['ExpiryDate'] -and $member.ExpiryDate -and $null -eq $memberExpiry) { 'Unknown' } else { $staleness.Verdict }   # Expired/ExpiringSoon/Stale/Behind/Current/Unknown
                    # DatasourceCount is a CLUSTER-level fact, not a node one --
                    # Datasources hangs off the cluster object, not the member.
                    DatasourceCount        = if ($cluster.PSObject.Properties['Datasources'] -and $null -ne $cluster.Datasources) { @($cluster.Datasources).Count } else { $null }
                    GatewayAnnotation      = if ($member.PSObject.Properties['Annotation']) { $member.Annotation }     else { $null }
                }
            }
        }
        catch {
            $inventoryComplete = $false
            $errMsg = "Failed to enumerate members of cluster $($cluster.Name): $_"
            Write-Warning $errMsg
            $collectionErrors += $errMsg
        }

        # ---------------------------------------------------------------------------
        # Datasource status check (for credential drift detection -- Pain #10)
        # REST: GET /gateways/{clusterId}/datasources/{datasourceId}/status
        # Windows CI checks the locked command signatures. Live probe behavior
        # still depends on tenant permissions and gateway availability.
        # ---------------------------------------------------------------------------
        if ($CheckDatasourceStatus) {
            try {
                $datasources = Get-DataGatewayClusterDatasource -GatewayClusterId $cluster.Id -ErrorAction Stop

                foreach ($ds in $datasources) {
                    # GatewayClusterDatasource HAS NO Status PROPERTY. Verified
                    # 2026-07-21 by reflecting the returned type: Id, ClusterId,
                    # ClusterName, DatasourceType, ConnectionDetails, Key,
                    # CredentialDetails, DatasourceName, Users, DatasourceUsers,
                    # DatasourceErrorDetails, SingleSignOnEnabled, ... and no
                    # Status. The old `if ($ds.PSObject.Properties['Status'])`
                    # therefore ALWAYS fell through to the literal "Unknown", so
                    # credential drift (pain #10) reported every datasource on
                    # every gateway as Unknown forever -- and the credential-drift
                    # rule (Status != 'Live') would have fired on all of them.
                    #
                    # The real probe is a separate per-datasource call.
                    $dsStatus = $null
                    $dsStatusSource = 'not-probed'
                    try {
                        $probe = Get-DataGatewayClusterDatasourceStatus `
                            -GatewayClusterId $cluster.Id -GatewayClusterDatasourceId $ds.Id -ErrorAction Stop
                        # A missing status is an unverified observation, not proof of Live.
                        $dsStatus = if ($probe -and $probe.PSObject.Properties['Status'] -and $probe.Status) { "$($probe.Status)" } else { 'Unknown' }
                        $dsStatusSource = 'probe'
                        if ($dsStatus -eq 'Unknown') {
                            $collectionErrors += "Datasource probe returned no confirmed status for '$($ds.DatasourceName)' on cluster '$($cluster.Name)'"
                        }
                    }
                    catch {
                        # Do NOT silently degrade to "Unknown" -- that is what made a
                        # broken probe indistinguishable from a broken credential.
                        $dsStatus = 'ProbeFailed'
                        $dsStatusSource = 'probe-failed'
                        $collectionErrors += "Datasource status probe failed for '$($ds.DatasourceName)' on cluster '$($cluster.Name)': $_"
                    }

                    $datasourceRecords += @{
                        CollectedAtUtc      = $collectedAtUtc.ToString("o")
                        GatewayClusterId    = $cluster.Id.ToString()
                        GatewayClusterName  = $cluster.Name
                        DatasourceId        = $ds.Id.ToString()
                        DatasourceName      = $ds.DatasourceName
                        DatasourceType      = $ds.DatasourceType
                        ConnectionDetails   = $ds.ConnectionDetails | ConvertTo-Json -Compress
                        # Live / ProbeFailed / whatever the service reports. Drives
                        # credential-drift alerting, so its provenance is recorded
                        # alongside it: a rule must be able to tell a real status
                        # from an absent one.
                        Status              = $dsStatus
                        StatusSource        = $dsStatusSource
                        ErrorDetails        = if ($ds.PSObject.Properties['DatasourceErrorDetails']) { "$($ds.DatasourceErrorDetails)" } else { $null }
                        SingleSignOnEnabled = if ($ds.PSObject.Properties['SingleSignOnEnabled']) { $ds.SingleSignOnEnabled } else { $null }
                    }
                }
            }
            catch {
                # Datasource status check is optional -- do not fail entire collection
                $datasourceEnumerationComplete = $false
                $errMsg = "Datasource status check failed for cluster $($cluster.Name): $_"
                Write-Warning $errMsg
                $collectionErrors += $errMsg
            }
        }
    }
}
catch {
    $errMsg = "Get-DataGatewayCluster failed: $_"
    Write-Error $errMsg
    exit 1
}

# ---------------------------------------------------------------------------
# Write output
# ---------------------------------------------------------------------------
$datasourcePayload = $null
if ($CheckDatasourceStatus) { $datasourcePayload = @($datasourceRecords) }
$output = @{
    CollectedAtUtc         = $collectedAtUtc.ToString("o")
    GatewayHostName        = $gatewayHostName
    ClusterCount           = ($inventoryRecords | Select-Object -ExpandProperty GatewayClusterId -Unique | Measure-Object).Count
    NodeCount              = $(if ($inventoryComplete) { $inventoryRecords.Count } else { $null })
    InventoryComplete      = $inventoryComplete
    DatasourceCount        = $(if ($datasourceEnumerationComplete -eq $true) { $datasourceRecords.Count } else { $null })
    DatasourceEnumerationComplete = $datasourceEnumerationComplete
    LatestAvailableVersion = $latestAvailableVersion
    CollectionErrors       = $collectionErrors
    Inventory              = $inventoryRecords
    Datasources            = $datasourcePayload
}

$timestamp = $collectedAtUtc.ToString("yyyyMMdd_HHmmss")
$outputFile = "$OutputPath\gateway_inventory_$timestamp.json"

$output | ConvertTo-Json -Depth 10 | Out-File $outputFile -Encoding UTF8
Write-CollectorHealth -CollectorName 'Get-GatewayInventory' -OutputPath $OutputPath `
    -CollectionErrors $collectionErrors -CollectedAtUtc $collectedAtUtc `
    -RecordCount $inventoryRecords.Count `
    -Context @{ DatasourceCount = "$($datasourceRecords.Count)" }

Write-Output "Get-GatewayInventory: $($inventoryRecords.Count) nodes, $($datasourceRecords.Count) datasources. Output: $outputFile"

# Disconnect to clean up session
try { Disconnect-DataGatewayServiceAccount -ErrorAction Stop } catch { Write-Warning 'Service disconnect failed. Close this session before retrying.' }
