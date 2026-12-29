# Phase 1 — Tenant Enablement (live resource inventory + verification)

> **Current deployment boundary (2026-12-28):** This page documents historical
> pilot work, not current resource availability. The three legacy registration
> and credential-provisioning helpers are retired fail-closed shims. They had
> not been approved for a reusable public scaffold; do not run historical
> versions. Provision an existing least-privilege identity and approved secret
> store through your organization’s established process, then invoke the
> explicitly parameterized read-only tenant doctor. Use mock mode for local
> verification. No tenant changes are required to run the regression suites.

> **Status note (2026-07-21 reconciliation):** this inventory was last verified 2026-07-06 on a
> branch that never merged to `main`, so `main`'s own docs (`RUNBOOK-F2-pilot.md`,
> `MVP-ROADMAP.md`) had no record of it and described Phase 1 as entirely unstarted. Whether
> `YOUR_CAPACITY` is still provisioned (and billing) or was paused/deleted since is **unconfirmed
> as of this reconciliation** — recheck directly in the Fabric/Azure portal before assuming
> either state, and pause it if it's still running and idle (~$0.36/hr).

> The master gate. Everything downstream (collectors -> medallion -> report -> alerting)
> depends on a real Fabric capacity + a service principal that can read the Power BI
> read-only admin APIs. This doc records the **live** tenant objects provisioned for the
> gateway-monitoring pilot and the exact command to verify the grant.
>
> **Current-tree hygiene:** operator-specific IDs are omitted. The historical
> pilot used Azure Key Vault; current credential state is not verified.

## Historical resource inventory (operator IDs omitted)

| Thing | Value |
|---|---|
| Subscription | `[operator-specific ID omitted]` |
| Tenant (AAD) | `[operator-specific ID omitted]` |
| Resource group | `YOUR_RESOURCE_GROUP` (centralus) |
| Fabric capacity | `YOUR_CAPACITY` (**F2**, centralus) — assigned to workspace **YOUR_WORKSPACE** |
| Workspace Monitoring | Enabled on `YOUR_WORKSPACE` (Eventhouse; required for D6 identity join) |
| SPN app registration | `YOUR_SERVICE_PRINCIPAL` — appId `[operator-specific ID omitted]` |
| SPN service principal | objectId `[operator-specific ID omitted]` |
| API permission | Power BI Service **Tenant.Read.All** (application) — admin-consent granted |
| Security group | `YOUR_SECURITY_GROUP` — objectId `[operator-specific ID omitted]` (SP is a member) |
| Key Vault | `YOUR_VAULT` — `[operator-specific vault URI omitted]` |
| Secret | `gwmon-admin-api-secret` (the SPN client secret; value only in Key Vault) |

### Secret store decision

The historical runbook records that the SPN client secret was stored in **Azure Key Vault** (`YOUR_VAULT`), not 1Password. Rationale:
the consumer is Azure/Fabric compute, which can reference a Key Vault secret at runtime
(workspace identity -> `getSecret`) but cannot reach a local 1Password desktop store; and Key
Vault needs no interactive auth for headless mint/rotate. A 1Password helper
(`starter/deploy/store-spn-secret.ps1`) is retained as a retired compatibility shim, not an alternative provisioning path.

## Provisioning scripts

| Script | What it does |
|---|---|
| `starter/deploy/create-f2-capacity.ps1` | ARM `az rest` PUT to create the F2 capacity (dry-run by default; `-Execute` to spend) |
| `starter/deploy/register-spn-admin-api.ps1` | Retired legacy bootstrap; fails without modifying anything |
| `starter/deploy/store-spn-secret-keyvault.ps1` | Retired legacy bootstrap; fails without modifying anything |
| `starter/deploy/store-spn-secret.ps1` | Retired legacy bootstrap; fails without modifying anything |
| `starter/deploy/run-tenant-doctor.ps1` | Fetch secret from Key Vault -> run `tenant_doctor.py` -> clear env |
| `starter/notebooks/tenant_doctor.py` | Stdlib-only smoke: client-credentials token -> read-only admin APIs |

## Verify (one command)

```powershell
pwsh -File starter/deploy/run-tenant-doctor.ps1 -VaultName YOUR_VAULT -AppId YOUR_APP_ID -TenantId YOUR_TENANT_ID
```

- `RESULT: PASS` -> admin APIs reachable with data. **Phase 1 complete.**
- `RESULT: BLOCKED ... 401/403` -> the tenant setting below isn't effective yet.

## Historical remaining action (tenant admin, portal-only)

Verified 2026-07-06: the SPN authenticates and acquires an AAD token successfully, but the
read-only admin APIs return **401** because the tenant setting is not yet enabled. To clear it:

1. **app.fabric.microsoft.com** -> gear -> **Admin portal** -> **Tenant settings**
2. Search **"admin APIs"** -> **"Service principals can access read-only admin APIs"**
3. **Enable** -> *Apply to -> Specific security groups* -> add **`YOUR_SECURITY_GROUP`** -> **Apply**
4. Wait a few minutes for propagation, then re-run the verify command above.

## Cost note

F2 capacity `YOUR_CAPACITY` bills ~$0.36/hr pay-as-you-go. **Pause it when idle**
(Azure Portal -> the capacity -> Pause) to stop billing. Key Vault secret storage is negligible.
