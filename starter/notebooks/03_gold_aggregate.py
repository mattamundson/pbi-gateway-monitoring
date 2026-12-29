# =============================================================================
# 03_gold_aggregate.py
# Label: [NET-NEW]
#
# Pain points addressed:
#   #1 — No real-time alerting (heartbeat_age_minutes drives Activator)
#   #6 — Fleet / multi-gateway view (cluster rollup + skew score)
#   #9 — Disk spooler surprises (spool health in gold_gateway_health)
#   #10 — Credential drift (datasource status in gateway health)
#
# What this does:
#   Builds Gold Delta tables from Silver:
#     gold_gateway_health    — per-node 5-min health rollup; drives Activator alerting
#     gold_query_performance — per-datasource hourly aggregates
#     gold_cluster_load      — per-cluster load skew score (Coefficient of Variation)
#     gold_dim_gateway       — slowly-changing dimension for gateway nodes (SCD type 2)
#
# [Unverified] All PySpark aggregation logic requires Phase 5 validation.
#              Threshold values (e.g., load skew CV > 0.5) are
#              [Assumption]-based starting points — tune after live data collection.
# =============================================================================

import os
from pyspark.sql import SparkSession
from pyspark.sql import functions as F
from pyspark.sql.window import Window
from pyspark.sql.types import StringType, LongType, DoubleType, TimestampType, BooleanType
from delta.tables import DeltaTable
from datetime import datetime, timedelta, timezone

spark = SparkSession.builder.getOrCreate()

# LAKEHOUSE_PATH overridable via GATEWAYMON_LAKEHOUSE_ROOT so the REAL build_gold_*
# transforms run against a LOCAL temp dir under the pbi-spark harness with no Fabric
# tenant. Default unchanged -> Fabric behavior identical. _TABLE_FORMAT lets local
# tests use parquet (hermetic, no Delta JAR fetch); Fabric keeps delta.
LAKEHOUSE_PATH = os.environ.get(
    "GATEWAYMON_LAKEHOUSE_ROOT",
    "abfss://<workspace>@onelake.dfs.fabric.microsoft.com/<lakehouse>.Lakehouse",
)
_TABLE_FORMAT = os.environ.get("GATEWAYMON_TABLE_FORMAT", "delta")
SILVER_PATH    = f"{LAKEHOUSE_PATH}/Tables"
GOLD_PATH      = f"{LAKEHOUSE_PATH}/Tables"


# Roadmap T8. Hard import -- see the matching note in 02_silver_correlate.py.
from gateway_bronze_lib import gold_mashup_health, read_table_strict, TableReadError  # noqa: E402


def read_silver(table_name: str):
    """Read a silver (or bronze passthrough) table.

    Returns None ONLY if the table does not exist yet. Raises TableReadError on
    permissions / credential / corruption failures, which previously returned
    None and caused this data source to vanish from the gold layer with only a
    [WARN] on stdout.
    """
    return read_table_strict(
        spark, f"{SILVER_PATH}/{table_name}", table_name, _TABLE_FORMAT
    )


def write_gold(df, table_name: str, partition_cols=None, mode="overwrite"):
    path = f"{GOLD_PATH}/{table_name}"
    writer = (
        df.write
          .format(_TABLE_FORMAT)
          .mode(mode)
          .option("overwriteSchema", "true")
    )
    if partition_cols:
        writer = writer.partitionBy(*partition_cols)
    writer.save(path)
    print(f"[INFO] Wrote {table_name}")


