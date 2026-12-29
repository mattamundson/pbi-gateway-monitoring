# =============================================================================
# 01a_tenant_silver_gold.py  |  Label: [NET-NEW]
#
# Conforms the tenant-breadth bronze (from 00_tenant_extract.py) into the GOLD
# tables the enhanced "Nexus" report + measures.dax bind to:
#   gold_inventory     <- bronze_scanner_result   (flatten workspaces -> items)
#   gold_activities    <- bronze_activity_events
#   gold_refreshables  <- bronze_refreshables
#   gold_capacities    <- Capacity Metrics BRIDGE (see 04_capacity_bridge below)
#
# Pure-Python core (transform_* fns) so it is unit-testable off-cluster; a thin
# Spark wrapper writes Delta on a Fabric cluster. Reads the JSON landing written
# by 00_tenant_extract in MOCK/CI, or Delta bronze tables on cluster.
#
# [Unverified] Delta write path + DirectLake exposure need a live Lakehouse.
# =============================================================================
from __future__ import annotations

import json
import os
import datetime as dt

try:
    from pyspark.sql import SparkSession
    spark = SparkSession.builder.getOrCreate()
    _SPARK = True
except Exception:  # noqa: BLE001
    spark = None
    _SPARK = False

LANDING_PATH = os.getenv("BRONZE_LANDING_PATH", "/tmp/nexus_lake/bronze")
GOLD_PATH = os.getenv("GOLD_LANDING_PATH", "/tmp/nexus_lake/gold")

# Item kinds we surface as KPI cards on Tenant Overview (align with measures.dax)
ITEM_KEYS = [
    ("reports", "Report"), ("datasets", "SemanticModel"), ("dataflows", "Dataflow"),
    ("dashboards", "Dashboard"), ("notebooks", "Notebook"), ("pipelines", "DataPipeline"),
    ("lakehouses", "Lakehouse"), ("eventhouses", "Eventhouse"), ("warehouses", "Warehouse"),
]


# ---------------------------------------------------------------------------
# Pure-Python transforms (testable; no Spark required)
# ---------------------------------------------------------------------------
def transform_inventory(scan_results: list[dict]) -> list[dict]:
    """Flatten Scanner workspaces -> one row per item (gold_inventory)."""
    rows: list[dict] = []
    for blob in scan_results:
        for ws in blob.get("workspaces", []):
            wsid, wsname = ws.get("id"), ws.get("name")
            capid = ws.get("capacityId")
            for key, kind in ITEM_KEYS:
                for item in ws.get(key, []) or []:
                    rows.append({
                        "ItemId": item.get("id"),
                        "ItemName": item.get("name"),
                        "ItemKind": kind,
                        "WorkspaceId": wsid,
                        "WorkspaceName": wsname,
                        "CapacityId": capid,
                    })
    return rows


def _utc_seconds(value: str | None) -> str | None:
    """Keep the existing UTC second-precision contract. Missing times stay null."""
    if not value or not value.strip():
        return None
    parsed = dt.datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


def transform_activities(events: list[dict]) -> list[dict]:
    rows: list[dict] = []
    for e in events:
        rows.append({
            "ActivityId": e.get("Id"),
            "UserId": e.get("UserId"),
            "Operation": e.get("Operation"),
            "WorkspaceId": e.get("WorkspaceId"),
            "CapacityId": e.get("CapacityId"),
            "ActivityDate": _utc_seconds(e.get("CreationTime")),
        })
    return rows


def transform_refreshables(refs: list[dict]) -> list[dict]:
    rows: list[dict] = []
    for r in refs:
        last = r.get("lastRefresh") or {}
        dur = _duration_seconds(last.get("startTime"), last.get("endTime"))
        rows.append({
            "DatasetId": r.get("id"),
            "DatasetName": r.get("name"),
            "WorkspaceId": (r.get("group") or {}).get("id"),
            "CapacityId": (r.get("capacity") or {}).get("id"),
            "Status": last.get("status", "Unknown"),
            "duration_seconds": dur,
            "RefreshDate": _utc_seconds(last.get("startTime")),
        })
    return rows


