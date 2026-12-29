# =============================================================================
# 00_tenant_extract.py  |  Label: [NET-NEW]
#
# TENANT-BREADTH EXTRACT — feeds the enhanced "Nexus" report pages that the
# gateway-only collectors cannot fill: Tenant Overview, Timeline, Refresh
# Analytics, and (via 04_capacity_bridge) the CU measures.
#
# Produces bronze landing tables:
#   bronze_scanner_result   <- Power BI Admin Scanner API (inventory + lineage)
#   bronze_activity_events  <- Power BI Admin Activity Events API (usage/adoption)
#   bronze_refreshables     <- Power BI Admin "Refreshables" (Premium) API
# Downstream: 01a_tenant_silver_gold.py conforms these into gold_inventory /
#   gold_activities / gold_refreshables that the report + measures.dax bind to.
#
# WHY A SEPARATE PIPELINE (headwind, documented honestly):
#   The gateway collectors run on the gateway HOST and see only gateway logs.
#   Tenant inventory/usage lives behind the Fabric/Power BI ADMIN REST APIs and
#   must be pulled with a service principal that has admin read scopes + the
#   tenant setting "Allow service principals to use read-only admin APIs". This
#   is a different trust boundary, hence its own notebook (feature-flagged in
#   config.features.collectActivityEvents / collectInventory).
#
# AUTH: MSAL client-credentials for scope
#   https://analysis.windows.net/powerbi/api/.default  (SP secret from Key Vault).
#
# RATE LIMITS (respected via backoff below — do not raise blindly):
#   Scanner getInfo: 500 req/hr, 16 concurrent, <=100 workspaces/batch, results 24h.
#   Activity events: 200 req/hr, same-UTC-day window, 28-day lookback, continuationToken.
#   Docs:
#     https://learn.microsoft.com/en-us/rest/api/power-bi/admin/workspace-info-post-workspace-info
#     https://learn.microsoft.com/en-us/rest/api/power-bi/admin/get-activity-events
#     https://learn.microsoft.com/en-us/rest/api/power-bi/admin/datasets-get-refreshables-as-admin
#
# [Unverified] All REST calls require a live tenant + admin-scoped SP to validate.
#   In CI / local smoke this notebook runs in MOCK mode (TENANT_EXTRACT_MOCK=1),
#   emitting deterministic synthetic bronze so the medallion + report bind end-to-end
#   without network. Real match/coverage numbers only come from a live run.
# =============================================================================
from __future__ import annotations

import json
import os
import time
import datetime as dt
from typing import Any
from urllib.parse import unquote

# -- Spark is optional at import time so the module is unit-testable off-cluster --
try:
    from pyspark.sql import SparkSession
    import pyspark.sql.functions as F  # noqa: F401

    spark = SparkSession.builder.getOrCreate()
    _SPARK = True
except Exception:  # noqa: BLE001
    spark = None
    _SPARK = False

# HTTP is optional too (MOCK mode needs neither requests nor network).
try:
    import requests  # type: ignore

    _REQUESTS = True
except Exception:  # noqa: BLE001
    _REQUESTS = False

PBI_ADMIN = "https://api.powerbi.com/v1.0/myorg/admin"
PBI_SCOPE = "https://analysis.windows.net/powerbi/api/.default"
AUTHORITY = "https://login.microsoftonline.com"

MOCK = os.getenv("TENANT_EXTRACT_MOCK", "0") == "1"
LANDING_PATH = os.getenv("BRONZE_LANDING_PATH", "/tmp/nexus_lake/bronze")


# -----------------------------------------------------------------------------
# Auth
# -----------------------------------------------------------------------------
def acquire_token(tenant_id: str, client_id: str, client_secret: str) -> str:
    """Client-credentials token for the Power BI admin APIs (MSAL)."""
    if MOCK:
        return "MOCK_TOKEN"
    from msal import ConfidentialClientApplication  # imported lazily

    app = ConfidentialClientApplication(
        client_id,
        authority=f"{AUTHORITY}/{tenant_id}",
        client_credential=client_secret,
    )
    result = app.acquire_token_for_client(scopes=[PBI_SCOPE])
    if "access_token" not in result:
        raise RuntimeError(f"Token acquisition failed: {result.get('error_description', result)}")
    return result["access_token"]