# ─────────────────────────────────────────────────────────────────────────────
# GOLD 1: gold_gateway_health
#
# Per-node, per-5-minute health snapshot.
# PRIMARY DRIVER for Fabric Activator alerting (heartbeat_age_minutes).
#
# heartbeat_age_minutes: time since last successful gateway inventory check
# that confirmed the node is "Live". When this exceeds the Activator threshold,
# the gateway-offline alert fires.
#
# Includes: query counts, error rates, CPU/mem, spool health, NIC utilization
# ─────────────────────────────────────────────────────────────────────────────
def build_gold_gateway_health(as_of=None):
    print("[gold_gateway_health] Building...")

    silver_qe  = read_silver("silver_query_execution")
    sc_df      = read_silver("bronze_system_counter")   # Read bronze directly (no silver transform needed)
    inv_df     = read_silver("bronze_gateway_inventory")
    disk_df    = read_silver("bronze_disk_spool")
    net_df     = read_silver("silver_network_correlated")

    now_utc = as_of or datetime.now(timezone.utc)
    start = F.lit(now_utc - timedelta(minutes=5))
    end = F.lit(now_utc)
    query_time = F.col("QueryExecutionEndTimeUTC")

    # ── Heartbeat: last seen timestamp per node ─────────────────────────────
    heartbeat = None
    if inv_df is not None:
        eligible = inv_df.filter(
            F.col("GatewayObjectId").isNotNull() & (F.col("CollectedAtUTC") <= end)
        )
        # Latest inventory observation and last LIVE observation are separate
        # concepts. Keep offline/never-live nodes; future observations cannot
        # affect a historical as-of snapshot.
        order = Window.partitionBy("GatewayObjectId").orderBy(
            F.col("CollectedAtUTC").desc(), F.col("Status").asc_nulls_last(),
            F.col("GatewayClusterName").asc_nulls_last(), F.col("GatewayNodeName").asc_nulls_last(),
            F.col("Version").asc_nulls_last())
        latest = (eligible.withColumn("_rank", F.row_number().over(order))
                  .filter(F.col("_rank") == 1)
                  .select("GatewayObjectId", "GatewayClusterName", "GatewayNodeName",
                          F.col("Status").alias("status_current"), "Version", "CollectedAtUTC"))
        live = eligible.groupBy("GatewayObjectId").agg(
            F.max(F.when(F.col("Status") == "Live", F.col("CollectedAtUTC"))).alias("last_heartbeat_utc"))
        heartbeat = latest.join(live, "GatewayObjectId").withColumn(
            "heartbeat_age_minutes",
            (F.lit(now_utc).cast("double") - F.col("last_heartbeat_utc").cast("double")) / 60.0
        ).drop("CollectedAtUTC")

    # ── Query counts per node (last 5 min window) ─────────────────────────
    query_stats = None
    if silver_qe is not None:
        query_stats = silver_qe.filter((query_time > start) & (query_time <= end)).groupBy("GatewayObjectId").agg(
            F.count("*").alias("query_count_5min"),
            F.sum(F.when(F.col("Success") == False, 1).otherwise(0)).alias("error_count_5min"),
            F.avg("QueryExecutionDuration").alias("duration_avg_ms"),
            F.expr("percentile_approx(QueryExecutionDuration, 0.95)").alias("duration_p95_ms"),
        ).withColumn(
            "error_rate_pct",
            F.round(F.col("error_count_5min") / F.greatest(F.col("query_count_5min"), F.lit(1)) * 100, 2)
        )

    # ── System counter stats (CPU/mem) ─────────────────────────────────────
    cpu_mem = None
    if sc_df is not None:
        cpu_mem = sc_df.filter((F.col("CounterTimeUTC") > start) & (F.col("CounterTimeUTC") <= end)).groupBy("GatewayObjectId").agg(
            F.avg("GatewayCPUPercent").alias("cpu_pct_avg"),
            F.avg("GatewayMEMKb").alias("mem_kb_avg"),
            F.avg("SystemCPUPercent").alias("system_cpu_avg"),
            F.max("CounterTimeUTC").alias("last_counter_utc"),
        )

    # ── Disk/spool health ─────────────────────────────────────────────────
    spool_health = None
    if disk_df is not None:
        spool_rank = Window.partitionBy("_spool_host").orderBy(
            F.col("CollectedAtUTC").desc(), F.col("FreeSpacePct").asc_nulls_last(),
            F.col("SpoolDirSizeBytes").desc_nulls_last(), F.col("AlertLevel").asc_nulls_last(),
            F.col("StreamBeforeRequestCompletes_Warning").desc_nulls_last())
        spool_health = (disk_df.filter(F.col("CollectedAtUTC") <= end)
            .withColumn("_spool_host", F.lower(F.trim("GatewayHostName")))
            .filter(F.col("_spool_host").isNotNull() & (F.col("_spool_host") != ""))
            .withColumn("_rank", F.row_number().over(spool_rank)).filter(F.col("_rank") == 1)
            .select("_spool_host", F.col("FreeSpacePct").alias("spool_free_pct"),
                    F.col("SpoolDirSizeBytes").alias("spool_dir_size_bytes"),
                    F.col("AlertLevel").alias("spool_alert_level"),
                    F.col("StreamBeforeRequestCompletes_Warning").alias("spool_stream_mode_warn"),
                    F.col("CollectedAtUTC").alias("spool_observed_utc")))


    # ── Network stats ─────────────────────────────────────────────────────
    net_stats = None
    if net_df is not None:
        # Silver already selected the nearest NIC sample for each query.
        event_time = F.col("QueryExecutionEndTimeUTC")
        net_df = net_df.filter((event_time > start) & (event_time <= end)
                               & (F.col("NetworkSampleUTC") <= end))
        net_stats = net_df.groupBy("GatewayObjectId").agg(
            F.avg("BytesTotalPerSec_max").alias("nic_bytes_per_sec_avg"),
            F.avg("LatencyMs_PBIRelay").alias("latency_ms_avg"),
            F.expr("percentile_approx(LatencyMs_PBIRelay, 0.95)").alias("latency_ms_p95"),
            F.avg("UtilizationPct_max").alias("network_utilization_pct_avg"),
        )

    # ── Assemble gold_gateway_health ────────────────────────────────────────
    if heartbeat is None:
        print("[WARN] No inventory/heartbeat data; gold_gateway_health will be empty or partial")
        return

    health = heartbeat

    if query_stats is not None:
        health = health.join(query_stats, on="GatewayObjectId", how="left")

    if cpu_mem is not None:
        health = health.join(cpu_mem, on="GatewayObjectId", how="left")

    # Note: spool and network join on hostname (not GatewayObjectId)
    # [Assumption] GatewayNodeName matches hostname from spool/network collectors
    if spool_health is not None:
        health = health.join(
            spool_health,
            F.lower(F.trim(health["GatewayNodeName"])) == spool_health["_spool_host"],
            how="left"
        ).drop("_spool_host")

    if net_stats is not None:
        health = health.join(net_stats, on="GatewayObjectId", how="left")

    optional = {
        "query_count_5min": "long", "error_count_5min": "long", "duration_avg_ms": "double",
        "duration_p95_ms": "double", "error_rate_pct": "double", "cpu_pct_avg": "double",
        "mem_kb_avg": "double", "system_cpu_avg": "double", "last_counter_utc": "timestamp",
        "spool_free_pct": "double", "spool_dir_size_bytes": "long", "spool_alert_level": "string",
        "spool_stream_mode_warn": "boolean", "spool_observed_utc": "timestamp", "nic_bytes_per_sec_avg": "double",
        "latency_ms_avg": "double", "latency_ms_p95": "double", "network_utilization_pct_avg": "double",
    }
    for name, dtype in optional.items():
        if name not in health.columns:
            health = health.withColumn(name, F.lit(None).cast(dtype))
    health = health.withColumn("_computed_at_utc", F.current_timestamp()) \
                   .withColumn("_partition_date", F.to_date(end))

    write_gold(health, "gold_gateway_health", partition_cols=["_partition_date"])


