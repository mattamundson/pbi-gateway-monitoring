# Offline acceptance and operator guide

Use this guide for repeatable experiments on a development machine. The [ledger](TASKLIST.md) records the boundary for each task. See [pilot gates](../VALIDATED.md) for evidence required before deployment.

## Reproduce a clean run

From the repository root with Python 3.12, use an empty temporary directory for the ledger. The simulation writes synthetic alerts only. Never reuse that file for real investigations.

```sh
python scripts/run_local_checks.py
python -S starter/operations/shadow.py simulate
python -S starter/operations/fleet.py
python -S starter/operations/inventory.py
python -m pip install --require-hashes -r requirements-dev.txt
python scripts/run_local_checks.py --spark
dotnet run --project starter/tests/KqlCheck
```

The final three commands require additional runtimes or package downloads. Use JDK 17, .NET 8 and the CI Python platform. The dependency inventory covers declared packages. Platform libraries, downloaded Spark JARs and runtime transitives require a separate deployment inventory. Test an intentional fixture change on a disposable branch. The seed-42 comparison fails on changed counts, including 175 matches in 200 synthetic executions, 36 exact triage matches, one time-window match and six gateway-only cases. Fleet-wide population CV in this snapshot differs from the production hourly sample CV. Both calculations have explicit tests.

## From a closed file to Bronze

1. Keep one collector output directory per host. The sender handles all seven filename prefixes plus health sidecars. It ignores unknown names, state and temporary files. Keep separate input and output directories. A single drainer owns each local manifest.
2. Run `python starter/operations/stage.py SOURCE LANDING --node gw-01` against synthetic files. Wait at least 60 seconds after the final write. The sender checks file stability and [the contract](../starter/schemas/bronze_contract.json), retains the source and fails the command if any recognized file is rejected. An immutable file with an existing name and different bytes requires investigation. Held files remain for the next run. This wait cannot turn a changing CSV into a closed snapshot.
3. Repeat the command. The source alias and original name determine a single flat destination key compatible with the notebook glob. Verify the read-back length and digest. Delete neither the manifest nor the source during recovery. Retry timeouts and transient responses with bounded backoff. Six hours of closed files remain eligible because there is no age cutoff. Draining the same files under different host aliases would duplicate them.
4. Set `GATEWAYMON_LANDING_ROOT` to the test landing folder for the gateway Bronze notebook. Stage only one representation of each source. Preserve within-file duplicate rows. Bronze uses path and content version, Silver enforces execution grain. A different path with overlapping data requires source-specific reconciliation.
5. For a future authorized pilot, `BlobSink` accepts an authenticated Azure Storage container client scoped to a workspace GUID plus the lakehouse GUID. The adapter writes under `Files/bronze_landing` with overwrite disabled. Use a narrowly scoped workload identity and verify conditional create, transient failures and read-back on a disposable target. The default command only creates local files. The SDK client, identity provisioning, scheduling, source cleanup and actual OneLake semantics remain pilot responsibilities. The local queue lets collection continue during an outage without depending on the gateway for its own monitoring.

## Observe the monitor

Set `GATEWAYMON_RUN_LOG` to a separate writable test table path to opt the gateway Bronze, Silver and Gold entry points into append-only attempt logging. Pass a fresh shared `GATEWAYMON_RUN_ID` per orchestration attempt to correlate layers. Each attempt records start and either success or failure. A start with no terminal status is incomplete. A completed invocation can still have no input. Check source freshness separately. Tenant extraction has separate counts. The SQLite harness records row counts independently and has no automatic Delta replication.

```sh
python starter/operations/shadow.py --db gateway-ops.sqlite simulate
python starter/operations/watchdog.py gateway-ops.sqlite simulation
python starter/operations/watchdog.py gateway-ops.sqlite absent
python starter/operations/shadow.py --db gateway-ops.sqlite pending
```

