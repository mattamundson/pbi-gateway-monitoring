# Engineering review and operational notes

This is an engineering readiness record, not a certification of live Fabric deployment.
See [test workflow](../.github/workflows/tests.yml), [test catalog](../starter/tests/README.md),
and [live tenant findings](../LIVE-TENANT-FINDINGS.md) for distinct evidence.

## Data contracts

| Output | Grain / contract | Failure behavior |
|---|---|---|
| Bronze collector tables | Records from a staged file version; preserve duplicates within a source file | Each Delta append commits with a file-version transaction identity. Replay skips previously written versions. |
| bronze_inventory_observations | One observation per inventory file version | Actual zero count retained; omitted datasource count is null. Invalid required keys fail before publication. |
| bronze_collector_health | One latest assessment per known host and expected collector | Distinguishes OK, DEGRADED and MISSING; rejects malformed sidecars; clock skew is visible. |
| bronze_schema_warnings | First observation per schema signature | Header-only observations are recorded, no fabricated data rows. |
| silver_query_execution | One execution per (RequestId, QueryTrackingId) | QueryStart attribution uses the complete key; missing attribution stays null. |
| silver_triage | One row per failed execution | Same-host OS event correlation; exact reconciliation; an empty authoritative failure set clears output. |
| gold_gateway_query_windows | GatewayObjectId × completed five-minute UTC event window | Historical replay reconciles only through cutoff; newer windows remain. |
| gold_gateway_health | One gateway per as-of inventory observation | Latest observed status is separate from last Live observation. Future observations excluded; never-live gateway age is null. Spool metrics come from the most recent eligible host observation and carry its timestamp. |
| gold_dim_gateway | SCD2 history per gateway | Current reporting uses separate current-row entity. |
| gold_inventory | One item in an enumerated workspace | Full scanner enumeration precedes snapshot replacement; incomplete scan fails. |
| gold_activities / gold_refreshables | Activity event / refreshable item | Page extraction must complete before writing; missing enabled inputs fail rather than clear Gold. |

The threshold/oracle is explicit in the alert configuration. An explicit Offline
status or a Live observation older than ten minutes triggers the offline predicate;
never-live unknown status is not silently classified as healthy or offline.
Local SQLite checks exercise the predicate, not actual Activator transitions.

## Reproduce and investigate

1. Install Python 3.12 and JDK 17. Create a clean virtual environment and install
   the pinned local test dependencies.
2. From the repo root: `python starter/tests/generate_synthetic_logs.py`.
3. Run `python starter/tests/test_tenant_extract.py` for the credential-free smoke path.
4. Run `python starter/tests/test_gateway_regressions.py` and
   `python starter/tests/test_tenant_delta_chain.py` for real Delta behavior.
5. Re-run the full [test workflow](../.github/workflows/tests.yml) or the equivalent
   commands locally. The Windows Pester job is included in this branch; its exact
   commands and dependencies are in the workflow.
6. Consult the source contracts and raw incident/health data; distinguish missing
   input from a present zero-record result. Do not silently skip read failures.
7. On partial staged-file batch failure, retry the same immutable files. Previously
   committed Delta file versions are not appended again by the retry.
8. On failed scanner/pagination, retain prior Gold and investigate extraction.
   Do not publish a partial inventory as a complete current snapshot.

## Decisions and limitations