# ─────────────────────────────────────────────────────────────────────────────
# GOLD 2: gold_query_performance
# Per-datasource hourly aggregates for the Query Saturation report page
# ─────────────────────────────────────────────────────────────────────────────
def build_gold_query_windows(as_of=None):
    """Reconcile completed windows through the cutoff; preserve newer windows on replay."""
    queries = read_silver("silver_query_execution")
    if queries is None:
        return
    cutoff = F.lit(as_of or datetime.now(timezone.utc))
    windows = (
        queries.filter(F.col("GatewayObjectId").isNotNull() & F.col("QueryExecutionEndTimeUTC").isNotNull())
        .groupBy("GatewayObjectId", F.window("QueryExecutionEndTimeUTC", "5 minutes"))
        .agg(F.count("*").alias("query_count_5min"),
             F.sum(F.when(F.col("Success") == False, 1).otherwise(0)).alias("error_count_5min"),
             F.avg("QueryExecutionDuration").alias("duration_avg_ms"),
             F.expr("percentile_approx(QueryExecutionDuration, 0.95)").alias("duration_p95_ms"))
        .select("*", F.col("window.start").alias("window_start_utc"), F.col("window.end").alias("window_end_utc"))
        .drop("window").filter(F.col("window_end_utc") <= cutoff)
        .withColumn("error_rate_pct", F.round(100 * F.col("error_count_5min") / F.col("query_count_5min"), 2))
    )
    name = "gold_gateway_query_windows"
    if _TABLE_FORMAT != "delta":
        existing = read_silver(name)
        if existing is None:
            write_gold(windows, name)
        else:
            # Keep the same reconciliation boundary as Delta. Materialize the
            # combined rows before replacing their Parquet source path.
            snapshot = windows.unionByName(
                existing.filter(F.col("window_end_utc") > cutoff)
            ).localCheckpoint(eager=True)
            try:
                write_gold(snapshot, name)
            finally:
                snapshot.unpersist()
        return
    path = f"{GOLD_PATH}/{name}"
    windows.limit(0).write.format("delta").mode("ignore").save(path)
    keys = ["GatewayObjectId", "window_start_utc"]
    match = " AND ".join(f"t.{key} = s.{key}" for key in keys)
    unchanged = " AND ".join(f"(t.{c} <=> s.{c})" for c in windows.columns if c not in keys)
    (DeltaTable.forPath(spark, path).alias("t").merge(windows.alias("s"), match)
     .whenMatchedUpdateAll(condition=f"NOT ({unchanged})")
     .whenNotMatchedInsertAll()
     .whenNotMatchedBySourceDelete(condition=F.col("t.window_end_utc") <= cutoff)
     .execute())


