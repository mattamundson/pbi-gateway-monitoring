# Microsoft Fabric gateway monitoring

I built this project to investigate failed Power BI refreshes. It brings gateway query logs, refresh history, and Windows events together in PySpark so an operator can see which records share a request ID and which only occurred close together. The pipeline writes Delta tables for reporting. The quickest way to review the code is the tenant inventory demo. It runs locally with Python 3.12 and synthetic data. A Fabric subscription and credentials are unnecessary.

## Five-minute review

Start with the [local demo](#run-locally), then follow one failed request through the [triage example](#trace-a-failure).

PowerShell collectors stage data for a PySpark pipeline. Delta Lake stores query-level evidence, gateway history and five-minute error rates. The [Power BI report](starter/report/) and [alert rules](starter/alerting/) are integration artifacts for a Fabric pilot.

**Validation scope.** The [engineering review](docs/ENGINEERING-REVIEW.md) covers Spark and Delta regressions with synthetic data. The [Windows job](https://github.com/mattamundson/pbi-gateway-monitoring/actions/runs/52574731408/job/162675774649) verified pinned module imports and ran 102 collector tests. Service calls in those tests use mocks. Production migration and live Fabric acceptance remain open. The [tenant findings](LIVE-TENANT-FINDINGS.md) describe earlier pilot observations. Live identity match rates remain unknown.

Run `python -S starter/operations/rehearsal.py` for a second review path. It splits seven rule scenarios across batches on 100 synthetic hosts. Expect 4,200 observations and exactly 700 alerts after replay. It also compares a rolling disk forecast with a reactive threshold. No action is dispatched. Review the [offline acceptance guide](docs/OFFLINE-ACCEPTANCE.md), [50-task ledger](docs/TASKLIST.md) and [deployment gates](VALIDATED.md) before using real data.

## Trace a failure

In the [triage regression](starter/tests/test_gateway_regressions.py), two failed queries on `host-a` share request `req`. The refresh record appears twice. Windows reports event 101 on `host-b` at the first failure time and event 202 on `host-a` midway between the two failures, 15 seconds from each.

| RequestId | QueryTrackingId | Selected Windows event | Reason |
| --- | --- | --- | --- |
| req | track-a | 202 | Same host, within the correlation window |
| req | track-b | 202 | A separate execution under the same request |

[Silver correlation](starter/notebooks/02_silver_correlate.py) keeps one row per failed execution. A duplicate refresh cannot multiply those rows. A nearby event is a lead for investigation. Establishing cause requires further evidence.

## Run locally

From the repository root, run the [tenant inventory smoke test](starter/tests/test_tenant_extract.py) with Python 3.12. It uses synthetic API responses and temporary JSON files. The `-S` flag keeps installed site packages such as PySpark out of this demo. No credentials or Fabric capacity are needed.

```sh
python -S starter/tests/test_tenant_extract.py
```

Expect `RESULT: ALL 4 TESTS PASSED` and four Gold outputs with 4 inventory items, 24 activities, 6 refreshable items and 60 capacity samples. Follow report `rp-1` from the [nested workspace fixture](starter/notebooks/00_tenant_extract.py) through [transform_inventory](starter/notebooks/01a_tenant_silver_gold.py).

To run the gateway example above and the Delta regressions, use a fresh Python 3.12 virtual environment and JDK 17. The first run needs access to Python packages and Maven artifacts or populated caches.

```sh
python -m pip install -r requirements-dev.txt
python scripts/run_local_checks.py --spark
```

For a quick review, run `python scripts/run_local_checks.py` with Python 3.12 alone. The [local runner](scripts/run_local_checks.py) generates synthetic fixtures, isolates JSON output and stops on the first failed command. Add `--portable` on Linux for lint and the three mock collector runs. See the [test setup](starter/tests/README.md) for dependencies.

| Verification | What to inspect |
| --- | --- |
| [Gateway regressions](starter/tests/test_gateway_regressions.py) | Delta replay, schema drift, query grain, host matching and late records. Set `GATEWAYMON_REGRESSION_FORMAT=parquet` for the separate local compatibility path. |
| [Medallion integration](starter/tests/test_medallion_spark.py) | PySpark transformations, gateway history and alert boundaries on temporary Parquet data |
| [Tenant API](starter/tests/test_tenant_api_contracts.py) and [Delta chain](starter/tests/test_tenant_delta_chain.py) | Mocked pagination and snapshot completeness, then writes to local registered Delta tables |
| [Windows runner](starter/tests/Run-WindowsCollectorValidation.ps1) | Native module imports and read-only host checks followed by Pester suites with mocked service calls |
| [Full test catalog](starter/tests/README.md) | Setup, portable collector commands and Windows workstation instructions |

See the [test workflow](.github/workflows/tests.yml), [lint workflow](.github/workflows/lint.yml) and [GitHub Actions runs](https://github.com/mattamundson/pbi-gateway-monitoring/actions) for the full checks and their status.

## Architecture and data contracts

```mermaid
flowchart LR
  A[Windows gateway and refresh history] --> B[PowerShell collectors]
  B --> C[Staged files and health records]
  C --> D[Bronze Delta]
  D --> E[Silver queries and triage]
  E --> F[Gold health, windows and history]
  G[Power BI admin APIs] --> H[Bronze tenant snapshots]
  H --> I[Gold inventory and refreshables]
  F --> J[Report model and alert rules]
  I --> J
```

| Stage | What one row represents | Design decision |
| --- | --- | --- |
| [Bronze](starter/notebooks/01_bronze_ingest.py) | A source record within a staged file version | Use URI and content hash for retry identity. Preserve duplicates inside the file. Moving a file or changing its contents creates a new version. |
| [Silver](starter/notebooks/02_silver_correlate.py) | One execution per `(RequestId, QueryTrackingId)` in `silver_query_execution` | Use both keys for QueryStart enrichment. Preserve missing attribution. Separate request matches from time-based candidates. |
| [Gold windows](starter/notebooks/03_gold_aggregate.py) | One gateway per completed five-minute UTC window | Recompute from retained Silver data. Reconcile only through the replay cutoff to preserve newer windows. |
| [Gold gateway dimension](starter/notebooks/03_gold_aggregate.py) | One version per gateway and validity interval | Preserve history in `gold_dim_gateway`. Use `gold_dim_gateway_current` for current-state joins. |
| [Tenant inventory](starter/notebooks/00_tenant_extract.py) | One item in an enumerated workspace in `gold_inventory` | Complete the scan before replacing the snapshot. Each Delta table commits separately. |

**Replay example.** The [window regression](starter/tests/test_gateway_regressions.py) starts with one success at 10:03 UTC. A late failure at 10:04 changes that window from 0% to 50% errors. A replay through 10:10 removes the now-empty 10:05 interval, preserves the later 10:10–10:15 interval and produces the same rows on a second run. This assumes Silver retains the full history being reconciled.

## Operational limits

- **Late Windows events.** The [event collector](starter/collectors/Collect-EventLog.ps1) rereads a bounded overlap (15 minutes by default), remembers event identities and journals pending publication. Records outside the overlap can be missed. Review legacy checkpoints and existing Bronze schemas before migration.
- **Missing data.** Set `GATEWAYMON_EXPECTED_HOSTS` to a comma-separated roster to detect wholly silent hosts. Health defaults to a 60-minute freshness limit (`GATEWAYMON_COLLECTOR_MAX_AGE_MINUTES`) and two minutes of allowed clock skew (`GATEWAYMON_CLOCK_SKEW_MINUTES`). Each listed host is expected to run every collector. An incomplete inventory has an unknown count, distinct from an observed zero.
- **Attribution.** [Network metrics](starter/collectors/Collect-NetworkMetrics.ps1) measure host traffic. Per-query bytes cannot be inferred. The [KQL identity join](starter/kql/01_identity_join.kql) compares gateway `RequestId` with Workspace Monitoring `OperationId`. Validate coverage by workload before drawing user-level conclusions. See the [design notes](docs/TECHNIQUE-query-identity-attribution.md) and [Microsoft reference](https://learn.microsoft.com/en-us/fabric/enterprise/powerbi/semantic-model-operations).
- **Operations.** The [engineering runbook](docs/ENGINEERING-REVIEW.md) covers recovery, retention and validation evidence. The [shared library](starter/notebooks/gateway_bronze_lib.py) supports both distributed raw CSV and collector JSON envelopes. Verify schema changes on both paths. Read [data handling](docs/SECURITY-PRIVACY.md) before staging diagnostics. Review [enterprise readiness](docs/ENTERPRISE-READINESS.md) before collecting user identities or retaining diagnostic data.

<a id="quickstart--fork-then-validate-in-30-min"></a>

## Optional Fabric pilot

1. Choose a [deployment approach](docs/DEPLOYMENT-DECISION.md). Review the [pilot prerequisites](docs/PILOT-GUIDE-START-HERE.md), [credential model](starter/config/credentials.md) and capacity costs with your administrators.
2. Validate PowerShell 7.4+ and the [pinned modules](starter/config/collector-modules.json) on a standard-mode Windows gateway. Review the [deployment notebook](starter/deploy/Deploy_GatewayMonitor.ipynb) and [collectors](starter/collectors/).
3. Stage one representation of each source and run Bronze, Silver and Gold in order. Reconcile file versions, execution counts and windows before connecting the report.
4. For an authorized Workspace Monitoring pilot, review the [match-rate notebook](starter/deploy/Deploy_MatchRate.ipynb). The [tenant extraction notebook](starter/deploy/Deploy_TenantExtract.ipynb) follows a separate path. See the [quickstart](QUICKSTART.md) and [pilot runbook](docs/RUNBOOK-F2-pilot.md).
5. Document observations using the [pilot template](.github/ISSUE_TEMPLATE/pilot-report.yml). Remove tenant identifiers, user data and raw logs before sharing.

## Honesty charter

Historical [research](research/), [coverage notes](PAIN-POINT-COVERAGE.md) and [tenant findings](LIVE-TENANT-FINDINGS.md) use the following labels. Check each result against the environment and test named in its evidence.

| Label | Meaning |
| --- | --- |
| `[Desk-Verified]` | Checked against documentation |
| `[Built-Local-Tested]` | Exercised with local fixtures |
| `[Built-Unverified]` | Implementation awaiting validation in the stated environment |
| `[Feasible-now]`, `[Feasible-with-effort]`, `[Experimental]` | Design assessments at different stages of investigation |
| `[Blocked-by-platform]` | A platform constraint reported at the time of review |
| `[STUB]` | A scaffold requiring further implementation |
| `[NET-NEW]`, `[ADAPTED]` | Source provenance, independent of test status |

After a pilot confirms a result, update the relevant label and coverage entry. Link the sanitized pilot issue in the pull request.

For design rationale and planned work, see [decisions](DECISIONS.md), [roadmap](docs/IMPLEMENTATION-ROADMAP.md) and [task list](docs/TASKLIST.md).

## License and attribution

Copyright 2026 Matt Amundson. Licensed under the [Apache License 2.0](LICENSE). See [NOTICE](NOTICE) for third-party attribution, including the report design references RuiRomano/pbigtwmonitor and GT-Analytics/fuam-basic. Retain applicable notices and mark modified files. See [contributing](CONTRIBUTING.md) for contribution terms.
