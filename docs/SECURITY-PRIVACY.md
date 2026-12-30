# Deployment review worksheet

An adopting organization should identify its data controller, purpose, reviewing team, approved regional boundary and retention policy before collection. The time limits here are proposed pilot maxima. The repository installs no purge schedule.

| Data and location | Exposure | Proposed pilot maximum |
|---|---|---|
| Closed collector files, manifest, Windows events and Bronze | Hostnames, source details, identifiers, free text and possible personal data | 48 hours for raw diagnostics after reconciliation, subject to approved holds |
| Activity and scanner snapshots | Restricted IDs, item names and optional keyed user pseudonyms | 7 days including recoverable copies |
| Restricted Silver investigation tables | Linkable execution and incident keys, error text | 7 days |
| Scoped Gold summaries and operator ledger | Counts, entity aliases, reason codes | 30 days or approved shadow-study window |

The activity writer uses a field allowlist before JSON or Delta persistence. With no key it suppresses UserId. Supply a tenant-specific secret of at least 32 random bytes through a secret store as `GATEWAYMON_IDENTITY_KEY` to enable HMAC-SHA256 pseudonyms. Rotate under change control. The combination `PSEUDONYMIZE_IDENTITY=0` and `GATEWAYMON_ALLOW_RAW_IDENTITY=1` permits identified activity and requires prior approval. Scanner requests omit expressions, lineage, datasource details and artifact users. The stored scanner projection keeps workspace and item identifiers and names. Neither control sanitizes pre-existing records, refresh errors, gateway CSVs or source Workspace Monitoring. Treat pseudonyms as linkable. The KQL join examines principals internally and projects identifiers only. Use aggregate reporting for broader audiences.

Treat bronze_query_aggregation as restricted raw gateway logs. It retains the original CSV body and may contain identifying text. Restrict access and apply the same retention, hold and purge review as the source. The bronze_query_quarantine index omits the body but still has linkable execution keys. Keep both outside shared reporting. Shadow SQLite files persist observations across batches and need separate local retention controls.

For a subject request, verify authorization through the privacy owner. Resolve all applicable key versions inside the protected environment. Trace activity, incident references, downstream copies, extracts, caches and backups. Observe holds. Rebuild affected projections, reconcile unaffected counts and record redacted evidence of purge or approved expiry, including Delta history and backup retention. On retirement, stop schedules, revoke workload grants and sessions, retire keys after required lookups, inventory residual data and obtain independent sign-off.

## Proposed access boundaries

| Principal | Permitted scope | Denial test |
|---|---|---|
| Collector | Read designated counters, channels and log folders. Write local staging. | No service control or gateway administration |
| Uploader | Create and read back only the approved landing scope | Other workspace, deletion and replacement denied |
| Scanner | Approved read-only admin APIs with explicit scope | No tenant changes |
| Transform | Read input and write assigned tables in one environment | Production writes denied from test |
| Report reader | Curated rows for an assigned workspace and cluster | Unknown, unassigned and cross-workspace identities receive zero rows |
| Monitor | Read liveness summaries, send through independent route | No access to diagnostic payloads |

Record effective permission tests with a separate low-privilege identity. If the target cannot enforce a proposed boundary, isolate the workload or stop rollout. For RLS, build a reviewed grants bridge at principal × workspace × cluster grain, constrain dimensions on both keys and test every propagation path, including exports. Exclude facts without an unambiguous path from the shared model. `fleet.visible` is only a fail-closed reference decision. No deployed role or tenant isolation is claimed.

Review egress by process. The notebook admin calls target `api.powerbi.com` and authentication uses `login.microsoftonline.com`. Lakehouse paths use `onelake.dfs.fabric.microsoft.com`. The optional container adapter is intended for `onelake.blob.fabric.microsoft.com`. Add the specific approved vault hostname, regional redirects, vendor cmdlet services and notification destinations only after observation and review. No blanket firewall allowlist is implied. Keep package installation separate from runtime. Store workload secrets in the approved vault, never in fleet manifests, CLI arguments or test artifacts.

## Decision record for a future action bridge

Prefer an outbound polling worker with a narrow, typed queue if a pilot is authorized. It trades response latency for a smaller command surface. A relay adds a persistent listener and a general remote-command facility grants more power than this design needs. No worker, queue or service control is installed.

Require scoped, expiring, single-use approval bound to an incident, host and action. Check global stop, maintenance and the per-host budget again immediately before dispatch. Limit attempts to three per 30 minutes. Append decisions to protected audit storage. Expire unanswered requests without action. Verify against a separate source, dead-letter failures and escalate. The pure rehearsal defaults to stopped and requires approval for every supported proposal. Its string transitions neither persist decisions nor execute commands.

| Proposal | Blast radius | Independent verification |
|---|---|---|
| Retry idempotent stage | Additional compute and duplicate writes | Reconcile keys, multiplicities and output versions |
| Restart one container | In-flight queries on that worker | Confirm affected request outcomes and memory recovery |
| Restart gateway | All in-flight operations on a node | Require capacity on peers and a successful test refresh |
| Credentials, membership, configuration or spool deletion | Possible fleet outage or data loss | Denied. Use a separate reviewed change |

Do not advance until a reviewer approves the boundary, the triggering rule passes its full shadow window, the precision gate holds and operators demonstrate an effective independent kill switch under representative load.