def build_gold_query_performance():
    print("[gold_query_performance] Building...")

    silver_qe = read_silver("silver_query_execution")
    if silver_qe is None:
        return

    perf = silver_qe.withColumn(
        "hour_utc", F.date_trunc("hour", F.col("QueryExecutionEndTimeUTC"))
    ).groupBy(
        "GatewayObjectId", "DataSource", "QueryType", "hour_utc"
    ).agg(
        F.count("*").alias("query_count"),
        F.sum(F.when(F.col("Success") == False, 1).otherwise(0)).alias("error_count"),
        F.round(
            F.sum(F.when(F.col("Success") == False, 1).otherwise(0)) /
            F.greatest(F.count("*"), F.lit(1)) * 100, 2
        ).alias("error_rate_pct"),
        F.round(F.avg("QueryExecutionDuration"), 0).alias("duration_avg_ms"),
        F.round(F.expr("percentile_approx(QueryExecutionDuration, 0.95)"), 0).alias("duration_p95_ms"),
        F.max("QueryExecutionDuration").alias("duration_max_ms"),
        F.sum("SpoolingTotalDataSize").alias("spool_total_bytes_sum"),
        F.sum("SpoolingDiskWritingDuration").alias("spool_write_ms_sum"),
        F.sum(F.when(F.col("is_spooled"), 1).otherwise(0)).alias("spooled_count"),
        F.round(F.avg("SpoolingDiskWritingDuration"), 0).alias("spool_writing_ms_avg"),
        F.round(F.avg("DataReadingAndSerializationDuration"), 0).alias("data_reading_ms_avg"),
        F.round(F.avg("DiskRead"), 2).alias("disk_read_bps_avg"),
        F.round(F.avg("DiskWrite"), 2).alias("disk_write_bps_avg"),
        # is_spooled percentage
        F.round(
            F.sum(F.when(F.col("is_spooled") == True, 1).otherwise(0)) /
            F.greatest(F.count("*"), F.lit(1)) * 100, 2
        ).alias("spooled_pct"),
    ).withColumn(
        "_partition_date", F.to_date(F.col("hour_utc"))
    )

    write_gold(perf, "gold_query_performance", partition_cols=["_partition_date"])