def _duration_seconds(start: str | None, end: str | None) -> float | None:
    """Unknown and inverted intervals must not depress average refresh times."""
    if not start or not end:
        return None
    try:
        s = dt.datetime.fromisoformat(start.replace("Z", "+00:00"))
        e = dt.datetime.fromisoformat(end.replace("Z", "+00:00"))
        duration = (e - s).total_seconds()
    except (ValueError, TypeError):
        return None
    return duration if duration >= 0 else None


# ---------------------------------------------------------------------------
# I/O — JSON landing (mock/CI) or Delta (cluster)
# ---------------------------------------------------------------------------
def _read_bronze_json(table: str) -> list:
    if _SPARK and not os.getenv("FORCE_JSON_LANDING"):
        if not spark.catalog.tableExists(table):
            raise RuntimeError(f"Enabled Bronze input missing: {table}; Gold snapshot not published")
        # The production extractor writes registered Delta tables, not local
        # JSON files. Decode each nested record for the existing pure transforms.
        return [json.loads(record) for record in spark.table(table).toJSON().toLocalIterator()]
    path = os.path.join(LANDING_PATH, f"{table}.json")
    if not os.path.exists(path):
        raise RuntimeError(f"Enabled Bronze input missing: {table}; Gold snapshot not published")
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


_GOLD_SCHEMAS = {
    "gold_inventory": "ItemId string, ItemName string, ItemKind string, WorkspaceId string, WorkspaceName string, CapacityId string",
    "gold_activities": "ActivityId string, UserId string, Operation string, WorkspaceId string, CapacityId string, ActivityDate string",
    "gold_refreshables": "DatasetId string, DatasetName string, WorkspaceId string, CapacityId string, Status string, duration_seconds double, RefreshDate string",
}


def _write_gold(rows: list[dict], table: str) -> int:
    if _SPARK and not os.getenv("FORCE_JSON_LANDING"):
        from pyspark.sql import functions as F
        from gateway_bronze_lib import write_registered_delta_snapshot
        # Keep the report contract stable even when a snapshot is empty or a
        # column contains only nulls. The TMDL dateTime fields require timestamps.
        df = spark.createDataFrame(rows, _GOLD_SCHEMAS[table])
        for column in ("ActivityDate", "RefreshDate"):
            if column in df.columns:
                # UTC ISO strings are already normalized. Derive the day before
                # casting so the session time zone cannot shift the date key.
                df = df.withColumn("_partition_date", F.to_date(F.substring(column, 1, 10)))
                df = df.withColumn(column, F.to_timestamp(F.concat(F.col(column), F.lit("Z"))))
        write_registered_delta_snapshot(spark, df, table)
        print(f"[gold] {table}: wrote {len(rows)} rows (delta)")
        return len(rows)
    os.makedirs(GOLD_PATH, exist_ok=True)
    with open(os.path.join(GOLD_PATH, f"{table}.json"), "w") as fh:
        json.dump(rows, fh, indent=2)
    print(f"[gold] {table}: wrote {len(rows)} rows -> {GOLD_PATH}/{table}.json")
    return len(rows)


def run(config: dict | None = None) -> dict:
    features = (config or {}).get("features") or {}
    feeds = (
        ("collectInventory", "bronze_scanner_result", "gold_inventory", transform_inventory),
        ("collectActivityEvents", "bronze_activity_events", "gold_activities", transform_activities),
        ("collectRefreshables", "bronze_refreshables", "gold_refreshables", transform_refreshables),
    )
    # Validate/read all enabled inputs before publishing any new Gold snapshot.
    # A missing input is a failure; a present empty input is authoritative.
    snapshots = {gold: transform(_read_bronze_json(bronze))
                 for flag, bronze, gold, transform in feeds if features.get(flag, True)}
    counts = {gold: _write_gold(rows, gold) for gold, rows in snapshots.items()}
    print(f"[01a_tenant_silver_gold] done: {counts}")
    return counts


if __name__ == "__main__":
    cfg = {}
    config_path = os.getenv("CONFIG_PATH")
    if config_path:
        with open(config_path, encoding="utf-8") as fh:
            cfg = json.load(fh)
    run(cfg)
