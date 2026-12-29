<#
  store-spn-secret.ps1 - retired legacy pilot bootstrap (2026-12-28).
  Legacy helper interpolated a client secret into an external process argument and could rotate credentials; use an approved secret-management workflow instead.
  This filename is kept as a fail-closed compatibility shim, not an executable
  provisioning workflow. The earlier implementation remains in Git history.
  See docs/PHASE1-TENANT-ENABLEMENT.md for the explicit setup boundary.
#>
[CmdletBinding()]
param()
$ErrorActionPreference = 'Stop'
throw 'Retired bootstrap: no permissions, credentials or vault settings were changed. Use an organization-approved deployment procedure.'