# ─────────────────────────────────────────────────────────────────────────────
# GOLD 3: gold_cluster_load — Cluster Load Skew Score
#
# Computes per-cluster load balance metric using Coefficient of Variation (CV)
# of per-node query counts. A high CV means one node is handling most queries
# (load skew) — a problem for reliability and performance.
#
# CV = std_dev(per_node_query_count) / mean(per_node_query_count)
# CV > 0.5 = imbalanced [Assumption: threshold is a starting point]
# CV = 0   = perfectly balanced
#
# This implements the load skew detection gap identified in pipeline_critique.md
# and phase0_scope.md JtBD #7.
# ─────────────────────────────────────────────────────────────────────────────
def _latest_inventory(inventory, attributes):
    """Require one unambiguous most recent state per gateway."""
    window = Window.partitionBy("GatewayObjectId").orderBy(F.col("CollectedAtUTC").desc())
    latest = (inventory.select("GatewayObjectId", "CollectedAtUTC", *attributes)
              .withColumn("_rank", F.dense_rank().over(window))
              .where("_rank = 1").drop("_rank").distinct())
    invalid = (latest.groupBy("GatewayObjectId", "CollectedAtUTC").count()
               .filter("GatewayObjectId IS NULL OR trim(GatewayObjectId) = '' "
                       "OR CollectedAtUTC IS NULL OR count > 1"))
    if invalid.take(1):
        raise ValueError("Invalid or conflicting latest inventory observation")
    return latest


def build_gold_cluster_load():
    print("[gold_cluster_load] Building...")

    silver_qe = read_silver("silver_query_execution")
    inv_df    = read_silver("bronze_gateway_inventory")

    if silver_qe is None or inv_df is None:
        print("[WARN] Missing data for cluster load skew; skipping")
        return

    # Attribute history to the latest observed fleet. Cluster names are
    # labels, not keys. An inventory rename must not split one cluster-hour.
    cluster_map = _latest_inventory(inv_df, ["GatewayClusterId", "GatewayClusterName"])
    cluster_map = cluster_map.filter(F.trim("GatewayClusterId") != "")

    # Query counts per node per hour
    node_hourly = silver_qe.withColumn(
        "hour_utc", F.date_trunc("hour", F.col("QueryExecutionEndTimeUTC"))
    ).join(cluster_map, on="GatewayObjectId", how="inner") \
     .groupBy("GatewayClusterId", "GatewayClusterName", "GatewayObjectId", "hour_utc") \
     .agg(F.count("*").alias("node_query_count"))

    # Compute cluster-level stats for CV
    cluster_stats = node_hourly.groupBy("GatewayClusterId", "hour_utc").agg(
        F.max("GatewayClusterName").alias("GatewayClusterName"),
        # Resolve ties by greatest node ID, without joining all winners back.
        F.max(F.struct("node_query_count", "GatewayObjectId")).alias("_hottest"),
        F.count("GatewayObjectId").alias("node_count"),
        F.avg("node_query_count").alias("node_query_mean"),
        F.stddev("node_query_count").alias("node_query_stddev"),
        F.max("node_query_count").alias("max_node_queries"),
        F.sum("node_query_count").alias("total_cluster_queries"),
    ).withColumn(
        # Coefficient of Variation (CV) = stddev / mean
        # Returns null if mean = 0 (no queries) or single node
        "queries_per_node_cv",
        F.when(
            (F.col("node_query_mean") > 0) & (F.col("node_count") > 1),
            F.round(F.col("node_query_stddev") / F.col("node_query_mean"), 3)
        ).otherwise(F.lit(None).cast(DoubleType()))
    ).withColumn(
        # Load skew classification [Assumption: thresholds]
        "load_skew_classification",
        F.when(F.col("queries_per_node_cv").isNull(), F.lit("SINGLE_NODE_OR_NO_DATA"))
         .when(F.col("queries_per_node_cv") > 0.8, F.lit("SEVERELY_SKEWED"))
         .when(F.col("queries_per_node_cv") > 0.5, F.lit("MODERATELY_SKEWED"))
         .when(F.col("queries_per_node_cv") > 0.2, F.lit("SLIGHTLY_SKEWED"))
         .otherwise(F.lit("BALANCED"))
    )

    cluster_load = (cluster_stats
        .withColumn("hottest_node_id", F.col("_hottest.GatewayObjectId"))
        .withColumn("hottest_node_queries", F.col("_hottest.node_query_count"))
        .drop("_hottest")
    ).withColumn(
        "hottest_node_query_pct",
        F.when(
            F.col("total_cluster_queries") > 0,
            F.round(F.col("hottest_node_queries") / F.col("total_cluster_queries") * 100, 1)
        ).otherwise(F.lit(None).cast(DoubleType()))
    ).withColumn(
        "_partition_date", F.to_date(F.col("hour_utc"))
    )

    write_gold(cluster_load, "gold_cluster_load", partition_cols=["_partition_date"])


