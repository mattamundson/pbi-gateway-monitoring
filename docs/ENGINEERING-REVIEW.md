# Engineering review and operational notes

This record distinguishes local checks from hosted Windows results. Live Fabric acceptance is still open.
See [test workflow](../.github/workflows/tests.yml), [test catalog](../starter/tests/README.md),
and [live tenant findings](../LIVE-TENANT-FINDINGS.md) for distinct evidence.

## Data contracts

Ownership below identifies the proposed operating function. A pilot still needs named owners.
Gateway operations owns collection and the host roster. Data engineering owns the Bronze,
Silver and Gold writes. Tenant administrators own inventory completeness and access.
Check source time, arrival time and last successful layer separately. Investigate a gateway
heartbeat older than ten minutes. Apply the [pilot objectives](OFFLINE-ACCEPTANCE.md)
only to the relevant cadence. Tenant snapshots need their own extraction schedule.


| Output | Grain / contract | Failure behavior |
|---|---|---|
| Bronze collector tables | Records from a staged file version; preserve duplicates within a source file | Each Delta append commits with a file-version transaction identity. Replay skips previously written versions. |
| bronze_query_execution / bronze_query_start | One CSV row per source file version, including repeats | Preserve cast diagnostics. A whole file is the retry unit per destination. Multiple envelopes in one file stay together. |
| bronze_query_quarantine | One index row per missing or invalid execution outcome, including repeats | Landing ID, available execution keys, end time and reason only. Written before the execution checkpoint. Sparse legacy keys can be null. |
| bronze_system_counter / bronze_query_aggregation | One counter sample / one raw aggregation envelope | Invalid counter times leave cast diagnostics. Restricted raw aggregation text has no typed KPI contract. |
| bronze_event_log | One reported OS event | Retain EventKey when present. Historical keys can be null. File retry protection cannot resolve renamed duplicates. |
| bronze_disk_spool / bronze_network_metrics / bronze_mashup_processes | Host disk observation / NIC sample / process sample | Null disk probe is unknown. Empty arrays produce no fictitious samples. |
| bronze_refresh_history | One refresh record as observed | Repeated snapshots can share a refresh ID. Do not count them as distinct incidents. |
| bronze_gateway_inventory / bronze_gateway_datasources | Gateway or datasource observation within an inventory file | Use snapshot completeness alongside detail. |
| bronze_scanner_result / bronze_activity_events / bronze_refreshables | Workspace scan, activity or refreshable in a completed extract | Replace enabled tenant snapshots only after full pagination. See privacy controls for identity handling. |
| bronze_inventory_observations | One observation per inventory file version | Actual zero count retained; omitted datasource count is null. Invalid required keys fail before publication. |
| bronze_collector_health | One latest assessment per known host and expected collector | Distinguishes OK, DEGRADED and MISSING; rejects malformed sidecars; clock skew is visible. |
| bronze_schema_warnings | First observation per schema signature | Header-only observations are recorded, no fabricated data rows. |
| silver_query_execution | One execution per (RequestId, QueryTrackingId) | QueryStart attribution uses the complete key; missing attribution stays null. |
| silver_identity_attribution | One execution per request and tracking ID | Prefer direct context, then a unique nearest dataset on the same request within 60 seconds of start. Ties across datasets remain unattributed. |
| silver_network_correlated | One row per query execution | Match normalized, nonblank hosts. Select the nearest observation within five minutes. Choose one NIC by utilization, then bytes, bandwidth and latency. All metrics come from that NIC. |
| gold_query_performance | Gateway, data source, query type and UTC hour | Counts and approximate p95 use eligible executions. Compare failed count to total. |
| gold_mashup_health | Gateway and host at the latest eligible sample | Default freshness bound is 15 minutes. A peak is for the selected sample. |
| gold_dim_gateway_current | Current row per gateway | Reconcile against current history versions before report refresh. |
| gold_capacities | Capacity metrics bridge observation by capacity and date | Confirm source grain before aggregating. Live field mapping needs validation. |
| gold_cluster_load | One row per cluster ID and UTC hour | Use the latest inventory membership and only nodes with observed queries. On tied counts, report the greatest node ID once. |
| silver_triage | One row per failed execution | Same-host OS event correlation; exact reconciliation; an empty authoritative failure set clears output. |
| gold_gateway_query_windows | GatewayObjectId × completed five-minute UTC event window | Historical replay reconciles only through cutoff; newer windows remain. |
| gold_gateway_health | One gateway per as-of inventory observation | Latest observed status is separate from last Live observation. Future observations excluded; never-live gateway age is null. Spool metrics come from the most recent eligible host observation and carry its timestamp. |
| gold_dim_gateway | SCD2 history per gateway | Current reporting uses separate current-row entity. |
| gold_gateway_datasources | Latest tenant-wide cluster and datasource snapshot | Require a unique latest enumeration, complete counts and unique keys. An explicitly complete empty enumeration clears the snapshot. Disabled collection preserves the prior timestamp. |
| gold_inventory | One item in an enumerated workspace | Full scanner enumeration precedes snapshot replacement; incomplete scan fails. |
| gold_activities / gold_refreshables | Activity event / refreshable item | Page extraction must complete before writing; missing enabled inputs fail rather than clear Gold. |