def _get(url: str, token: str, params: dict | None = None) -> dict:
    """GET with 429/5xx-aware backoff. Honors Retry-After."""
    for attempt in range(6):
        r = requests.get(url, headers={"Authorization": f"Bearer {token}"}, params=params, timeout=120)
        if r.status_code == 429 or r.status_code >= 500:
            wait = int(r.headers.get("Retry-After", 2 ** attempt))
            print(f"[backoff] {r.status_code} on {url} -> sleep {wait}s")
            time.sleep(wait)
            continue
        r.raise_for_status()
        return r.json()
    raise RuntimeError(f"GET giving up after retries: {url}")


def _post(url: str, token: str, params: dict | None = None, body: Any = None) -> dict:
    for attempt in range(6):
        r = requests.post(
            url, headers={"Authorization": f"Bearer {token}"}, params=params, json=body, timeout=120
        )
        if r.status_code == 429 or r.status_code >= 500:
            wait = int(r.headers.get("Retry-After", 2 ** attempt))
            time.sleep(wait)
            continue
        r.raise_for_status()
        return r.json()
    raise RuntimeError(f"POST giving up after retries: {url}")


# -----------------------------------------------------------------------------
# Scanner API  (inventory + lineage)  — the async 4-step dance
# -----------------------------------------------------------------------------
def extract_scanner(token: str, modified_since: dt.datetime | None = None) -> list[dict]:
    """getModifiedWorkspaces -> postWorkspaceInfo(batch<=100) -> poll getScanStatus
    -> getScanResult. Returns list of raw scan-result JSON blobs."""
    if MOCK:
        return [_mock_scan_result()]

    # Bronze/Gold replace snapshots. The default MUST enumerate all workspaces;
    # a changed-workspace subset is not an authoritative tenant inventory.
    params = {}
    if modified_since is not None:
        params["modifiedSince"] = modified_since.strftime("%Y-%m-%dT%H:%M:%SZ")
    mod = _get(f"{PBI_ADMIN}/workspaces/modified", token, params=params)
    ws_ids = list(dict.fromkeys(w["id"] for w in mod))
    results: list[dict] = []
    for i in range(0, len(ws_ids), 100):  # <=100 workspaces per batch
        batch = ws_ids[i : i + 100]
        scan = _post(
            f"{PBI_ADMIN}/workspaces/getInfo",
            token,
            # Inventory needs item IDs and names only. Do not request artifact
            # principals, M/DAX expressions, datasource details or lineage.
            params={},
            body={"workspaces": batch},
        )
        scan_id = scan["id"]
        # poll status (500 req/hr budget; small sleeps)
        for _ in range(60):
            status = _get(f"{PBI_ADMIN}/workspaces/scanStatus/{scan_id}", token)
            state = status.get("status")
            if state == "Succeeded":
                break
            if state in {"Failed", "Cancelled", "Canceled"}:
                raise RuntimeError(f"Workspace scan {scan_id} ended in {state}; snapshot not published")
            time.sleep(2)
        else:
            raise RuntimeError(f"Workspace scan {scan_id} timed out; snapshot not published")
        result = _get(f"{PBI_ADMIN}/workspaces/scanResult/{scan_id}", token)
        returned = {w["id"] for w in result["workspaces"]}
        if returned != set(batch) or len(result["workspaces"]) != len(batch):
            raise RuntimeError(f"Workspace scan {scan_id} did not return the requested workspace set")
        results.append(result)
    return results


# -----------------------------------------------------------------------------
# Activity Events  (usage / adoption)
# -----------------------------------------------------------------------------
def _lookback_days(value) -> int:
    if isinstance(value, str) and value.strip().isdecimal():
        value = int(value)
    if type(value) is not int or value < 0:
        raise ValueError("activityLookbackDays must be a nonnegative integer")
    return value


def extract_activity_events(token: str, since_days: int = 7) -> list[dict]:
    """Iterate each UTC day in [now-since_days, now]; follow continuationToken.
    Constraint: startDateTime/endDateTime must be within the SAME UTC day."""
    since_days = _lookback_days(since_days)
    if MOCK:
        return _mock_activity_events()

    events = {}

    def add_page(response):
        for event in response["activityEventEntities"]:
            key = event.get("Id")
            if not isinstance(key, str) or not key.strip():
                raise RuntimeError("Missing activity ID, snapshot not published")
            if key in events and events[key] != event:
                raise RuntimeError("Conflicting activity ID, snapshot not published")
            events[key] = event

    today = dt.datetime.utcnow().date()
    for d in range(since_days, -1, -1):
        day = today - dt.timedelta(days=d)
        start = f"'{day}T00:00:00.000Z'"
        end = f"'{day}T23:59:59.999Z'"
        url = f"{PBI_ADMIN}/activityevents"
        resp = _get(url, token, params={"startDateTime": start, "endDateTime": end})
        add_page(resp)
        seen_tokens = set()
        while resp.get("continuationToken") and not resp.get("lastResultSet", False):
            # Power BI returns a URL-escaped token. Decode once before requests
            # encodes params. Literal '+' is token data, never a form space.
            continuation = unquote(resp["continuationToken"], errors="strict")
            if continuation in seen_tokens:
                raise RuntimeError("Activity Events repeated its continuation token")
            seen_tokens.add(continuation)
            resp = _get(url, token, params={"continuationToken": continuation})
            add_page(resp)
        if resp.get("lastResultSet") is False:
            raise RuntimeError("Activity Events ended before the last result set")
    return list(events.values())


