# Implementation task list

> Generated from [roadmap_tasks.json](roadmap_tasks.json). Regenerate with
> `python scripts/render_tasklist.py`. The historical project roadmap is
> not the portfolio graduation gate; see [Engineering review](ENGINEERING-REVIEW.md).

See [offline acceptance](OFFLINE-ACCEPTANCE.md) and [release gates](../VALIDATED.md).

**local-tested** means scoped offline evidence. **partial** means
further implementation or validation. **live-gated** requires separate
environment or human evidence. **backlog** has no implementation claim.

| Status | Tasks |
|---|---:|
| backlog | 0 |
| live-gated | 10 |
| local-tested | 17 |
| partial | 23 |

## Phase 0 — Correctness blockers

| Task | Status | Evidence / boundary |
|---|---|---|
| T1 Build the collector → OneLake transport | partial | stage.py drains seven collector prefixes plus health. Local retry, replay, conflicts and injected Blob client tests. Live OneLake client, scheduling and durability unverified. |
| T2 Convert bronze to MERGE; define and document natural keys | partial | Six-hour replay and immutable file identities preserve legitimate duplicates. Overlapping snapshots and legacy rebaseline require source-specific handling. |
| T3 Fix the credential-drift rule; add semantic validation so this class cannot recur | local-tested | Rule condition validator and datasource observation regression; actual Activator delivery not verified. |
| T4 Reconcile the alert specification into one source of truth | local-tested | Generated rule documentation sync check. |
| T5 Implement real SCD2 on `gold_dim_gateway` | local-tested | Local SCD2 integration/replay test. |
| T6 Implement the Activity-Events attribution fallback | local-tested | Delta and Parquet test direct precedence, unique nearest nonmock dataset within 60 seconds on the same request, ties and missing evidence. Live coverage unknown. |
| T7 Materialize schema-drift warnings to a queryable table | local-tested | Header-only drift persisted and replay regression. |
| T8 Stop silently swallowing table-read failures | local-tested | Read failure classification and missing-input checks. |
| T9 Collapse the duplicated parsers and fix the false test coverage | local-tested | The Bronze notebook uses shared parsing, casting, identity and mashup helpers. Raw Spark CSV and JSON envelopes retain distinct input readers. |
| T10 Fix collector silent-failure modes and spool-path discovery | partial | Content checkpoints, event overlap and journal recovery tested on hosted Windows. Live retention and service paths remain open. |

## Phase 1 — Operational observability