### How a malformed record affects a metric

Consider two distinct execution keys in the same window, one failed and one with an
unrecognized outcome. Bronze stores both and indexes one reject. Silver keeps the
one known outcome. Gold reports one failure out of one known execution (100%).
Inspect the reject count alongside that rate. If the entire outcome column is missing,
all latest outcomes are unknown, or the latest evidence conflicts for an execution
or gateway, the affected builder stops before replacing its prior output. A newer
invalid outcome never revives an older success. Resolve the source discrepancy,
replay the corrected version and reconcile the affected windows.

The JSON path shuffles envelopes by file and streams partitions to the driver.
Size for the largest partition and the expanded rows of the largest file.
Individual giant CSV envelopes can still exhaust memory. Stage bounded immutable
files, validate widths and quoting, and keep raw aggregation payloads out of
shared models. A header-only file can be valid. A syntactically complete prefix
cannot prove the sender finished writing, so producers must publish atomically.

The threshold/oracle is explicit in the alert configuration. An explicit Offline
status or a Live observation older than ten minutes triggers the offline predicate;
never-live unknown status is not silently classified as healthy or offline.
Local SQLite checks exercise the predicate, not actual Activator transitions.

See the [offline acceptance guide](OFFLINE-ACCEPTANCE.md) for the shadow ledger, run telemetry, recovery drills and proof boundaries.

## Reproduce and investigate

Run `python scripts/run_local_checks.py` from the repository root for the
credential-free path. Follow the [test setup](../starter/tests/README.md)
for Spark, Delta, Linux PowerShell and native Windows checks.

| Scenario | Safe response |
| --- | --- |
| Partial file batch | Retry the same staged paths and bytes. Delta skips committed versions. The checkpoint lookup returns only matches for the staged file IDs to the driver. It can still scan the target. |
| Malformed query fields | Inspect `_cast_errors`. Invalid numeric, timestamp and boolean values become flagged nulls. Missing query keys, missing end times and conflicting latest executions block the Silver rewrite. |
| Completed service refresh near a failed query | Keep the matching context. Only a failed status sets the service failure flag. Host and time proximity alone do not establish cause. |
| Historical replay | Use complete retained Silver history through the cutoff. The health snapshot excludes later NIC observations and does not search for an alternative when the chosen sample falls after the cutoff. |
| Gateway version conflict | Preserve the previous dimension. Reconcile tied states and changes at or before the current version start before retrying. |
| Incomplete tenant response | Retain the previous snapshot for that table. Resolve paging, duplicate IDs, conflicting observations or capacity API errors before retrying. A complete, explicitly empty result can clear a snapshot. |
| Enabled feed blocked | Confirm the same feature flags reach preflight and extraction. The deploy notebook enables all three by default. Set `EXTRACT_RESPECT_CONFIG_FLAGS=1` to honor the configured subset. |

