# Compatibility and release gates

The [workflow history](https://github.com/mattamundson/pbi-gateway-monitoring/actions/workflows/tests.yml) is revision-specific. Match the commit SHA to the reviewed tree. See the [test commands](docs/OFFLINE-ACCEPTANCE.md), [security review](docs/SECURITY-PRIVACY.md) and [task ledger](docs/TASKLIST.md).

| Surface | Evidence available | Still unverified |
|---|---|---|
| Python 3.12, Spark 3.5.10, Delta 3.3.3, JDK 17 | Linux synthetic integration and replay suites | Managed Fabric runtime and throughput |
| Windows, PowerShell ≥7.4, DataGateway 3000.318.6, MicrosoftPowerBIMgmt 1.3.84 | Module import, command contracts, Pester results | Gateway binary version, service identity, real counters and tenant calls |
| Kusto.Language 12.4.1 | Semantic analysis against a declared schema, typo control | Real table schema, plugin availability, query results and latency |
| Terraform 1.11.4 and Fabric provider 1.10.0 | Backend-free validation and mocked plan | Authorization, capacity SKU, network policies and cost |
| Report source | Reproducible 20-page design, relationship, dependency and layout checks | Desktop binding, DAX evaluation, Direct Lake behavior, accessibility and RLS |

## Runtime upgrade policy

Keep the Python compatibility harness on the tested Spark 3.5 line. The isolated [Spark 4 proposal](https://github.com/mattamundson/pbi-gateway-monitoring/pull/22) conflicted with the prior Delta 3.2.1 pin. The isolated [Delta 4 proposal](https://github.com/mattamundson/pbi-gateway-monitoring/pull/23) requires a newer Spark runtime. Review a major migration together with Py4J, JDK, the managed runtime target, package hashes, schema compatibility and the complete Delta and Parquet suites. Routine version updates group related Python packages and workflow actions separately.

## Pilot record

All entries start **unverified**. Record pass, fail or blocked with UTC time, revision, sanitized evidence link, owner and reviewer. A missing result blocks promotion. Record each page and each role separately.

| Gate | Required evidence | Initial state |
|---|---|---|
| Capacity | Authorized SKU, region, available headroom, budget owner, shutdown plan and confirmed monitoring provisioning | Unverified |
| Live input | Service-account permissions, closed-file replay, six-hour outage recovery, no duplicates or lost records, clock and rotation tests | Unverified |
| Attribution | Workload split, query denominator, item eligibility, timing and unresolved gaps | Unverified |
| Report | Bind every field, inspect all pages at supported display sizes and verify keyboard order, contrast and empty states | Unverified |
| DAX | Compare UTC age to a fixed clock, p95 of 10 and 30 ms to 29 ms, selected date counts and filter propagation to hand calculations | Unverified |
| Query path | Capture Direct Lake and fallback traces in DAX Studio. Verify any relationship overrides individually | Unverified |
| Access | Role-by-role positive and negative checks, export and restricted-detail review | Unverified |
| Operations | Independent heartbeat, receipt times, fault recovery, shadow evidence, stop and rollback drills | Unverified |
| Sign-off | Operator, privacy, security and executive reviewers, support owner and accepted residual risk | Unverified |

## Upgrade and rollback

Use the numbered [event migration projection](starter/notebooks/migration_001_event_keys.py) on a disposable copy. It adds nullable keys, rejects incompatible existing types and compares old columns with duplicate-preserving differences in both directions. It performs no write. Pause writers, preserve table versions, model and host checkpoints, rehearse rollback, then build separate targets. Record the migration ID, input and output versions, evidence and approval in a deployment registry before any cutover. Restore the previous bindings and matching checkpoints together. Avoid simultaneous old and new writers.

From `starter/deploy/infra` use `terraform init -backend=false`, `terraform validate` and `terraform test` with the checked-in mock. Do not apply from CI. The template assumes an existing approved capacity. Vault, identity, item promotion and live lifecycle handling are outside this test. Keep dev, test and production state separate.

Render `python starter/operations/fleet.py > fleet-manifest.json` from a clean checkout. Review aliases, overrides and checksums. The [Ansible staging play](starter/deploy/fleet-stage.yml) expects a trusted manifest path, an explicit gateway_pilot inventory and the ansible.windows collection. Start with check mode on an isolated host. Stage side by side, verify digests and compare health before changing any scheduled task. Roll back by retaining the prior directory and restoring its task definitions, pinned modules and compatible state. Never replace a running collector in place. CI parses the YAML only.

No gateway build or Fabric SKU is certified. No production release or tag follows from synthetic success.