| Task | Status | Evidence / boundary |
|---|---|---|
| T11 Pester suite for all seven collectors + bring them into CI lint scope | local-tested | All seven collectors covered. [Windows](https://github.com/mattamundson/pbi-gateway-monitoring/actions/runs/52457577186/job/162613628393) passed 100 tests in eight suites with pinned imports. [Lint](https://github.com/mattamundson/pbi-gateway-monitoring/actions/runs/52457577248) passed. |
| T12 Cover the fifteen untested bronze ingest functions | local-tested | Runtime call coverage for Bronze ingest entry points plus Delta tenant and capacity fixtures. Optional unmapped FPM gateway import fails explicitly. |
| T13 Pipeline run log + heartbeat + external dead-man's switch | partial | Optional gateway layer attempt log, SQLite row counts and standalone monitor exit tests. External heartbeat export, scheduling and notification unverified. |
| T14 Validate the Activator rule set — schema and semantics | local-tested | Rule schema/vocabulary validation and negative-control suite; live transitions remain unverified. |
| T15 Validate the KQL assets | local-tested | Kusto.Language parses six assets against declared tables in CI and rejects a misspelled column. Eventhouse execution unverified. |
| T16 Contract tests on the collector→parser boundary | local-tested | Shared envelope and header contracts, all collector output families, Spark rejection of renamed CSV and network fields. No vendor capture attestation. |
| T17 Data-quality gates at each medallion layer | partial | Offline layer policy tests and Spark grain controls. Persistent quality quarantine, historical baselines and production alert routing pending. |
| T18 Golden-snapshot and property-based regression protection | local-tested | Exact seed-42 Spark snapshot plus randomized null, ordering and duplicate checks. Fleet population CV and hourly sample CV are distinct. |

## Phase 2 — Live pilot

| Task | Status | Evidence / boundary |
|---|---|---|
| T19 Pre-pilot capacity and state audit | live-gated | Capacity, region, cost, provisioning and stop checklist in VALIDATED.md. No resources requested. |
| T20 Execute Track A — measure the flagship match rate | live-gated | Rate script returns overall and workload counts plus misses. Requires scoped gateway input and Workspace Monitoring. |
| T21 Build the attribution-gap classification protocol | partial | Offline classifier separates timing, unsupported kinds, monitoring gaps, unknowns and suspected defects. Routed-item map, measured pilot and panel pending. |
| T22 Execute Track B and close the U-matrix | live-gated | Pilot guide links the validation matrix. Requires observed host, tenant, version and SKU evidence. |

## Phase 3 — Forward testing

| Task | Status | Evidence / boundary |
|---|---|---|
| T23 Fault-injection harness | partial | Seven synthetic rule scenarios include six fault families and recovery. No active fault induction or measured service latency. |
| T24 Alert log and operator verdict intake | local-tested | SQLite gold_alert_log, idempotent replay, pending queue and CLI verdict intake with one-to-one independent incident links. Activator ingestion pending. |
| T25 Day-0 calibration | live-gated | Per-host p1, p50, p90 and p99 tested offline. Tenant baseline and threshold approval require observations. |
| T26 Shadow-mode operation | live-gated | Shadow ledger and 24-hour review checks available. No elapsed pilot window or independent coverage sign-off. |
| T27 Precision/recall analysis and threshold tuning | local-tested | Per-rule Wilson intervals and missed incidents tested including no evidence and pending reviews. No tenant performance claim. |
| T28 Canary promotion | live-gated | Conservative review gate tested. Requires independent completeness review, sufficient real evidence and an authorized canary. |

## Phase 4 — Enterprise readiness

| Task | Status | Evidence / boundary |
|---|---|---|
| T29 Privacy posture on the flagship feature | partial | Minimized scanner and activity projections, optional keyed pseudonyms, aggregate pilot guidance and privacy review. No automated purge or legacy cleanup. |
| T30 Row-level security | partial | Workspace and cluster grant reference denies unknown principals. Model roles, propagation, export and tenant denial tests pending. |
| T31 Fleet-shaped configuration | local-tested | Fleet defaults, overrides and unique host aliases. Real Spark aggregation across 100 synthetic nodes in ten equally named clusters. |
| T32 Infrastructure as code | partial | Terraform workspace and lakehouse on existing capacity. Mock plans only. Identity, vault, promotion and live provisioning pending. |
| T33 Fleet collector deployment | partial | Checksum manifest and side-by-side Ansible staging play. YAML parsing only. Real Windows rollout and rollback drills pending. |
| T34 Versioning, migrations, and support contract | partial | Development marker, changelog and side-by-side migration_001_event_keys.py rehearsal. No live schema registry, upgrades or certification. |
| T35 Supply chain and security review pack | partial | Hash-pinned Python, module lock, declared CycloneDX inventory, monthly update configuration and SECURITY.md. Full runtime SBOM and review remain. |
| T36 SLOs, error budget, and runbook restructure | local-tested | Offline SLO calculations, error budget and incident runbook for all nine rules. Live monitoring needs independent receipts. |

## Phase 5 — Report validation

| Task | Status | Evidence / boundary |
|---|---|---|
| T37 Automate everything about the model that can be automated | partial | Checks generated outputs, qualified references, dependency cycles and layout. Desktop bindings, engine validation and rendering remain. |
| T38 Report parity and trend pages | partial | 20-page design including six investigation views, date trends and attribution gaps. Raw detail and measured pilot comparison require additional data and binding. |
| T39 Human validation gates | live-gated | Human gates in VALIDATED.md need Desktop, role-based test users, query traces and sign-off. |

## Phase 6 — Real-time detection

| Task | Status | Evidence / boundary |
|---|---|---|
| T40 Stream telemetry via Eventstream custom endpoint | partial | Immutable event replay and conflict detection simulated locally. Eventstream provisioning, producer and latency tests remain. |
| T41 Activator rules as code | partial | Versioned predicates, documentation sync and drift comparison tested. No deployed Activator export or synchronization. |

## Phase 7 — Prediction

| Task | Status | Evidence / boundary |
|---|---|---|
| T42 Native KQL anomaly detection and forecasting, scheduled | partial | CPU and spool KQL analyzed, linear forecast reference tested. Scheduling, live output and lead-time measurements pending. |
| T43 Escalate to multivariate only if the univariate approach under-detects | live-gated | Conditional experiment deferred until measured univariate misses justify a multivariate model. |

## Phase 8 — Explanation

| Task | Status | Evidence / boundary |
|---|---|---|
| T44 Fabric Data Agent for root-cause explanation | partial | Evidence-only packet with unconfirmed cause and follow-up guidance. No Fabric agent or live evaluation. |

## Phase 9 — Human-approved remediation design

| Task | Status | Evidence / boundary |
|---|---|---|
| T45 Decide and document the on-prem action bridge | partial | Outbound polling decision and rejected designs documented in SECURITY-PRIVACY.md. External security review pending. |
| T46 Closed-loop remediation with tiered approval | partial | Inert transition rehearsal covers stop, maintenance, approval timeout, attempt budget and verification. No worker, durable dispatch or automatic action. |
| T47 Autonomy safety validation | live-gated | Synthetic stop checks exercise 1,000 proposals. Full shadow, independent verification and supervised game day remain. |

## Phase 10 — Release and adoption

| Task | Status | Evidence / boundary |
|---|---|---|
| T48 Application and security review pack | partial | Review materials in SECURITY.md, VALIDATED.md and docs/SECURITY-PRIVACY.md. Actual grants, runtime egress, retention and sign-off remain. |
| T49 v1.0.0 release | live-gated | Unreleased development snapshot. No v1 tag, compatibility certification or published release. |
| T50 Fork onboarding and the pilot-adopter program | partial | UPSTREAM.md, local quickstart and sanitized pilot form. Independent adopter evidence remains outstanding. |