Expect exit codes 0 and 2 for the two watchdog commands. Run outside the monitored scheduler in a pilot. Route nonzero exit or failure of the watchdog itself to the monitoring owner via a separate channel. The reference check uses only successful completions, fails on unknown layers or future clocks and goes stale after three missed intervals. For the Spark path, serialize `heartbeat_snapshot(spark.read.format("delta").load(path))` from `gateway_bronze_lib` as JSON. Publish it atomically to the observer and run `python -S starter/operations/watchdog.py heartbeat.json bronze silver gold`. The snapshot contains only version and last successful epoch seconds by layer. Exit 3 means unreadable or invalid input. A live transfer, independent scheduler and notification route are still required.

| Control | Proposed objective | Evidence and response |
|---|---|---|
| Heartbeat | Age ≤10 min in ≥99% of monthly five-minute windows | Include every expected interval, including nulls. Budget is floor(0.01 × expected) misses. When spent, pause rollout and investigate collection. |
| Pipeline | Bronze to Gold p95 ≤20 min | Pair successful runs by orchestration ID. Record incomplete runs separately. Check skew, backlog and rejected batches. |
| Delivery | ≤5 min from confirmed breach to receipt | Compare recorded breach with independent receipt time. Count missing receipts as incidents. Verify routing before tuning predicates. |

`controls.slo` expects complete interval coverage and paired durations in minutes. Missing delivery samples cannot be inferred from durations alone. The offline Bronze policy quarantines stale or invalid rows and raises volume warnings outside 0.5–2 times the seven-day median. Silver rejects null, duplicate, missing or unknown-node execution keys. Gold compares counts by group, rejects impossible totals and percentages and reports missing groups. These pure policy tests supplement the existing Spark grain and reconciliation checks. They do not install quarantine tables or publish an alert.

## Rehearse an incident and review a verdict

The harness evaluates the seven enabled JSON predicates with SQLite. It exercises healthy, breached, sustained and recovered states. The refresh case represents gateway query errors and does not force a service refresh. A first-sample detection at time zero means the first supplied observation breached. It says nothing about notification latency.

For an isolated shadow ledger, use `replay` with one ordered batch at a time for a single entity and rule. UTC timestamps and cadence are integer seconds. Replays require the same evidence. A gap interrupts debounce. Consecutive breaches persist across invocations in the same ledger. Exact overlaps return the original decision. A malformed batch rolls back as a unit. Use a separate ledger for a changed cadence, revised predicate or late correction. Rebuild old ledgers from the original observations before resuming because prior alerts alone do not establish the streak.

```json
{"rule":"gateway-offline","entity":"node-a","cadence":300,"samples":[
  [300,{"status_current":"Live","heartbeat_age_minutes":5}],
  [600,{"status_current":"Offline","heartbeat_age_minutes":5}],
  [900,{"status_current":"Live","heartbeat_age_minutes":2}]
]}
```

```sh
python starter/operations/shadow.py --db gateway-ops.sqlite replay sample.json
python starter/operations/shadow.py --db gateway-ops.sqlite incident case1 gateway-offline node-a 600 ticket1
python starter/operations/shadow.py --db gateway-ops.sqlite review ALERT_ID TP verified --incident case1
python starter/operations/shadow.py --db gateway-ops.sqlite score gateway-offline 0 2592000
```

Use the returned ID. For false positives use `review ALERT_ID FP reason-code`. Keep notes free of identifiers. Record independent truth even for misses. The prototype accepts one linked incident per alert within one hour for the same entity and rule. Investigate boundary cases manually. Label within 24 hours. Pending alerts are excluded from precision and block promotion. Recall compares confirmed matches with all independently logged incidents. An empty denominator yields null.

Freeze the baseline before activation. Compute nearest-rank p1, p50, p90 and p99 per host and metric with `shadow.calibrate`. Review low-tail disk and high-tail memory or utilization separately. Preserve the original threshold set as the rollback target. Record completeness daily. After 30–60 days with at least 30 reviewed alerts per rule, require the lower 95% Wilson bounds to clear 80% precision and 90% recall before a one-host notification canary. Rare events may need months. The CLI never asserts coverage completeness. A 98% lower precision bound permits only a human action review. Any false positive, missed incident or SLO regression pauses expansion. Roll back to shadow, retain evidence and re-evaluate the changed rule on a new window.

## Incident response

Use the named read-only diagnostic in a restricted SQL endpoint. Restrict results to the affected entity and UTC interval before exporting any aggregate. The final two rules remain disabled.

