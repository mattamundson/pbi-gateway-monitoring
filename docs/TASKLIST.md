# Implementation task list

> Generated from [roadmap_tasks.json](roadmap_tasks.json). Regenerate with
> `python scripts/render_tasklist.py`. The historical project roadmap is
> not the portfolio graduation gate; see [Engineering review](ENGINEERING-REVIEW.md).

Status: **local-tested** = scoped local evidence, not deployed; **partial** =
remaining implementation/validation; **live-gated** = separate authorized
live work; **backlog** = no completion claim.

| Status | Tasks |
|---|---:|
| backlog | 23 |
| live-gated | 11 |
| local-tested | 7 |
| partial | 9 |

## Phase 0 — Correctness blockers

| Task | Status | Evidence / boundary |
|---|---|---|
| T1 Build the collector → OneLake transport | live-gated | Local collector outputs and staged-file ingestion exist; transport to OneLake not validated. |
| T2 Convert bronze to MERGE; define and document natural keys | partial | Immutable file-version retries tested locally; logical overlap, original-table migration and volume remain open. |
| T3 Fix the credential-drift rule; add semantic validation so this class cannot recur | local-tested | Rule condition validator and datasource observation regression; actual Activator delivery not verified. |
| T4 Reconcile the alert specification into one source of truth | local-tested | Generated rule documentation sync check. |
| T5 Implement real SCD2 on `gold_dim_gateway` | local-tested | Local SCD2 integration/replay test. |
| T6 Implement the Activity-Events attribution fallback | backlog | No completion claim; consult implementation and applicable current verification. |
| T7 Materialize schema-drift warnings to a queryable table | local-tested | Header-only drift persisted and replay regression. |
| T8 Stop silently swallowing table-read failures | local-tested | Read failure classification and missing-input checks. |
| T9 Collapse the duplicated parsers and fix the false test coverage | partial | Shared parser and local tests; both raw and collector-envelope paths still exist; no production parity claim. |
| T10 Fix collector silent-failure modes and spool-path discovery | partial | Content checkpoints, event overlap and journal recovery tested on hosted Windows. Live retention and service paths remain open. |

## Phase 1 — Operational observability

