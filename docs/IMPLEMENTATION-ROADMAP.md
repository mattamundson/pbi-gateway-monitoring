# Implementation roadmap

The July 21, 2026 proposal in [PR #7](https://github.com/mattamundson/pbi-gateway-monitoring/pull/7)
introduced 50 tasks across eleven phases. [PR #10](https://github.com/mattamundson/pbi-gateway-monitoring/pull/10)
proposed a generated checklist from a developer-local ledger. This repository now
maintains the same task IDs and phase ordering in a committed [ledger](roadmap_tasks.json)
and [generated task list](TASKLIST.md). Original proposals are retained in Git history.

**Current portfolio scope:** demonstrate reproducible pipeline design, local tests,
failure handling, code quality and transparent limitations; the [engineering
review](ENGINEERING-REVIEW.md) defines the actual graduation gate.

**Future product scope:** collector transport, production readiness, tenant
pilot, longitudinal evaluation, forecasting and explanation. These are
proposals, not validated capabilities. Human-approved remediation is design
research only. No automated host changes are enabled by this roadmap.

Sequencing:
1. Resolve local correctness and complete the hosted Windows and Spark checks.
2. Establish a secure, authorized staging and live-pilot plan before any paid
   tenant workload. Preserve prior data and test the migration contract.
3. Measure the real gateway/tenant behavior before claiming production
   reliability or alert effectiveness.
4. Evaluate operational and enterprise requirements before a release.

No external/private AI-tool state is needed to regenerate this public checklist.
See the generated task list for status definitions. Offline evidence is scoped to the documented fixtures. Independent operators must verify live behavior.
