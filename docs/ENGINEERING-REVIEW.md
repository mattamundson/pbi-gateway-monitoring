# Engineering review and operational notes

This is an engineering readiness record, not a certification of live Fabric deployment.
See [test workflow](../.github/workflows/tests.yml), [test catalog](../starter/tests/README.md),
and [live tenant findings](../LIVE-TENANT-FINDINGS.md) for distinct evidence.

## Data contracts

| Output | Grain / contract | Failure behavior |
|---|---|---|
| Bronze collector tables | Records from a staged file version; preserve duplicates within a source file | Each Delta append commits with a file-version transaction identity. Replay skips previously written versions. |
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
   commands locally. The Windows collector suite is separately tracked in PR #12.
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
  before enabling this on an existing lakehouse. No existing tenant data was altered.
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
- Windows collector PR #12 includes Pester tests and overlaps PR #11. Reconcile
  these branches with the current Bronze and CI changes, execute the Windows
  suite, and validate on a real gateway host before rollout. In particular, test
  equal-timestamp and late-discovered files at the collector watermark, and ensure
  the Pester job cannot pass with zero discovered/executed tests.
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

## Graduation gates

- [x] Local regression and integration suites verified.
- [ ] Hosted test and lint runs pass on exact reviewed commit (no bypass).
- [ ] Windows collector PR integration and Pester execution verified.
- [x] Raw session transcript removal approved; remove the tracked file from this
  PR's tree and ignore future files under `docs/session-logs/raw/`. Historical
  Git objects remain intact.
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
