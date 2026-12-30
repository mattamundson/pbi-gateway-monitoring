# Implementation task list

> Generated from [roadmap_tasks.json](roadmap_tasks.json). Regenerate with
> `python scripts/render_tasklist.py`. The historical project roadmap is
> not the portfolio graduation gate; see [Engineering review](ENGINEERING-REVIEW.md).

See [offline acceptance](OFFLINE-ACCEPTANCE.md) and [release gates](../VALIDATED.md).

**verified-complete** meets the task’s stated repository acceptance test.
**offline-verified** passes a bounded fixture or reference check.
**partial** has outstanding implementation or integration work.
**externally-blocked** needs an environment or independent observation.
**human-review** needs an operator decision or sign-off.
**deferred** has an explicit trigger. **superseded** requires replacement evidence.

These are separate categories. Passing offline tests does not certify deployment.

| Status | Tasks |
|---|---:|
| deferred | 1 |
| externally-blocked | 6 |
| human-review | 3 |
| offline-verified | 12 |
| partial | 23 |
| superseded | 0 |
| verified-complete | 5 |

## Phase 0 — Correctness blockers

| Task | Status | Evidence / boundary |
|---|---|---|
| T1 Build the collector → OneLake transport | partial | stage.py drains seven collector prefixes plus health. Local retry, replay, conflicts and injected Blob client tests. Live OneLake client, scheduling and durability unverified. |
| T2 Convert bronze to MERGE; define and document natural keys | partial | [Table contracts](ENGINEERING-REVIEW.md#data-contracts) and immutable file transactions preserve duplicate observations during replay. Row-level MERGE would conflate repeated samples. Overlap across distinct files and legacy rebaseline remain source-specific. |
| T3 Fix the credential-drift rule; add semantic validation so this class cannot recur | offline-verified | Rule condition validator and datasource observation regression; actual Activator delivery not verified. |
| T4 Reconcile the alert specification into one source of truth | verified-complete | Generated rule documentation sync check. |
| T5 Implement real SCD2 on `gold_dim_gateway` | verified-complete | Local SCD2 integration/replay test. |
| T6 Implement the Activity-Events attribution fallback | offline-verified | Delta and Parquet test direct precedence, unique nearest nonmock dataset within 60 seconds on the same request, ties and missing evidence. Live coverage unknown. |
| T7 Materialize schema-drift warnings to a queryable table | verified-complete | Header-only drift persisted and replay regression. |
| T8 Stop silently swallowing table-read failures | verified-complete | Read failure classification and missing-input checks. |
| T9 Collapse the duplicated parsers and fix the false test coverage | offline-verified | The Bronze notebook uses shared parsing, casting, identity and mashup helpers. Raw Spark CSV and JSON envelopes retain distinct input readers. |
| T10 Fix collector silent-failure modes and spool-path discovery | partial | Content checkpoints, event overlap and journal recovery tested on hosted Windows. Live retention and service paths remain open. |

## Phase 1 — Operational observability

| Task | Status | Evidence / boundary |
|---|---|---|
| T11 Pester suite for all seven collectors + bring them into CI lint scope | verified-complete | All seven collectors covered. [Hosted Windows](https://github.com/mattamundson/pbi-gateway-monitoring/actions/runs/52574731408/job/162675774649) passed 102 tests with no skips. [Lint](https://github.com/mattamundson/pbi-gateway-monitoring/actions/runs/52457577248) covers collectors. |
| T12 Cover the fifteen untested bronze ingest functions | offline-verified | Runtime call coverage for Bronze ingest entry points plus Delta tenant and capacity fixtures. Optional unmapped FPM gateway import fails explicitly. |
| T13 Pipeline run log + heartbeat + external dead-man's switch | partial | Spark attempts and heartbeat_snapshot feed a JSON contract. Standalone watchdog checks SQLite and JSON, including stale, future and malformed clocks. External transport, schedule and notifications pending. |
| T14 Validate the Activator rule set — schema and semantics | offline-verified | Rule schema/vocabulary validation and negative-control suite; live transitions remain unverified. |
| T15 Validate the KQL assets | offline-verified | Kusto.Language parses six assets against declared tables in CI and rejects a misspelled column. Eventhouse execution unverified. |
| T16 Contract tests on the collector→parser boundary | offline-verified | All collector families, quoted multiline CSV, malformed widths, UTC, drift and Spark rejection cases. Vendor captures still need approval. |
| T17 Data-quality gates at each medallion layer | partial | Spark indexes unknown outcomes in bronze_query_quarantine and rejects conflicting latest ties. Synthetic layer policy tests cover volume and bounds. Integrated historical baseline and Gold quarantine routing remain open. |
| T18 Golden-snapshot and property-based regression protection | offline-verified | Exact seed-42 Spark snapshot plus randomized null, ordering and duplicate checks. Fleet population CV and hourly sample CV are distinct. |

## Phase 2 — Live pilot

| Task | Status | Evidence / boundary |
|---|---|---|
| T19 Pre-pilot capacity and state audit | externally-blocked | Capacity, region, cost, provisioning and stop checklist in VALIDATED.md. No resources requested. |
| T20 Execute Track A — measure the flagship match rate | externally-blocked | Rate script returns overall and workload counts plus misses. Requires scoped gateway input and Workspace Monitoring. |
| T21 Build the attribution-gap classification protocol | partial | Offline classifier separates timing, unsupported kinds, monitoring gaps, unknowns and suspected defects. Routed-item map, measured pilot and panel pending. |
| T22 Execute Track B and close the U-matrix | externally-blocked | Pilot guide links the validation matrix. Requires observed host, tenant, version and SKU evidence. |

## Phase 3 — Forward testing

| Task | Status | Evidence / boundary |
|---|---|---|
| T23 Fault-injection harness | partial | Seven isolated predicates and 100-host batch replay exercise faults and recovery. No active injection or measured service latency. |
| T24 Alert log and operator verdict intake | offline-verified | Durable SQLite observations preserve consecutive breaches across restarts. Exact overlap is idempotent and invalid batches roll back. Independent incident links and verdict intake tested. Activator ingestion pending. |
| T25 Day-0 calibration | externally-blocked | Per-host p1, p50, p90 and p99 tested offline. Tenant baseline and threshold approval require observations. |
| T26 Shadow-mode operation | externally-blocked | Shadow ledger and 24-hour review checks available. No elapsed pilot window or independent coverage sign-off. |
| T27 Precision/recall analysis and threshold tuning | offline-verified | Per-rule Wilson intervals and missed incidents tested including no evidence and pending reviews. No tenant performance claim. |
| T28 Canary promotion | human-review | Conservative review gate tested. Requires independent completeness review, sufficient real evidence and an authorized canary. |

## Phase 4 — Enterprise readiness

| Task | Status | Evidence / boundary |
|---|---|---|
| T29 Privacy posture on the flagship feature | partial | Minimized scanner and activity projections, optional keyed pseudonyms, aggregate pilot guidance and privacy review. No automated purge or legacy cleanup. |
| T30 Row-level security | partial | Workspace and cluster grant reference denies unknown principals. Model roles, propagation, export and tenant denial tests pending. |
| T31 Fleet-shaped configuration | offline-verified | Fleet defaults, overrides and unique host aliases. Real Spark aggregation across 100 synthetic nodes in ten equally named clusters. |
| T32 Infrastructure as code | partial | Terraform workspace and lakehouse on existing capacity. Mock plans only. Identity, vault, promotion and live provisioning pending. |
| T33 Fleet collector deployment | partial | Checksum manifest and side-by-side Ansible staging play. YAML parsing only. Real Windows rollout and rollback drills pending. |
| T34 Versioning, migrations, and support contract | partial | Development marker, changelog and side-by-side migration_001_event_keys.py rehearsal. No live schema registry, upgrades or certification. |
| T35 Supply chain and security review pack | partial | Hash-pinned Python, module lock, declared CycloneDX inventory, monthly update configuration and SECURITY.md. Full runtime SBOM and review remain. |
| T36 SLOs, error budget, and runbook restructure | offline-verified | Offline SLO calculations, error budget and incident runbook for all nine rules. Live monitoring needs independent receipts. |

## Phase 5 — Report validation

| Task | Status | Evidence / boundary |
|---|---|---|
| T37 Automate everything about the model that can be automated | partial | Checks generated outputs, qualified references, dependency cycles and layout. Desktop bindings, engine validation and rendering remain. |
| T38 Report parity and trend pages | partial | 20-page design including six investigation views, date trends and attribution gaps. Raw detail and measured pilot comparison require additional data and binding. |
| T39 Human validation gates | human-review | Human gates in VALIDATED.md need Desktop, role-based test users, query traces and sign-off. |

## Phase 6 — Real-time detection

| Task | Status | Evidence / boundary |
|---|---|---|
| T40 Stream telemetry via Eventstream custom endpoint | partial | Immutable event replay and conflict detection simulated locally. Eventstream provisioning, producer and latency tests remain. |
| T41 Activator rules as code | partial | rehearsal.py --compare checks normalized rule JSON. Native Activator export, authorization and scheduled drift review pending. |

## Phase 7 — Prediction

| Task | Status | Evidence / boundary |
|---|---|---|
| T42 Native KQL anomaly detection and forecasting, scheduled | partial | 05_spool_forecast.kql defines six five-minute bins. Offline rolling linear reference leads the synthetic reactive breach by 30 minutes. No live job, measured accuracy or prediction table. |
| T43 Escalate to multivariate only if the univariate approach under-detects | deferred | Revisit multivariate modeling only after measured univariate misses justify the added complexity. |

## Phase 8 — Explanation

| Task | Status | Evidence / boundary |
|---|---|---|
| T44 Fabric Data Agent for root-cause explanation | partial | Evidence-only packet with unconfirmed cause and follow-up guidance. No Fabric agent or live evaluation. |

## Phase 9 — Human-approved remediation design

| Task | Status | Evidence / boundary |
|---|---|---|
| T45 Decide and document the on-prem action bridge | partial | Outbound polling decision and rejected designs documented in SECURITY-PRIVACY.md. External security review pending. |
| T46 Closed-loop remediation with tiered approval | partial | Inert transition rehearsal covers stop, maintenance, approval timeout, attempt budget and verification. No worker, durable dispatch or automatic action. |
| T47 Autonomy safety validation | externally-blocked | Synthetic stop checks exercise 1,000 proposals. Full shadow, independent verification and supervised game day remain. |

## Phase 10 — Release and adoption

| Task | Status | Evidence / boundary |
|---|---|---|
| T48 Application and security review pack | partial | Review materials in SECURITY.md, VALIDATED.md and docs/SECURITY-PRIVACY.md. Actual grants, runtime egress, retention and sign-off remain. |
| T49 v1.0.0 release | human-review | Release owner must review live compatibility, migration, rollback evidence and version scope. No v1 tag or published release. |
| T50 Fork onboarding and the pilot-adopter program | partial | UPSTREAM.md, local quickstart and sanitized pilot form. Independent adopter evidence remains outstanding. |