| Symptom | First checks in order | Diagnostic | Recovery and escalation | Related signal |
|---|---|---|---|---|
| Offline | Collector freshness, host power, service state | `SELECT GatewayObjectId, heartbeat_age_minutes, status_current FROM gold_gateway_health` | Restore collection first. Escalate confirmed service loss to Windows operations. | Network |
| Critical disk | Free space, backlog, volume mapping | `SELECT GatewayHostName, FreeSpacePct FROM bronze_disk_spool` | Limit new load through change control. Escalate capacity to storage. Never delete active spool files. | Forecast |
| Credential drift | Probe source, transient failures, owner rotation | `SELECT StatusSource, Status FROM gold_gateway_datasources` | Ask datasource owner to verify and re-probe. Escalate persistent rejection to identity operations. | Errors |
| Error spike | Window size, source failures, OS evidence | `SELECT error_rate_pct, query_count_5min FROM gold_gateway_query_windows` | Isolate affected source and validate a retry in test. Escalate repeated errors to dataset owner. | Credential drift |
| Mashup memory | Host pressure, concurrency, expensive queries | `SELECT HostName, peak_working_set_mb FROM gold_mashup_health` | Review schedule and query folding. Escalate to workload owner. | CPU |
| Schema drift | Missing column, renamed unit, upgrade | `SELECT severity, missing_columns FROM bronze_schema_warnings` | Quarantine, map the field and replay a copy. Escalate to ingestion owner. | Errors |
| Network | NIC selection, sustained traffic, relay latency | `SELECT GatewayObjectId, network_utilization_pct_avg FROM gold_gateway_health` | Stagger transfers with approval. Escalate persistent saturation to network operations. | Offline |
| CPU anomaly | Missing samples, workload mix | Run [CPU KQL](../starter/kql/02_anomaly_forecast.kql) | Review baseline with capacity owner before enabling. | Mashup |
| Spool forecast | Missing bins, recent trend | Run [forecast](../starter/kql/05_spool_forecast.kql) | Compare against observed exhaustion with storage owner. | Critical disk |

On-call owner ____ · independent monitor route ____ · gateway escalation ____ · data owner ____ · rollback approver ____.

## Fleet replay and prediction

Run from the repository root with Python 3.12.

```sh
python -S starter/operations/rehearsal.py
python -S starter/operations/rehearsal.py --compare starter/alerting/activator-rules.json
```

The first command uses an isolated in-memory database. Each of 100 hosts supplies six observations for each of seven enabled rules. A batch boundary interrupts the breach. A second pass replays all observations. Expect 4,200 observations, 700 stored alerts and 100 per rule. The second command is a self-comparison control. Substitute a reviewed export in the repository format. A changed rule returns exit 1. Raw Activator exports need conversion.

The synthetic disk holds 200 GiB and starts with 90 GiB free. It loses 1 GiB per five-minute bin. At each step the linear fit uses only 72 completed observations. At bin 75 the next six bins first project below 10 GiB. At bin 81 observed free space first falls below 5%. This 30-minute lead is specific to a noiseless ramp. Flat and incomplete histories serve as negative controls. The disabled forecast rule stays disabled. This exercise measures neither Kusto accuracy nor live notification latency.

## Streaming and explanation

Use the stream simulator to verify deduplication by host, source and record ID. Reject conflicting replays. Compare exported rule definitions with `controls.drift` including condition, grouping, transition, enabled state and action. A real Eventstream endpoint, resource definitions, export adapter and drift schedule are pending.

Evaluate the CPU and spool queries every five minutes on completed bins in an approved pilot. Require uninterrupted history. Store outputs and check false alerts and lead time against a reactive baseline before enabling any rule. The synthetic linear test is a reference calculation. Only consider a multivariate model after measured misses demonstrate a need.

For a future read-only explanation agent, give access only to scoped aggregate evidence. Require the alert ID, time, source table and exact predicate. Cite each supporting observation, label hypotheses, abstain on missing or conflicting evidence and request independent verification. Never retrieve raw query text, identities or connection details. The local evidence packet has no model or action connection.
