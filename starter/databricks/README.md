# Optional Databricks ingestion diagnostics

Use the [Fabric-native notebooks](../notebooks/) for the gateway pipeline. This separate reference path explores Power BI REST collection with Databricks and Unity Catalog. The July 2026 session notes describe a previous experiment. The current tenant permissions, endpoint support and managed runtime remain unverified.

## What runs

| Notebook | Purpose | Execution |
|---|---|---|
| [01_config_auth.py](01_config_auth.py) | Shared client, audit and raw Delta writer | Defines helpers only |
| [02_ingest_workspace_api.py](02_ingest_workspace_api.py) | Workspaces, datasets, refresh history and data sources | Runs the diagnostic after loading the helpers |
| [03_ingest_admin_api.py](03_ingest_admin_api.py) | Candidate administrative sources | Runs the diagnostic after loading the helpers |

The two entry points can create a catalog, schemas and tables and call real services when run in a configured workspace. Do not run them as a demo. Review the target identifiers, permitted sources, service identity, secret scope, data retention and capacity with the environment owner first. Control access to raw payloads and path-level audit records separately from reports.

## Reading the audit

Catalog setup precedes the first job log. A setup failure can occur before a job marker exists. After setup, a diagnostic records START. Empty `value` arrays are valid responses. A malformed collection, missing traversal ID, non-200 response, explicit continuation or full 5,000-row administrative groups page makes the diagnostic incomplete. Independent requests continue where possible. The run records FAILED and raises instead of reporting success. A runtime exception is re-raised after attempting to record its class without the payload.

END with detail `ok` describes the requests inspected by this diagnostic. It cannot prove tenant completeness. The reference adapter does not follow pagination or detect every service-side truncation. It appends one envelope for each accepted response, so partial runs can leave rows and retries can append duplicates. Do not promote these tables as authoritative snapshots. A production implementation needs scoped pagination, run-to-row lineage, reconciliation and an idempotent publish policy.

## Offline verification

From the repository root run `python -S starter/tests/test_reference_ingest.py`. The six tests replace service and storage calls. They cover mixed endpoint outcomes, nested failures, malformed and paged collections, bootstrap order, valid empty arrays and failure auditing. The hosted [Delta suite](../tests/test_tenant_delta_chain.py) separately exercises the typed raw writer with a temporary local catalog. Neither path uses credentials or verifies a live Databricks workspace.