The [Activity Events API](https://learn.microsoft.com/en-us/rest/api/power-bi/admin/get-activity-events#examples)
returns escaped continuation tokens. Decode once before passing them to the
HTTP client. The offline regression checks query serialization and rejects
repeated tokens even when their escaped representations differ.

The nested `tenantExtract.activityLookbackDays` setting takes precedence
over the legacy top-level value. Zero includes today. A negative or fractional
value fails before any feed writes. Timestamps without an offset are treated
as UTC. Missing or inverted refresh intervals have null duration. An observed
zero-second duration remains zero.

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
- The earlier global watermark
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
- Event log collection now rereads a configurable, inclusive 15-minute default
  overlap behind the last successful scan. Record identity hashes host, channel,
  native record ID, UTC timestamp, provider and event ID; retained identities
  prevent overlapping observations from being restaged. Record ID reuse with a
  changed timestamp or channel is distinguished; an exactly identical identity
  after a reset cannot be distinguished without a true log-generation token.
  Delays outside the configured overlap, log truncation, changes in channel
  filters, and lost checkpoints still require monitored reconciliation.
  A local publication journal freezes the next checkpoint, output name and exact
  JSON bytes before publishing. Recovery repeats the same path/bytes; Bronze
  file-version transactions deduplicate that retry if transport preserves the
  landing URI and bytes. This is not an end-to-end acknowledgement or guarantee
  of exactly-once transport across renamed or transformed copies.
  Existing timestamp-only checkpoints fail closed unless the operator explicitly
  approves `-AllowLegacyOverlapReplay` (possible duplicate historical records).
  Back up the checkpoint before migration; changing overlap or host also requires
  review. New Bronze event rows retain nullable EventRecordId and EventKey; Delta
  adds columns on append, old rows remain null. No live migration was executed.
- The vendor lock in `starter/config/collector-modules.json` explicitly selects
  the published DataGateway 3000.318.6 and MicrosoftPowerBIMgmt 1.3.84 module
  families, including submodules. Collectors check and import exact versions
  before authentication and reject mixed/wrong loaded versions. PowerShell 7.4 or later is required.
- [Hosted Windows validation](https://github.com/mattamundson/pbi-gateway-monitoring/actions/runs/52574731408/job/162675774649)
  on `5d94f528` verified exact module imports, command parameter sets, Application
  and System log metadata and filesystem drive discovery. The Pester XML reports
  102 successes, with no skips. Vendor calls,
  service paths and counter data in the suites use mocks. A gateway service
  account and live tenant still need separate checks.
- Live API rate limits, Direct Lake rendering, Activator delivery, OneLake writes,
  and FPM/Capacity Metrics live modes are not established by local tests.

## Reporting and migration checks

The [report](../starter/report/README.md) uses the Silver execution population for
duration statistics and day keys for relationships. Rebuild the affected Gold
tables together before binding the revised model. Keep the previous model
and its source versions available for rollback. A workspace must represent
one tenant and one authoritative inventory feed. Independent inventory scopes
need separate storage or a scope key before using this projection.

| Stage | Check before cutover | Stop or rollback condition |
| --- | --- | --- |
| Preserve | Pause writers. Record the collector version, checkpoint bytes, pending journals, landing URIs, content digests and Delta versions. Retain a read-only copy. | An in-flight delivery is unaccounted for or backup restore is untested. |
| Rebuild | On an isolated copy, restore a consistent checkpoint and file set. Rebuild Bronze where file identities or inventory completeness are missing. Run Silver and Gold in UTC. | Input history is incomplete, counts are ambiguous, a source cannot be read or timestamps are invalid. |
| Reconcile | Compare counts by host and date, duplicate multiplicities in both directions, latest gateway keys, error totals, status provenance and window boundaries. Repeat the batch, then replay an earlier cutoff. | Unexpected added or removed rows, changed later windows, duplicate current keys or missing probe provenance. |
| Roll back | Keep writes paused. Rebind the previous model to the preserved tables, restore matching collector code and state, then verify counts before resuming. | Do not mix checkpoints from one version with partially migrated tables from another. |

These are acceptance instructions. No existing tenant, gateway or production
data has been migrated.

## Validation and rollout

The local test environment uses Python 3.12, PySpark 3.5.10, Delta Lake 3.3.3,
JDK 17, PowerShell 7.6.9, Pester 6.0.0 and PSScriptAnalyzer 1.24.0.
For revision-specific evidence, review the pull request and the
[workflow results](https://github.com/mattamundson/pbi-gateway-monitoring/actions).

- [x] [PR #14](https://github.com/mattamundson/pbi-gateway-monitoring/pull/14)
  passed [hosted tests](https://github.com/mattamundson/pbi-gateway-monitoring/actions/runs/52558090788)
  and [lint](https://github.com/mattamundson/pbi-gateway-monitoring/actions/runs/52558090793)
  on `d2c4c45a`. Later revisions require their own checks.
- [x] Verify the pinned vendor imports and command parameter sets on hosted
  Windows and inspect all eight suites in the Pester XML (revision above).
- [ ] Before any migration, back up checkpoints and snapshot the source and
  destination. Rehearse schema changes, replay, reconciliation and rollback
  on an isolated copy. Compare keys and row counts, including duplicates.
- [ ] Confirm the actual service account can read the expected channels,
  observe late arrivals and recover across restarts and log rotation.
- [ ] Test the live tenant API schemas, Direct Lake bindings and alert delivery
  in an approved pilot. Measure throughput, late-arrival distribution and
  source retention before scaling.

The [roadmap](TASKLIST.md) tracks longer-term development separately.
See the [runbook](gateway-monitoring-runbook.md) for operational procedures.