# -----------------------------------------------------------------------------
# Refreshables (Premium) — refresh health across the tenant
# -----------------------------------------------------------------------------
def extract_refreshables(token: str, top: int = 1000) -> list[dict]:
    if MOCK:
        return _mock_refreshables()
    if not 1 <= top <= 1000:
        raise ValueError("refreshables page size must be between 1 and 1000")
    records = []
    seen = set()
    while True:
        resp = _get(f"{PBI_ADMIN}/capacities/refreshables", token,
                    params={"$top": top, "$skip": len(records), "$expand": "capacity,group"})
        page = resp["value"]
        for record in page:
            key = record["id"]
            if key in seen:
                raise RuntimeError("Refreshables returned a duplicate ID across pages; snapshot not published")
            seen.add(key)
        records.extend(page)
        if len(page) < top:
            return records


# -----------------------------------------------------------------------------
# Bronze landing
# -----------------------------------------------------------------------------
def minimize_activity(event):
    """Persist only fields consumed by the pipeline. Identity is suppressed without a key."""
    import hashlib
    import hmac
    allow = ("Id", "Operation", "WorkspaceId", "CapacityId", "CreationTime", "RequestId", "DatasetId")
    row = {name: event.get(name) for name in allow}
    user = (event.get("UserId") or "").strip().casefold()
    mode = os.environ.get("PSEUDONYMIZE_IDENTITY", "1")
    if mode not in ("0", "1"):
        raise ValueError("PSEUDONYMIZE_IDENTITY must be 0 or 1")
    key = os.environ.get("GATEWAYMON_IDENTITY_KEY", "")
    if mode == "0":
        if os.environ.get("GATEWAYMON_ALLOW_RAW_IDENTITY") != "1":
            raise ValueError("Raw identity requires an explicit second opt-in")
        row["UserId"] = user or None
    elif key and len(key.encode()) < 32:
        raise ValueError("Use at least 32 bytes for the tenant identity key")
    elif user and key:
        row["UserId"] = hmac.new(key.encode(), user.encode(), hashlib.sha256).hexdigest()
    else:
        row["UserId"] = None
    return row


def minimize_scan(batch):
    kinds = ("reports", "datasets", "dataflows", "dashboards", "notebooks",
             "pipelines", "lakehouses", "eventhouses", "warehouses")
    workspaces = []
    for ws in batch["workspaces"]:
        row = {k: ws.get(k) for k in ("id", "name", "capacityId")}
        for kind in kinds:
            if kind in ws:
                row[kind] = [{"id": v.get("id"), "name": v.get("name")}
                             for v in ws[kind] or []]
        workspaces.append(row)
    return {"workspaces": workspaces}


def _write_bronze_json(records: list[dict], table: str) -> int:
    """Write raw records to bronze. Spark Delta on cluster; JSON files off-cluster."""
    provenance = {
        "_ingested_at_utc": dt.datetime.utcnow().isoformat(),
        "_collector": "00_tenant_extract",
        "_collector_version": "1.0",
        "_mock": MOCK,
    }
    if table == "bronze_activity_events":
        records = [minimize_activity(event) for event in records]
    elif table == "bronze_scanner_result":
        records = [minimize_scan(batch) for batch in records]
    stamped = [{**r, **provenance} for r in records]
    if _SPARK and not os.getenv("FORCE_JSON_LANDING"):
        from gateway_bronze_lib import write_registered_delta_snapshot
        if stamped:
            # Infer nested JSON structs/arrays from JSON itself. createDataFrame
            # on mixed Python dictionaries can infer maps and lose nested shape.
            df = spark.read.json(spark.sparkContext.parallelize(
                [json.dumps(r, default=str) for r in stamped]))
        else:
            # A successful empty extraction is an authoritative empty snapshot,
            # not permission to expose yesterday's nonempty table.
            schema = (spark.table(table).schema if spark.catalog.tableExists(table)
                      else "_ingested_at_utc string, _collector string, _collector_version string, _mock boolean")
            df = spark.createDataFrame([], schema)
        write_registered_delta_snapshot(spark, df, table)
        print(f"[bronze] {table}: wrote {len(stamped)} rows (delta)")
        return len(stamped)
    # off-cluster JSON landing (MOCK/CI)
    os.makedirs(LANDING_PATH, exist_ok=True)
    path = os.path.join(LANDING_PATH, f"{table}.json")
    with open(path, "w") as fh:
        json.dump(stamped, fh, default=str, indent=2)
    print(f"[bronze] {table}: wrote {len(stamped)} rows -> {path}")
    return len(stamped)


