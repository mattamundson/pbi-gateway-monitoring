# Pilot evidence guide

Start with [synthetic data](../README.md#run-locally). A live pilot requires an authorized gateway, an approved workspace and a capacity owner. Confirm budget, region, monitoring availability, stop conditions, retention and cleanup before starting. Historical trial observations in [tenant findings](../LIVE-TENANT-FINDINGS.md) apply to that environment only.

## Track A · Workspace attribution

1. In an isolated workspace confirm monitoring is provisioned and the KQL database is queryable. Record the test interval in UTC. Use one known, non-sensitive gateway-routed dataset. Keep the gateway's local request identifiers in the test environment.
2. Run the four blocks in [the pilot query](../starter/kql/PILOT-identity-join-test.kql) separately. Check recent events, local request correlation, actual column names and the scope of the workspace. A single matching operation only demonstrates a possible join. Do not publish any returned rows.
3. Make the same window of gateway execution records available in the KQL database. Confirm table types against [the analyzer schema](../starter/tests/KqlCheck/Program.cs). Bronze Delta creation alone does not make the table queryable in KQL. Check gateway clock alignment, ingestion delay and row totals.
4. Inspect [the restricted join](../starter/kql/01_identity_join.kql). It accepts an operation only when at least one event has all three fields and the operation has a single principal, item and workspace. The output excludes principals and raw text. Repeated monitoring events do not multiply gateway rows.
5. Run [the complete rate script](../starter/kql/04_identity_match_rate.kql) together. A returns aggregate counts, B splits by workload and C aggregates misses. A zero denominator means unknown coverage. A workspace filter restricts matches only. Use a gateway input scoped to the same workspace or explicitly label the result fleet-wide.
6. Freeze the gateway cohort. Recheck misses against a wider monitoring interval. Resolve item types from independent routing and inventory evidence. A generic Dataflow or Report label cannot prove generation or pagination. Check actual workspace coverage. Use `shadow.classify` to distinguish timing, confirmed excluded workloads, monitoring disabled, unknowns and suspected defects. Investigate ambiguous events independently.
7. Report matched executions divided by all gateway executions alongside the eligible share of independently verified routed items and the breakdown of misses. Item share is a workload-mix indicator. It cannot bound the query match rate when workloads differ in frequency. Keep synthetic percentages out of live results.

## Track B · Collector, runtime and operator behavior

Use the [U1–U16 matrix](../research/phase5_validation.md) and [acceptance register](../VALIDATED.md). Verify evaluation context encoding, real gateway headers, service-account paths, cmdlet shape, module versions, clock skew, event rotation, file stability, restart recovery, infrastructure and delivery. Compare counts before and after retry. Record incomplete evidence as blocked. Use an isolated test machine for faults and explicit owner approval before interrupting a service.

The [pilot form](../.github/ISSUE_TEMPLATE/pilot-report.yml) accepts aggregate, sanitized observations. Include revision, validation IDs, gateway version, SKU, workload mix, sample size, elapsed time, assumptions and discrepancies. Never post raw logs, addresses, tenant or request identifiers, connection strings, query text, screenshots or credentials. Confirm cleanup with the capacity owner.