# ─────────────────────────────────────────────────────────────────────────────
# SCD Type 2 engine — roadmap T5
#
# The previous implementation was labelled SCD2 and behaved as SCD1: it
# overwrote the table with the latest snapshot on every run, so every gateway
# version change, status change, and cluster re-membership in the fleet's
# history was silently destroyed. The "fleet history" the report claims to show
# never existed beyond the most recent run.
#
# WHY A FULL RECOMPUTE, NOT DeltaTable.merge()
# --------------------------------------------
# The canonical Delta SCD2 pattern uses a two-branch MERGE with a null-mergeKey
# union to close-and-insert in one pass. It is the right call for a large
# dimension. This one is tens-to-hundreds of gateway nodes -- the entire table
# fits comfortably in memory -- so a full recompute is semantically identical,
# far easier to reason about, and (critically) exercises the SAME code path
# under the parquet-backed local test harness as under Delta in Fabric. A MERGE
# implementation would be untestable without a Delta JAR, which is exactly how
# the original STUB survived unnoticed.
#
# Revisit if the dimension ever exceeds ~1e6 rows.
# ─────────────────────────────────────────────────────────────────────────────

# Attributes whose change opens a new version. Deliberately excludes
# valid_from/valid_to/is_current (SCD bookkeeping) and _partition_date.
SCD2_TRACKED_COLS = [
    "GatewayClusterId",
    "GatewayClusterName",
    "GatewayNodeName",
    "Version",
    "Status",
    "DatasourceCount",
]
SCD2_KEY = "GatewayObjectId"