# -----------------------------------------------------------------------------
# MOCK fixtures (deterministic — CI + local smoke, no network)
# -----------------------------------------------------------------------------
def _mock_scan_result() -> dict:
    return {
        "workspaces": [
            {
                "id": "ws-001", "name": "Finance", "capacityId": "cap-eastus",
                "reports": [{"id": "rp-1", "name": "Exec Dashboard"}],
                "datasets": [{"id": "ds-1", "name": "Sales Model"}],
                "dataflows": [], "dashboards": [],
            },
            {
                "id": "ws-002", "name": "Ops", "capacityId": "cap-westus",
                "reports": [{"id": "rp-2", "name": "Gateway Ops"}],
                "datasets": [{"id": "ds-2", "name": "Gateway Model"}],
            },
        ]
    }


def _mock_activity_events() -> list[dict]:
    base = dt.datetime.utcnow().replace(hour=9, minute=0, second=0, microsecond=0)
    out = []
    for i in range(24):
        out.append({
            "Id": f"act-{i}", "UserId": f"user{i % 4}@contoso.com",
            "Operation": ["ViewReport", "ViewDashboard", "AnalyzedByExternalApplication", "Refresh"][i % 4],
            "WorkspaceId": f"ws-00{(i % 2) + 1}", "CapacityId": ["cap-eastus", "cap-westus"][i % 2],
            "CreationTime": (base - dt.timedelta(hours=i)).isoformat() + "Z",
        })
    return out


def _mock_refreshables() -> list[dict]:
    out = []
    for i in range(6):
        out.append({
            "id": f"ds-{i}", "name": f"Model {i}", "group": {"id": f"ws-00{(i % 2) + 1}"},
            "capacity": {"id": ["cap-eastus", "cap-westus"][i % 2]},
            "refreshSchedule": {}, "lastRefresh": {
                "status": ["Completed", "Completed", "Failed"][i % 3],
                "startTime": (dt.datetime.utcnow() - dt.timedelta(hours=i)).isoformat() + "Z",
                "endTime": (dt.datetime.utcnow() - dt.timedelta(hours=i) + dt.timedelta(minutes=3 + i)).isoformat() + "Z",
            },
        })
    return out


# -----------------------------------------------------------------------------
# Entry point
# -----------------------------------------------------------------------------
def run(config: dict | None = None) -> dict:
    config = config or {}
    feats = config.get("features") or {}
    if feats.get("collectActivityEvents", True):
        tenant = config.get("tenantExtract") or {}
        lookback = _lookback_days(tenant.get("activityLookbackDays", config.get("activityLookbackDays", 7)))
    counts: dict[str, int] = {}
    if MOCK:
        token = "MOCK_TOKEN"
    else:
        if not _REQUESTS:
            raise RuntimeError("requests not available and not in MOCK mode")
        token = acquire_token(config["tenantId"], config["applicationId"], config["clientSecret"])

    # Inventory (Scanner) — default on unless explicitly disabled
    if feats.get("collectInventory", True):
        scan = extract_scanner(token)
        counts["bronze_scanner_result"] = _write_bronze_json(scan, "bronze_scanner_result")
    # Activity events
    if feats.get("collectActivityEvents", True):
        acts = extract_activity_events(token, since_days=lookback)
        counts["bronze_activity_events"] = _write_bronze_json(acts, "bronze_activity_events")
    # Refreshables
    if feats.get("collectRefreshables", True):
        refs = extract_refreshables(token)
        counts["bronze_refreshables"] = _write_bronze_json(refs, "bronze_refreshables")

    print(f"[00_tenant_extract] done (mock={MOCK}): {counts}")
    return counts


if __name__ == "__main__":
    # Local/CI: MOCK mode with no config; live: load config.json + Key Vault secret.
    cfg = {}
    cfg_path = os.getenv("CONFIG_PATH", "")
    if cfg_path and os.path.exists(cfg_path):
        cfg = json.load(open(cfg_path))
    run(cfg)