- Full workspace enumeration is chosen for correctness with full snapshot replacement.
  An incremental design needs persistent per-workspace state, deleted-workspace handling,
  and a validated watermark; an incremental subset is not a valid full snapshot.
  Microsoft's [scanner enumeration](https://learn.microsoft.com/en-us/rest/api/power-bi/admin/workspace-info-get-modified-workspaces)
  and [refreshables paging](https://learn.microsoft.com/en-us/rest/api/power-bi/admin/get-refreshables)
  define these contracts.
- Staged file identity is SHA-256 of the source URI plus content SHA-256. Replaying
  the same file version is idempotent; different paths or changed contents are
  distinct versions. Delta commits rows and transaction identity together.
  This does **not** deduplicate logically overlapping source snapshots, or
  migrate existing Bronze rows written before file identity was introduced.
  Rebaseline existing Bronze under a separately reviewed retention/rebuild plan
  before enabling this on an existing lakehouse. No existing tenant data was altered. Adding completeness fields to an existing
  Bronze inventory-observation Delta table requires a reviewed schema migration.
  File hashing requires reading each file; production throughput and transaction
  retention must be measured. Parquet is single-writer local compatibility only.
- Raw CSV host provenance cannot be invented; missing host means no host-based
  attribution. JSON collector envelopes supply the host. Reconcile raw and JSON
  representations of the same source at the staging boundary; do not stage both.
  The direct raw CSV path currently handles QueryExecution and QueryStart;
  SystemCounter is supported by the JSON collector-envelope path.
- Silver time-window matches are diagnostic hypotheses, not proven causality.
- Registered Delta snapshot updates are atomic per table, not a transaction across
  all tables; orchestrate Gold only after successful complete extraction.
- PR #12 collector scripts and test suites are integrated against the current
  Bronze/CIs, including PR #11's common changes. The earlier global watermark
  could miss equal-timestamp and late-discovered files. The collector now scans
  from a fixed initial floor and persists completed (host, path, SHA-256 of
  source bytes) identifiers; moved outputs are not staged again. This is
  different from Bronze URI/content identity. Same-size edits preserving
  timestamps are detected. The collector reads each eligible file in memory and
  checks for concurrent changes; mutable snapshots can overlap and require an
  explicit transport contract. Legacy metadata-version rosters fail closed and
  require reviewed rebaseline; the timestamp-only legacy boundary may replay.
  The version roster
  grows until an operator performs a reviewed retention/rebaseline. A legacy
  watermark starts at its inclusive last timestamp: boundary files can replay
  once if the previously staged output was removed. No production migration
  was executed. Revisit scalability and source rotation before deployment.
- Inventory uses explicit schemas for empty/singleton/array envelopes, retains
  per-file observations and adds status provenance. Incomplete enumeration has
  a null count, not zero; partial rows remain observations. Disabled datasource
  collection has no count. A missing probe status is
  Unknown, not Live; failed probes are excluded from the credential-drift
  predicate. API semantics and alert delivery still need live acceptance.
- Collection health is assessed in one host × collector snapshot. Staged
  sidecars are published atomically; a configured expected host can be MISSING
  without any sidecar. Unknown fleet coverage is not evidence of health.
  A current usable sample takes priority over a wildly future-dated one.
  Health publishes before payload ingestion; explicitly typed empty arrays emit
  no phantom detail records, and a missing disk measurement is null. The default
  roster expects every collector on every configured host; split-host topologies
  require a per-host roster design.
- Event log collection uses a time-based checkpoint. Delayed records written
  after the query but timestamped before its cutoff can be missed. A per-channel
  bookmark or bounded overlap with stable record deduplication is still required
  before claiming loss-free live event collection. Vendor collector modules also
  require an approved pinned Windows version and native compatibility validation.
- The Windows CI job runs the eight required Pester suites with a discovery and
  execution gate for each. Linux mock tests and static analysis are supplemental
  evidence only. The disk-spool suite also ran via a synthetic drive qualifier and CIM mock;
  actual Windows drive/CIM and the complete hosted suite remain unverified.
  Actual gateway service/account path testing is separate.
- PR #11's two machine/tenant registration scripts were not adopted: they require
  live account/host operations and contain environment-specific assumptions.
  Retain the original feature branch; the existing pilot guide and live runbook
  remain the separately authorized deployment path. No gateway registration or
  service configuration was performed.
- PRs #7 and #10 are reconciled in the committed roadmap ledger and generated
  checklist, preserving all 50 task IDs. The historical private-ledger renderer
  and unverified completion claims were replaced; original PRs remain accessible.
- Live API rate limits, Direct Lake rendering, Activator delivery, OneLake writes,
  and FPM/Capacity Metrics live modes are not established by local tests.

## Verified local execution (2026-12-27)

Python 3.12, PySpark 3.5.10, Delta Lake 3.2.1 and JDK 17. The following
local suites exited successfully after the remediation:

| Suite | Result |
|---|---|
| Original Spark parser, medallion smoke, tenant Spark, medallion integration, and pipeline simulation | 5/5 scripts |
| Gateway regressions (actual Delta tables) | 12/12 |
| Gateway regressions (local Parquet) | 12/12 |
| Registered-Delta tenant/capacity tests | 2/2 |
| Tenant API boundary regressions | 6/6 |
| Gateway offline-rule predicate | 1/1 |
| Spark-free workflow commands including the mock tenant orchestrator and prerequisite failure checks | All 15 runnable steps |

This is local evidence with synthetic and mocked inputs. Spark emitted runtime
warnings; no live tenant operations or Windows collector test executions occurred.
Hosted CI is an independent gate.

## Local collector reconciliation (2026-12-28)

| Suite | Result / scope |
|---|---|
| Gateway regressions including inventory and collector-health contracts | 17/17 Delta; 17/17 Parquet; final empty Mashup input regression separately rerun successfully in both formats |
| Pester 6.0.0 with PowerShell 7.6.9 on Linux: gateway logs, gateway version, mashup | 27/27 |
| Pester on Linux: event log, network, refresh history and inventory, fail-closed mock command signatures | 38/38 (not real Windows/vendor cmdlets) |
| Pester disk-spool on Linux, synthetic drive and mocked CIM | 22/22; former host-dependent skip replaced with deterministic test |
| All local Pester lanes | 87 passed, 0 failed, 0 skipped (mocked; not full Windows) |
| PowerShell parser | 28 scripts, zero parse errors |
| PSScriptAnalyzer 1.24.0 | Zero error-severity findings; 51 total warning/information findings (49 warnings, 2 informational) in script scope |
| Roadmap renderer | Sync check and 2 regression tests passed |
| Original Spark integration scripts (preceding local collector reconciliation) | 5/5 scripts passed |
| Registered-Delta tenant/capacity tests | 2/2 |
| Spark-free workflow including mock tenant orchestration | 16/16 runnable steps passed |
| Retired provisioning entry points and omitted tenant-doctor input | Four fail-closed checks; no external commands reached |

None of this is evidence that Windows-specific drive/CIM or live tenant systems
were exercised. Full hosted CI remains mandatory before merge. The [portable scripts](../starter/tests/portable/) reproduce the local lanes.


## Graduation gates

- [x] Local regression and integration suites verified.
- [ ] Hosted test and lint runs pass on exact reviewed commit (no bypass).
- [x] Collector source/test reconciliation and local transferable Pester logic verified.
- [ ] Full Windows Pester suite and actual Windows runner verified.
- [x] Documentation proposal reconciliation into committed roadmap ledger.
- [x] Raw session transcript removal approved; remove the tracked file from this
  PR's tree and ignore future files under `docs/session-logs/raw/`. Historical
  Git objects remain intact.
- [x] Current-tree text scan of all 165 intended files for high-confidence secret signatures; omit
  environment-specific subscription/app/tenant identifiers and workstation
  locations from reusable deployment helpers and public summaries. No matches
  to the limited signature set; not a comprehensive secret clearance.
- [x] Retire three legacy credential/registration bootstrap entry points that
  could manipulate credentials or permissions or transmit a secret via process
  arguments. Keep filenames as fail-closed shims and earlier code in Git history.
  The tenant doctor requires explicit operator parameters and same-tenant CLI
  context before credential lookup; no live identity operations were executed.
- [ ] Review historical transcript provenance and rotate credentials if any
  exposure is confirmed; do not publish credential values.
- [ ] Live pilot and deployment acceptance (separate approval; no paid workloads
  invoked by the local review).
- [ ] Review remaining scalability and migration risks against actual source contracts.

Keep the PR open until required tests have actually passed. The historical
documentation remains research context; rely on code and reproducible test outputs
for implementation claims.

## Independent reviewer questions

Use these to trace the implementation; the code and tests, not an answer
script, are the evidence.

1. What is the grain of QueryExecution and why is RequestId alone insufficient?
   Trace the composite key through Silver and the regression fixture.
2. How are duplicate source-file replays differentiated from legitimate
   identical records within a file?
3. What happens if processing stops between two staged-file commits?
4. How does a gateway log schema change with zero records become observable?
5. Which fields are typed at the Bronze boundary, and how are cast errors
   exposed without inventing values?
6. Why is a header/name-based parser safer than positional CSV binding?
7. How does a late query correct a completed five-minute window without
   deleting a future interval during a historical replay?
8. How do exact, time-window, and host-scoped correlations differ in confidence?
9. What evidence proves triage is neither multiplying nor losing failed queries?
10. How does a healthy successor snapshot clear obsolete failure rows?
11. How are latest status, last Live heartbeat, missing observations, and
    future observations treated differently?
12. Why is an incremental modified-workspace subset unsafe with full replacement?
13. What prevents a partial or failed API scan from being published as a full
    tenant snapshot? What cross-table consistency remains unguaranteed?
14. What distinguishes an authoritative empty Bronze snapshot from an absent or
    disabled feed, and why does that matter to Gold?
15. Which properties have been exercised in real local Delta, and which still
    require Windows, a Fabric tenant, or hosted CI evidence?