def scd2_apply(existing, incoming):
    """Apply SCD Type 2 semantics and return the FULL new dimension content.

    ``existing`` may be None (first run). ``incoming`` is the latest snapshot,
    one row per key, already shaped with valid_from / valid_to / is_current.

    Guarantees, each asserted by test_medallion_spark.py:
      * exactly one is_current=True row per key
      * a tracked-attribute change closes the prior row (valid_to set to the new
        row's valid_from) and opens a new one -- history is never destroyed
      * an unchanged key keeps its ORIGINAL valid_from (the version did not
        restart just because we looked again)
      * a key that stops reporting keeps its current row open; disappearing from
        an inventory snapshot is not evidence the node was decommissioned, and
        gateway-offline alerting already covers the liveness case
    """
    if existing is None:
        return incoming

    # Rows already closed are immutable history -- never touched again.
    historical = existing.filter(F.col("is_current") == False)  # noqa: E712
    open_rows = existing.filter(F.col("is_current") == True)  # noqa: E712

    changed_expr = None
    for c in SCD2_TRACKED_COLS:
        # Null-safe inequality: <=> is null-safe equality, so NOT(a <=> b) is a
        # correct "differs, treating null as a value" test. A plain != returns
        # null when either side is null and the row would be silently skipped.
        cmp = ~F.col(f"cur.{c}").eqNullSafe(F.col(f"new.{c}"))
        changed_expr = cmp if changed_expr is None else (changed_expr | cmp)

    joined = open_rows.alias("cur").join(
        incoming.alias("new"), on=SCD2_KEY, how="full_outer"
    )

    # After a full_outer join on a shared key column the key is coalesced, so
    # side presence must be detected via a non-key column that is guaranteed
    # non-null on each side. valid_from is never null in either frame.
    present_cur = F.col("cur.valid_from").isNotNull()
    present_new = F.col("new.valid_from").isNotNull()

    _cols = [SCD2_KEY] + SCD2_TRACKED_COLS + ["valid_from", "valid_to", "is_current"]

    def _pick(side, **overrides):
        out = []
        for c in _cols:
            if c in overrides:
                out.append(overrides[c].alias(c))
            elif c == SCD2_KEY:
                out.append(F.col(SCD2_KEY))
            else:
                out.append(F.col(f"{side}.{c}").alias(c))
        return out

    # Closing a version at or before its start creates a zero/negative interval.
    if joined.filter(present_cur & present_new & changed_expr &
                     (F.col("new.valid_from") <= F.col("cur.valid_from"))).take(1):
        raise ValueError("Changed inventory must be newer than the open version")

    # 1. Unchanged, still reporting -> keep the existing open row untouched.
    unchanged = joined.filter(
        present_cur & present_new & ~changed_expr
    ).select(*_pick("cur"))

    # 2. Changed -> close the old row, open a new one.
    closed = joined.filter(present_cur & present_new & changed_expr).select(
        *_pick(
            "cur",
            valid_to=F.col("new.valid_from"),
            is_current=F.lit(False).cast(BooleanType()),
        )
    )
    reopened = joined.filter(present_cur & present_new & changed_expr).select(
        *_pick("new")
    )

    # 3. Brand-new key -> open its first version.
    brand_new = joined.filter(~present_cur & present_new).select(*_pick("new"))

    # 4. Stopped reporting -> leave the open row open (see docstring).
    dormant = joined.filter(present_cur & ~present_new).select(*_pick("cur"))

    return historical.select(*_cols).unionByName(
        unchanged
    ).unionByName(closed).unionByName(reopened).unionByName(
        brand_new
    ).unionByName(dormant)


# ─────────────────────────────────────────────────────────────────────────────
# GOLD 4: gold_dim_gateway — Slowly Changing Dimension (SCD Type 2)
#
# Tracks gateway node properties over time to detect version changes,
# status changes, and datasource count changes.
# This is the source for the "fleet" view in reports.
# ─────────────────────────────────────────────────────────────────────────────
def build_gold_dim_gateway():
    print("[gold_dim_gateway] Building...")

    inv_df = read_silver("bronze_gateway_inventory")
    if inv_df is None:
        return

    current_state = _latest_inventory(inv_df, SCD2_TRACKED_COLS)

    incoming = current_state.select(
        "GatewayObjectId", "GatewayClusterId", "GatewayClusterName",
        "GatewayNodeName", "Version", "Status", "DatasourceCount",
        F.col("CollectedAtUTC").alias("valid_from"),
        F.lit(None).cast(TimestampType()).alias("valid_to"),
        F.lit(True).cast(BooleanType()).alias("is_current"),
    )

    existing = read_silver("gold_dim_gateway")
    dim = scd2_apply(existing, incoming).withColumn(
        "_partition_date", F.to_date(F.col("valid_from"))
    )

    # Parquet cannot overwrite a path still present in its input lineage.
    # The dimension is bounded by fleet size. Materialize it before replacing it.
    if existing is None or _TABLE_FORMAT == "delta":
        write_gold(dim, "gold_dim_gateway", partition_cols=["_partition_date"])
    else:
        snapshot = dim.localCheckpoint(eager=True)
        try:
            write_gold(snapshot, "gold_dim_gateway", partition_cols=["_partition_date"])
        finally:
            snapshot.unpersist()



    # Direct Lake needs a physical entity with one key on the one-side of both relationships.
    history = read_silver("gold_dim_gateway")
    current = history.filter("is_current").select(
        "GatewayObjectId", "GatewayClusterId", "GatewayClusterName", "GatewayNodeName",
        F.col("Status").alias("status_current"), "Version")
    invalid = current.groupBy("GatewayObjectId").count().filter("GatewayObjectId IS NULL OR count > 1")
    if not invalid.isEmpty():
        raise ValueError("Current gateway dimension requires one non-null row per gateway")
    write_gold(current, "gold_dim_gateway_current")