| Task | Status | Evidence / boundary |
|---|---|---|
| T11 Pester suite for all seven collectors + bring them into CI lint scope | local-tested | All seven collectors covered. [Windows](https://github.com/mattamundson/pbi-gateway-monitoring/actions/runs/52457577186/job/162613628393) passed 100 tests in eight suites with pinned imports. [Lint](https://github.com/mattamundson/pbi-gateway-monitoring/actions/runs/52457577248) passed. |
| T12 Cover the fifteen untested bronze ingest functions | partial | Local regressions cover selected Bronze contracts including event record identity; not comprehensive collector coverage. |
| T13 Pipeline run log + heartbeat + external dead-man's switch | partial | Per-host collector status snapshot; independent dead-man and whole-pipeline operations not validated. |
| T14 Validate the Activator rule set — schema and semantics | local-tested | Rule schema/vocabulary validation and negative-control suite; live transitions remain unverified. |
| T15 Validate the KQL assets | backlog | No completion claim; consult implementation and applicable current verification. |
| T16 Contract tests on the collector→parser boundary | partial | Inventory and log-envelope fixtures; remaining collector contracts require Windows evidence. |
| T17 Data-quality gates at each medallion layer | partial | Selected grain/replay and missing-input gates; quality controls are not comprehensive. |
| T18 Golden-snapshot and property-based regression protection | partial | Targeted regression fixtures; golden snapshots and property-based tests are not attested. |

## Phase 2 — Live pilot

| Task | Status | Evidence / boundary |
|---|---|---|
| T19 Pre-pilot capacity and state audit | live-gated | Separate authorized live acceptance required; no current claim. |
| T20 Execute Track A — measure the flagship match rate | live-gated | Separate authorized live acceptance required; no current claim. |
| T21 Build the attribution-gap classification protocol | live-gated | Separate authorized live acceptance required; no current claim. |
| T22 Execute Track B and close the U-matrix | live-gated | Separate authorized live acceptance required; no current claim. |

## Phase 3 — Forward testing

| Task | Status | Evidence / boundary |
|---|---|---|
| T23 Fault-injection harness | live-gated | Separate authorized live acceptance required; no current claim. |
| T24 Alert log and operator verdict intake | live-gated | Separate authorized live acceptance required; no current claim. |
| T25 Day-0 calibration | live-gated | Separate authorized live acceptance required; no current claim. |
| T26 Shadow-mode operation | live-gated | Separate authorized live acceptance required; no current claim. |
| T27 Precision/recall analysis and threshold tuning | live-gated | Separate authorized live acceptance required; no current claim. |
| T28 Canary promotion | live-gated | Separate authorized live acceptance required; no current claim. |

## Phase 4 — Enterprise readiness

| Task | Status | Evidence / boundary |
|---|---|---|
| T29 Privacy posture on the flagship feature | backlog | No completion claim; consult implementation and applicable current verification. |
| T30 Row-level security | backlog | No completion claim; consult implementation and applicable current verification. |
| T31 Fleet-shaped configuration | backlog | No completion claim; consult implementation and applicable current verification. |
| T32 Infrastructure as code | backlog | No completion claim; consult implementation and applicable current verification. |
| T33 Fleet collector deployment | backlog | No completion claim; consult implementation and applicable current verification. |
| T34 Versioning, migrations, and support contract | backlog | No completion claim; consult implementation and applicable current verification. |
| T35 Supply chain and security review pack | backlog | No completion claim; consult implementation and applicable current verification. |
| T36 SLOs, error budget, and runbook restructure | backlog | No completion claim; consult implementation and applicable current verification. |

## Phase 5 — Report validation

| Task | Status | Evidence / boundary |
|---|---|---|
| T37 Automate everything about the model that can be automated | partial | Generated report and model checks, relationship grain and Spark output columns. Desktop rendering, DAX execution and live bindings remain open. |
| T38 Report parity and trend pages | backlog | No completion claim; consult implementation and applicable current verification. |
| T39 Human validation gates | backlog | No completion claim; consult implementation and applicable current verification. |

## Phase 6 — Real-time detection

| Task | Status | Evidence / boundary |
|---|---|---|
| T40 Stream telemetry via Eventstream custom endpoint | backlog | No completion claim; consult implementation and applicable current verification. |
| T41 Activator rules as code | backlog | No completion claim; consult implementation and applicable current verification. |

## Phase 7 — Prediction

| Task | Status | Evidence / boundary |
|---|---|---|
| T42 Native KQL anomaly detection and forecasting, scheduled | backlog | No completion claim; consult implementation and applicable current verification. |
| T43 Escalate to multivariate only if the univariate approach under-detects | backlog | No completion claim; consult implementation and applicable current verification. |

## Phase 8 — Explanation

| Task | Status | Evidence / boundary |
|---|---|---|
| T44 Fabric Data Agent for root-cause explanation | backlog | No completion claim; consult implementation and applicable current verification. |

## Phase 9 — Human-approved remediation design

| Task | Status | Evidence / boundary |
|---|---|---|
| T45 Decide and document the on-prem action bridge | backlog | No completion claim; consult implementation and applicable current verification. |
| T46 Closed-loop remediation with tiered approval | backlog | No completion claim; consult implementation and applicable current verification. |
| T47 Autonomy safety validation | backlog | No completion claim; consult implementation and applicable current verification. |

## Phase 10 — Release and adoption

| Task | Status | Evidence / boundary |
|---|---|---|
| T48 Application and security review pack | backlog | No completion claim; consult implementation and applicable current verification. |
| T49 v1.0.0 release | backlog | No completion claim; consult implementation and applicable current verification. |
| T50 Fork onboarding and the pilot-adopter program | backlog | No completion claim; consult implementation and applicable current verification. |