def build_gold_gateway_datasources():
    """[NET-NEW] One cluster/datasource per complete tenant enumeration.

    Use the envelope ledger so an empty list can clear the snapshot. Never
    infer a deletion from partial detail or from a disabled collector.
    """
    observations = read_silver("bronze_inventory_observations")
    if observations is None:
        return
    latest = (observations.select("_landing_file_id", "CollectedAtUTC",
                                  "datasource_enumeration_complete", "datasource_count")
              .orderBy(F.desc("CollectedAtUTC")).limit(2).collect())
    if not latest:
        return
    batch = latest[0]
    if len(latest) > 1 and latest[1].CollectedAtUTC == batch.CollectedAtUTC:
        raise ValueError("Ambiguous latest datasource enumeration")
    if batch.datasource_enumeration_complete is None and batch.datasource_count is None:
        return  # Datasource collection disabled. Preserve the prior observation time.
    if (batch.datasource_enumeration_complete is not True or batch.datasource_count is None
            or batch.CollectedAtUTC is None or not batch._landing_file_id):
        raise ValueError("Incomplete datasource enumeration")

    schema = ("GatewayClusterId string, GatewayClusterName string, DatasourceId string, "
              "DatasourceName string, DatasourceType string, Status string, StatusSource string, "
              "CollectedAtUTC timestamp")
    empty = spark.createDataFrame([], schema)
    detail = read_silver("bronze_gateway_datasources")
    rows = empty if detail is None else (
        detail.where(F.col("_landing_file_id") == batch._landing_file_id).select(*empty.columns))
    keys = ["GatewayClusterId", "DatasourceId"]
    if rows.count() != batch.datasource_count:
        raise ValueError("Datasource detail count disagrees with inventory")
    if not rows.where("GatewayClusterId IS NULL OR trim(GatewayClusterId) = '' OR "
                      "DatasourceId IS NULL OR trim(DatasourceId) = '' OR CollectedAtUTC IS NULL").isEmpty():
        raise ValueError("Missing datasource key or observation time")
    if not rows.groupBy(*keys).count().where("count > 1").isEmpty():
        raise ValueError("Duplicate datasource key within inventory")
    write_gold(rows, "gold_gateway_datasources")


def build_gold_mashup_health(as_of=None):
    samples = read_silver("bronze_mashup_processes")
    if samples is not None:
        end = as_of or datetime.now(timezone.utc)
        minutes = int(os.environ.get("GATEWAYMON_MASHUP_MAX_AGE_MINUTES", "15"))
        if minutes < 1:
            raise ValueError("Mashup freshness must be at least one minute")
        stamp = F.col("CollectedAtUTC")
        recent = samples.filter((stamp > F.lit(end - timedelta(minutes=minutes))) & (stamp <= F.lit(end)))
        latest = recent.withColumn("_latest", F.max(stamp).over(Window.partitionBy("HostName")))
        write_gold(gold_mashup_health(latest.filter(stamp == F.col("_latest"))), "gold_mashup_health")


# ── ENTRY POINT ──────────────────────────────────────────────────────────────
# Auto-runs in a Fabric notebook (__name__ != "__main__"). Tests import this module
# to call build_gold_* directly and set GATEWAYMON_AUTORUN=0 to suppress auto-run.
if __name__ == "__main__" or os.environ.get("GATEWAYMON_AUTORUN", "1") != "0":
    from gateway_bronze_lib import pipeline_run
    with pipeline_run(spark, "gold", _TABLE_FORMAT):
        print(f"=== 03_gold_aggregate.py starting at {datetime.now(timezone.utc).isoformat()} ===")
        build_gold_gateway_health()
        build_gold_query_windows()
        build_gold_query_performance()
        build_gold_cluster_load()
        build_gold_dim_gateway()
        build_gold_gateway_datasources()
        build_gold_mashup_health()
        print("=== 03_gold_aggregate.py complete ===")
