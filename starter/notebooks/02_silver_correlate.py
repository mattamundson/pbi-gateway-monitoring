# =============================================================================
# 02_silver_correlate.py
# Label: [NET-NEW]
#
# Pain points addressed:
#   #2 — Opaque refresh failures (DIFFERENTIATOR #2: unified triage join)
#   #3 — Zero query attribution (DIFFERENTIATOR #3: best-effort identity)
#   #7 — Network blind spot (DIFFERENTIATOR #4: network correlation)
#
# What this does:
#   Reads from Bronze Delta tables and produces Silver tables:
#     1. silver_query_execution  — cleaned + typed, QE + QS joined on RequestId
#     2. silver_triage           — 3-way failure correlation (QE + RefreshHistory + EventLog)
#     3. silver_identity_attribution — best-effort query → dataset/user (FUZZY, labeled)
#     4. silver_network_correlated   — NIC metrics joined to query execution context
#
# IMPORTANT LABEL — READ BEFORE USE:
#   silver_triage: triage_confidence column values mean:
#     EXACT_REQUESTID   = RequestId matched exactly (reliable)
#     TIME_WINDOW       = Matched by ±30s time window + GatewayObjectId (best-effort)
#     HOST_ONLY         = Matched by hostname + ±120s (weakest — may be false positive)
#
#   silver_identity_attribution: attribution_confidence values mean:
#     EVALUATION_CONTEXT = EvaluationContext.artifactId matched (Fabric workloads only — reliable)
#     FUZZY_TIME_WINDOW  = RequestId + ±60s time window match against audit log (best-effort)
#     UNATTRIBUTED       = No attribution possible
#
#   Identity attribution is NOT available for:
#     - Paginated Reports (not logged in gateway query log)
#     - Dataflow Gen1 (EvaluationContext not populated)
#     - DirectQuery user sessions (RequestId not in audit log)
#   Reference: https://learn.microsoft.com/en-us/data-integration/gateway/service-gateway-performance
#             https://3cloudsolutions.com/resources/monitoring-power-bi-on-premises-data-gateway-performance/
#
# [Unverified] All PySpark join logic requires Phase 5 validation in live environment.
#              Time-window join sizes and thresholds are [Assumption]-based starting points.
# =============================================================================

import os
from pyspark.sql import SparkSession
from pyspark.sql import functions as F
from pyspark.sql.window import Window
from pyspark.sql.types import StringType, LongType, DoubleType, TimestampType
from delta.tables import DeltaTable
from datetime import datetime, timezone, timedelta

spark = SparkSession.builder.getOrCreate()

# ── Configuration ─────────────────────────────────────────────────────────
# LAKEHOUSE_PATH: the Fabric OneLake root. Overridable via GATEWAYMON_LAKEHOUSE_ROOT
# so the REAL build_silver_* transforms can run against a LOCAL temp dir under the
# pbi-spark harness (starter/tests/test_medallion_spark.py) with no Fabric tenant.
# Default is unchanged -> Fabric runtime behavior is identical.
LAKEHOUSE_PATH = os.environ.get(
    "GATEWAYMON_LAKEHOUSE_ROOT",
    "abfss://<workspace>@onelake.dfs.fabric.microsoft.com/<lakehouse>.Lakehouse",
)
# Table storage format. Delta in Fabric; local tests set GATEWAYMON_TABLE_FORMAT=parquet
# to stay hermetic (no Delta JAR fetch). The read/write helpers honor this.
_TABLE_FORMAT = os.environ.get("GATEWAYMON_TABLE_FORMAT", "delta")
BRONZE_PATH = f"{LAKEHOUSE_PATH}/Tables"
SILVER_PATH = f"{LAKEHOUSE_PATH}/Tables"

# Time-window thresholds (seconds) for fuzzy joins — adjust based on Phase 5 observations
TRIAGE_TIME_WINDOW_SECS = 30  # QE ↔ RefreshHistory time window
EVENT_LOG_TIME_WINDOW_SECS = 120  # QE ↔ EventLog time window
ATTRIBUTION_TIME_WINDOW_SECS = 60  # QS ↔ Activity Events time window

# Incremental: only process records newer than this watermark
# In production: read from a watermark Delta table; simplified here
PROCESS_SINCE_DAYS = 1  # Process last N days; adjust for full backfill


# Roadmap T8. Hard import, NOT guarded: there is no sensible fallback for "can I
# read a table". 01_bronze_ingest.py guards its lib import because it has a real
# fallback parser; this notebook does not, and a silent degradation here is the
# exact defect being fixed. If the lib is missing, this notebook must not run.
from gateway_bronze_lib import read_table_strict, TableReadError  # noqa: E402


def read_bronze(table_name: str):
    """Read a bronze table.

    Returns None ONLY if the table does not exist yet (normal on a first run).
    Raises TableReadError on permissions / credential / corruption failures --
    previously every one of those returned None and this data source was
    silently dropped from the medallion.
    """
    return read_table_strict(
        spark, f"{BRONZE_PATH}/{table_name}", table_name, _TABLE_FORMAT
    )


def write_silver(df, table_name: str, partition_cols=None):
    path = f"{SILVER_PATH}/{table_name}"
    writer = (
        df.write.format(_TABLE_FORMAT).mode("overwrite").option("overwriteSchema", "true")
    )
    # An empty partitioned Parquet write emits no data files, so a later
    # reader cannot infer its schema. Delta retains schema in its log.
    if partition_cols and not (_TABLE_FORMAT == "parquet" and df.isEmpty()):
        writer = writer.partitionBy(*partition_cols)
    writer.save(path)
    print(f"[INFO] Wrote {df.count()} rows to {table_name}")


# ─────────────────────────────────────────────────────────────────────────────
# SILVER 1: silver_query_execution
# Join QueryExecution + QueryStart on RequestId; add EvaluationContext fields
# ─────────────────────────────────────────────────────────────────────────────
def build_silver_query_execution():
    print("[silver_query_execution] Building...")

    qe_df = read_bronze("bronze_query_execution")
    qs_df = read_bronze("bronze_query_start")

    if qe_df is None:
        print("[WARN] bronze_query_execution not found; skipping")
        return

    keys = ["RequestId", "QueryTrackingId"]
    end = "QueryExecutionEndTimeUTC"
    missing = set(keys + [end, "SpoolingTotalDataSize"]) - set(qe_df.columns)
    if missing:
        raise ValueError(f"Missing required execution columns: {sorted(missing)}")
    invalid = (F.col(end).isNull() | F.col("RequestId").isNull() | (F.trim("RequestId") == "")
               | F.col("QueryTrackingId").isNull() | (F.trim("QueryTrackingId") == ""))
    if qe_df.where(invalid).take(1):
        raise ValueError("Query execution requires both identifiers and an end time")

    # A replay can repeat a payload under a different file ID. Provenance
    # selects a reproducible representative only after payload agreement.
    by_end = Window.partitionBy(*keys).orderBy(F.col(end).desc())
    latest = (qe_df.withColumn("_rank", F.dense_rank().over(by_end))
              .filter("_rank = 1").drop("_rank"))
    payload = [c for c in qe_df.columns if not c.startswith("_") or c == "_gateway_host"]
    if (latest.select(*payload).distinct().groupBy(*keys).count().filter("count > 1").take(1)):
        raise ValueError("Conflicting executions share the latest end time and query key")
    provenance = [c for c in qe_df.columns if c not in payload]
    order = [F.to_json(F.struct(*provenance))] if provenance else [F.col(end)]
    qe_dedup = (latest.withColumn("_rn", F.row_number().over(Window.partitionBy(*keys).orderBy(*order)))
                .filter("_rn = 1").drop("_rn"))

    # Resolve the latest version first. A malformed correction must not
    # resurrect an older valid version or dilute the Gold failure rate.
    if "Success" in qe_dedup.columns:
        eligible = qe_dedup.filter(F.col("Success").isNotNull())
        if eligible.isEmpty() and not qe_dedup.isEmpty():
            raise ValueError("All latest query outcomes are unknown. Preserve previous Silver.")
        qe_dedup = eligible

    if qs_df is not None:
        missing = set(keys + ["QueryStartTimeUTC"]) - set(qs_df.columns)
        if missing:
            raise ValueError(f"Missing required query start columns: {sorted(missing)}")
        if "artifact_type" not in qs_df.columns and "artifact_kind" in qs_df.columns:
            qs_df = qs_df.withColumnRenamed("artifact_kind", "artifact_type")
        for name in ("EvaluationContext", "artifact_id", "artifact_type"):
            if name not in qs_df.columns:
                qs_df = qs_df.withColumn(name, F.lit(None).cast("string"))
        qs_select = qs_df.select(
            "RequestId", "QueryTrackingId", "QueryStartTimeUTC", "EvaluationContext",
            "artifact_id", "artifact_type",
        )
        # Lexical ordering is reproducible, but cannot establish which
        # artifact actually initiated the request. Reject conflicting ties.
        qs_rank = Window.partitionBy(*keys).orderBy(F.col("QueryStartTimeUTC").desc_nulls_last())
        latest_start = (qs_select.withColumn("_rank", F.dense_rank().over(qs_rank))
                        .filter("_rank = 1").drop("_rank"))
        identities = latest_start.select(*keys, "artifact_id", "artifact_type").distinct()
        if identities.groupBy(*keys).count().where("count > 1").take(1):
            raise ValueError("Conflicting query starts share the latest time and execution key")
        qs_select = latest_start.groupBy(*keys).agg(
            F.max("QueryStartTimeUTC").alias("QueryStartTimeUTC"),
            F.min("artifact_id").alias("artifact_id"), F.min("artifact_type").alias("artifact_type"),
            F.min("EvaluationContext").alias("EvaluationContext"))
        silver_qe = qe_dedup.join(qs_select, on=["RequestId", "QueryTrackingId"], how="left")
    else:
        silver_qe = qe_dedup.withColumn(
            "QueryStartTimeUTC", F.lit(None).cast(TimestampType())
        ).withColumn("EvaluationContext", F.lit(None).cast(StringType()))
        silver_qe = silver_qe.withColumn("artifact_id", F.lit(None).cast(StringType()))
        silver_qe = silver_qe.withColumn(
            "artifact_type", F.lit(None).cast(StringType())
        )

    # Computed columns
    silver_qe = silver_qe.withColumn(
        "is_spooled", F.col("SpoolingTotalDataSize") > 0
    ).withColumn("_partition_date", F.to_date(F.col("QueryExecutionEndTimeUTC")))

    write_silver(
        silver_qe, "silver_query_execution", partition_cols=["_partition_date"]
    )


# ─────────────────────────────────────────────────────────────────────────────
# SILVER 2: silver_triage — Unified Failure Triage (DIFFERENTIATOR #2)
#
# Joins: failed silver_query_execution + bronze_refresh_history + bronze_event_log
#
# Join strategy:
#   Level 1 (EXACT_REQUESTID): QE.RequestId = RefreshHistory.RequestId
#   Level 2 (TIME_WINDOW):     |QE.EndTime - RefreshHistory.StartTime| ≤ 30s
#                               AND same GatewayObjectId is unavailable from refresh history
#                               so we use ±30s window on QE.EndTime vs RefreshHistory.EndTime
#   Level 3 (HOST_ONLY):       EventLog join on hostname + ±120s time window
#
# LABEL — triage_confidence tells you how much to trust the correlation:
#   EXACT_REQUESTID: trust high
#   TIME_WINDOW:     trust medium — may join unrelated events
#   HOST_ONLY:       trust low — temporal coincidence only
# ─────────────────────────────────────────────────────────────────────────────
def build_silver_triage():
    print("[silver_triage] Building...")

    silver_qe = read_bronze("silver_query_execution")
    rh_df = read_bronze("bronze_refresh_history")
    el_df = read_bronze("bronze_event_log")

    if silver_qe is None:
        print("[WARN] silver_query_execution not found; skipping triage")
        return

    # Only look at failed queries
    failed_qe = silver_qe.filter(F.col("Success") == False)

    # An empty authoritative input is a valid empty snapshot, not a reason
    # to leave yesterday's failed queries in the output.

    triage_base = failed_qe.select(
        "RequestId",
        "QueryTrackingId",
        "GatewayObjectId",
        "DataSource",
        "QueryType",
        "QueryExecutionEndTimeUTC",
        "ErrorMessage",
        "artifact_id",
        (F.col("_gateway_host") if "_gateway_host" in failed_qe.columns
         else F.lit(None).cast(StringType())).alias("_gateway_host"),
        F.col("SpoolingTotalDataSize").alias("SpoolBytes"),
    ).withColumnRenamed("QueryExecutionEndTimeUTC", "qe_end_time")

    # ── Level 1: Exact RequestId join with RefreshHistory ──────────────────
    rh_base = None
    if rh_df is not None:
        rh_base = rh_df.select(
            "RequestId",
            "DatasetId",
            "WorkspaceId",
            "Status",
            "StartTime",
            "EndTime",
            "ServiceExceptionJson",
        ).withColumnRenamed("RequestId", "rh_RequestId")

        exact_join = (
            triage_base.join(
                rh_base,
                triage_base["RequestId"] == rh_base["rh_RequestId"],
                how="inner",
            )
            .withColumn("triage_confidence", F.lit("EXACT_REQUESTID"))
            .drop("rh_RequestId")
            # Collector replays can repeat or revise a refresh record. Preserve
            # the query grain and choose the nearest service observation, then
            # stable secondary fields when times tie.
            .withColumn("_exact_rank", F.row_number().over(
                Window.partitionBy("RequestId", "QueryTrackingId").orderBy(
                    F.abs(F.unix_timestamp("qe_end_time") - F.unix_timestamp("EndTime")).asc_nulls_last(),
                    F.col("EndTime").desc_nulls_last(), F.col("StartTime").desc_nulls_last(),
                    F.col("DatasetId").asc_nulls_last(), F.col("WorkspaceId").asc_nulls_last(),
                    F.col("Status").asc_nulls_last(), F.col("ServiceExceptionJson").asc_nulls_last(),
                )))
            .filter(F.col("_exact_rank") == 1).drop("_exact_rank")
        )

        # ── Level 2: Time-window join for rows without exact match ──────────
        unmatched_qe = triage_base.join(
            rh_base.withColumnRenamed("rh_RequestId", "RequestId"),
            on="RequestId",
            how="left_anti",
        )

        # Time window join: |qe_end_time - rh EndTime| ≤ TRIAGE_TIME_WINDOW_SECS
        # [Assumption] Refresh history EndTime approximates gateway query completion time
        # [BEST-EFFORT] This may join unrelated records — label accordingly
        rh_with_ts = rh_base.withColumn(
            "rh_end_ts", F.col("EndTime").cast(TimestampType())
        )
        # U15: this non-equi window join can match ONE gateway query to MANY refresh
        # rows that fall inside ±TRIAGE_TIME_WINDOW_SECS, duplicating the query and
        # inflating failure counts. Keep only the nearest-in-time refresh per query
        # (row_number over RequestId + QueryTrackingId, ordered by |Δt|) so one query maps to <=1
        # refresh record. A query with no match keeps its single all-null row
        # (gap = null -> nulls_last -> rank 1) and stays GATEWAY_ONLY. The window
        # dedup structurally guarantees output row-count <= input, closing the fan-out.
        # [Fabric-verify-pending: compile-checked here; window semantics run in Spark.]
        tw_join = (
            unmatched_qe.alias("qe")
            .join(
                rh_with_ts.alias("rh"),
                F.abs(
                    F.unix_timestamp("qe.qe_end_time")
                    - F.unix_timestamp("rh.rh_end_ts")
                )
                <= TRIAGE_TIME_WINDOW_SECS,
                how="left",
            )
            .withColumn(
                "_tw_gap",
                F.abs(
                    F.unix_timestamp("qe.qe_end_time")
                    - F.unix_timestamp("rh.rh_end_ts")
                ),
            )
            .withColumn(
                "_tw_rank",
                F.row_number().over(
                    Window.partitionBy(F.col("qe.RequestId"), F.col("qe.QueryTrackingId")).orderBy(
                        F.col("_tw_gap").asc_nulls_last(),
                        F.col("rh.EndTime").desc_nulls_last(), F.col("rh.StartTime").desc_nulls_last(),
                        F.col("rh.DatasetId").asc_nulls_last(), F.col("rh.WorkspaceId").asc_nulls_last(),
                        F.col("rh.Status").asc_nulls_last(), F.col("rh.ServiceExceptionJson").asc_nulls_last(),
                    )
                ),
            )
            .filter(F.col("_tw_rank") == 1)
            .drop("_tw_rank", "_tw_gap")
            .withColumn(
                "triage_confidence",
                F.when(
                    F.col("rh.DatasetId").isNotNull(), F.lit("TIME_WINDOW")
                ).otherwise(F.lit("GATEWAY_ONLY")),
            )
            .select(
                "qe.RequestId",
                "qe.QueryTrackingId",
                "qe.GatewayObjectId",
                "qe.DataSource",
                "qe.QueryType",
                "qe.qe_end_time",
                "qe.ErrorMessage",
                "qe.artifact_id",
                "qe._gateway_host",
                "qe.SpoolBytes",
                "rh.DatasetId",
                "rh.WorkspaceId",
                "rh.Status",
                "rh.StartTime",
                "rh.EndTime",
                "rh.ServiceExceptionJson",
                "triage_confidence",
            )
        )

        # A successful refresh provides context, never evidence of failure.
        refresh_triage = exact_join.unionByName(tw_join, allowMissingColumns=True).withColumn(
            "failure_layer_refresh", F.lower(F.trim("Status")).eqNullSafe("failed")
        )
    else:
        # No refresh history available — QE failures only
        refresh_triage = triage_base.withColumn(
            "triage_confidence", F.lit("GATEWAY_ONLY")
        ).withColumn("failure_layer_refresh", F.lit(False))
        for name, dtype in [("DatasetId", "string"), ("WorkspaceId", "string"), ("Status", "string"),
                            ("StartTime", "timestamp"), ("EndTime", "timestamp"), ("ServiceExceptionJson", "string")]:
            refresh_triage = refresh_triage.withColumn(name, F.lit(None).cast(dtype))

    # ── Level 3: EventLog join on hostname + time window ───────────────────
    if el_df is not None:
        el_errors = el_df.filter(
            F.col("LevelDisplayName").isin(["Error", "Warning"])
        ).select(
            F.col("TimeCreated").alias("evt_time"),
            F.col("EventId"),
            F.col("LevelDisplayName").alias("evt_level"),
            F.col("Message").alias("evt_message"),
            F.col("GatewayHostName"),
            F.col("EventSource"),
        )

        # Left join: same host and ±EVENT_LOG_TIME_WINDOW_SECS around qe_end_time.
        # [BEST-EFFORT] No GatewayObjectId correlation; missing host means no match.
        # U15 (event-log arm): a single triage row can fall within ±window of MANY
        # OS events, fanning one query into N rows and double-counting failures.
        # Keep only the NEAREST-in-time OS event per triage query (row_number over
        # the query execution's RequestId + QueryTrackingId by |Δt|, nulls_last).
        # Structurally guarantees output row-count <= input for this arm too.
        # [Fabric-verify-pending: compile-checked here; window semantics run in Spark.]
        triage_with_events = (
            refresh_triage.alias("tr")
            .join(
                el_errors.alias("el"),
                (F.trim("tr._gateway_host") != "") &
                (F.lower(F.trim(F.col("tr._gateway_host"))) == F.lower(F.trim(F.col("el.GatewayHostName")))) &
                (F.abs(
                    F.unix_timestamp("tr.qe_end_time") - F.unix_timestamp("el.evt_time")
                )
                <= EVENT_LOG_TIME_WINDOW_SECS),
                how="left",
            )
            .withColumn(
                "_evt_gap",
                F.abs(F.unix_timestamp("tr.qe_end_time") - F.unix_timestamp("el.evt_time")),
            )
            .withColumn(
                "_evt_rank",
                F.row_number().over(
                    Window.partitionBy(F.col("tr.RequestId"), F.col("tr.QueryTrackingId")).orderBy(
                        F.col("_evt_gap").asc_nulls_last(), F.col("el.evt_time").asc_nulls_last(),
                        F.col("el.EventId").asc_nulls_last(), F.col("el.evt_message").asc_nulls_last(),
                        F.col("el.evt_level").asc_nulls_last(), F.col("el.EventSource").asc_nulls_last(),
                    )
                ),
            )
            .filter(F.col("_evt_rank") == 1)
            .drop("_evt_rank", "_evt_gap")
            .withColumn("failure_layer_os_event", F.col("el.EventId").isNotNull())
            .select(
                "tr.*",
                "el.evt_time",
                "el.EventId",
                "el.evt_level",
                "el.evt_message",
                "el.EventSource",
                "failure_layer_os_event",
            )
        )
    else:
        triage_with_events = refresh_triage.withColumn(
            "failure_layer_os_event", F.lit(False)
        )
        for name, dtype in [("evt_time", "timestamp"), ("EventId", "int"), ("evt_level", "string"),
                            ("evt_message", "string"), ("EventSource", "string")]:
            triage_with_events = triage_with_events.withColumn(name, F.lit(None).cast(dtype))

    # Derive failure_layer summary
    triage_final = triage_with_events.withColumn(
        "failure_layer",
        F.when(F.col("failure_layer_os_event"), F.lit("OS_SERVICE_EVENT"))
        .when(F.col("failure_layer_refresh") == True, F.lit("SERVICE_REFRESH_ERROR"))
        .when(F.col("ErrorMessage").isNotNull(), F.lit("GATEWAY_LOG_ERROR"))
        .otherwise(F.lit("UNKNOWN")),
    ).withColumn("_partition_date", F.to_date(F.col("qe_end_time")))

    # U15 guardrail: exactly one row per failed query execution. Checking only
    # for fan-out (<=) would permit silent loss when multiple tracking IDs share
    # a RequestId.
    _in = failed_qe.count()
    _out = triage_final.count()
    assert _out == _in, (
        f"silver_triage grain violation: {_out} output rows != {_in} failed input queries. "
        "A correlation join multiplied or lost a query execution."
    )
    print(f"[U15] silver_triage rows {_out} == failed input {_in} (grain preserved)")

    write_silver(triage_final, "silver_triage", partition_cols=["_partition_date"])


# ─────────────────────────────────────────────────────────────────────────────
# SILVER 3: silver_identity_attribution (DIFFERENTIATOR #3)
#
# Best-effort query → dataset/workspace/user attribution.
#
# !! READ BEFORE USING IN REPORTS !!
# This table must be labeled "BEST-EFFORT / FUZZY" on all report visuals.
# It is NOT a reliable audit trail. It is an operational approximation.
#
# Attribution methods (in order of reliability):
#   1. EvaluationContext.artifactId (Fabric workloads only)
#      — artifact_id parsed from QueryStart log in bronze_ingest
#      — Reliable where populated; absent for non-Fabric workloads
#   2. Power BI Activity Events RequestId match (±60s time window)
#      — Activity Events API: GET /v1.0/myorg/admin/activityevents
#      — Only reliable for OnDemand/API-triggered refreshes
#      — [Assumption] Activity Events API is accessible via admin SP
#   3. No match: UNATTRIBUTED
#
# Known non-attributable workload types:
#   - Paginated Reports (not logged in gateway query log)
#   - Dataflow Gen1 (EvaluationContext not populated)
#   - DirectQuery user sessions (RequestId not in audit log)
#
# Reference:
#   https://learn.microsoft.com/en-us/data-integration/gateway/service-gateway-performance
#   https://3cloudsolutions.com/resources/monitoring-power-bi-on-premises-data-gateway-performance/
# ─────────────────────────────────────────────────────────────────────────────
def build_silver_identity_attribution():
    print("[silver_identity_attribution] Building (BEST-EFFORT)...")

    silver_qe = read_bronze("silver_query_execution")
    if silver_qe is None:
        return

    keys = ["RequestId", "QueryTrackingId"]
    queries = silver_qe.select(
        *keys, "GatewayObjectId", "QueryStartTimeUTC", "QueryExecutionEndTimeUTC",
        "DataSource", "QueryType", "QueryExecutionDuration", "Success",
        "artifact_id", "artifact_type",
    )
    # T6. Never join on time alone. Prefer EvaluationContext. Treat two
    # different targets at the same minimum distance as ambiguous.
    missing = F.coalesce(F.trim(F.col("artifact_id")), F.lit("")) == ""
    events = read_bronze("bronze_activity_events")
    if events is not None and {"RequestId", "CreationTime", "DatasetId"} <= set(events.columns):
        if "_mock" in events.columns:
            events = events.where(F.col("_mock") == False)
        events = (events.select(
            F.col("RequestId").alias("_request"), F.trim("DatasetId").alias("_dataset"),
            F.expr("try_cast(CreationTime AS timestamp)").alias("_event_time"))
            .filter("length(trim(_request)) > 0 AND length(_dataset) > 0 AND _event_time IS NOT NULL"))
        candidates = (queries.filter(missing & F.col("QueryStartTimeUTC").isNotNull())
                      .select(*keys, "QueryStartTimeUTC")
                      .join(events, F.col("RequestId") == F.col("_request"), "inner")
                      .withColumn("_gap", F.abs(F.expr("unix_micros(QueryStartTimeUTC) - unix_micros(_event_time)")))
                      .where(F.col("_gap") <= ATTRIBUTION_TIME_WINDOW_SECS * 1_000_000))
        winners = (candidates.withColumn("_nearest", F.min("_gap").over(Window.partitionBy(*keys)))
                   .where("_gap = _nearest").groupBy(*keys)
                   .agg(F.min("_dataset").alias("_candidate"), F.max("_dataset").alias("_other")))
        queries = queries.join(winners, keys, "left")
    else:
        # Some event types have no request or dataset fields.
        queries = queries.withColumn("_candidate", F.lit(None).cast("string")).withColumn(
            "_other", F.lit(None).cast("string"))
    unique = F.col("_candidate") == F.col("_other")
    attribution = (
        queries.withColumn("attribution_confidence",
            F.when(~missing, "EVALUATION_CONTEXT").when(unique, "FUZZY_TIME_WINDOW").otherwise("UNATTRIBUTED"))
        .withColumn("attribution_method_note",
            F.when(~missing, "QueryStart.EvaluationContext")
            .when(unique, "Same RequestId and unique nearest activity dataset within 60 seconds of start")
            .when(F.col("_candidate").isNotNull(), "Ambiguous nearest activity datasets")
            .otherwise("No eligible activity match"))
        .withColumn("artifact_type", F.when(~missing, F.col("artifact_type")).when(unique, "SemanticModel"))
        .withColumn("artifact_id", F.when(~missing, F.col("artifact_id")).when(unique, F.col("_candidate")))
        .drop("_candidate", "_other")
        .withColumn(
            "_attribution_disclaimer",
            F.lit(
                "BEST-EFFORT ONLY. Do not use for compliance, billing, or security audit. "
                "Paginated Reports and Dataflow Gen1 are excluded by design. "
                "DirectQuery sessions are not correlated."
            ),
        )
        .withColumn("_partition_date", F.to_date(F.col("QueryExecutionEndTimeUTC")))
    )

    write_silver(
        attribution, "silver_identity_attribution", partition_cols=["_partition_date"]
    )


# ─────────────────────────────────────────────────────────────────────────────
# SILVER 4: silver_network_correlated (DIFFERENTIATOR #4)
#
# Joins NIC metrics with query execution records by host + time window.
# Adds network context to query performance for diagnosing bandwidth-limited refreshes.
# ─────────────────────────────────────────────────────────────────────────────
def build_silver_network_correlated():
    print("[silver_network_correlated] Building...")

    silver_qe = read_bronze("silver_query_execution")
    net_df = read_bronze("bronze_network_metrics")

    if silver_qe is None or net_df is None:
        print(
            "[WARN] Missing silver_query_execution or bronze_network_metrics; skipping"
        )
        return

    # A raw CSV may not carry host provenance. Never match unrelated NIC rows
    # when a host cannot be established; retain the query with null metrics.
    if "_gateway_host" not in silver_qe.columns:
        silver_qe = silver_qe.withColumn("_gateway_host", F.lit(None).cast(StringType()))

    # Keep all metrics from one observed NIC. Secondary fields resolve
    # ties deterministically. Retain legacy column names for report clients.
    order = [F.col(c).desc_nulls_last() for c in (
        "UtilizationPct", "BytesTotalPerSec", "CurrentBandwidthBps", "LatencyMs_PBIRelay")]
    rank = Window.partitionBy("GatewayHostName", "CollectedAtUTC").orderBy(*order)
    net_agg = (net_df.withColumn("GatewayHostName", F.lower(F.trim("GatewayHostName")))
               .where(F.col("GatewayHostName") != "")
               .withColumn("_nic_rank", F.row_number().over(rank)).where("_nic_rank = 1")
               .select("GatewayHostName", "CollectedAtUTC",
                       F.col("BytesTotalPerSec").alias("BytesTotalPerSec_max"),
                       F.col("UtilizationPct").alias("UtilizationPct_max"),
                       "LatencyMs_PBIRelay", "CurrentBandwidthBps"))

    # Time-window join: NIC sample within ±5 minutes of query execution end
    NET_WINDOW_SECS = 300  # 5 minutes

    correlated = (
        silver_qe.alias("qe")
        .join(
            net_agg.alias("net"),
            (F.lower(F.trim("qe._gateway_host")) == F.col("net.GatewayHostName"))
            & (
                F.abs(
                    F.unix_timestamp("qe.QueryExecutionEndTimeUTC")
                    - F.unix_timestamp("net.CollectedAtUTC")
                )
                <= NET_WINDOW_SECS
            ),
            how="left",
        )
        # U15: with a ~5-min NIC collection cadence and a ±5-min window, more than
        # one net_agg sample can fall in range and fan the query row out. Keep the
        # nearest NIC sample per query (row_number over RequestId + QueryTrackingId) so one
        # query maps to <=1 network row; a query with no sample keeps its single
        # all-null row. Structurally guarantees output row-count <= input.
        # [Fabric-verify-pending: compile-checked here; window semantics run in Spark.]
        .withColumn(
            "_net_gap",
            F.abs(
                F.unix_timestamp("qe.QueryExecutionEndTimeUTC")
                - F.unix_timestamp("net.CollectedAtUTC")
            ),
        )
        .withColumn(
            "_net_rank",
            F.row_number().over(
                Window.partitionBy(F.col("qe.RequestId"), F.col("qe.QueryTrackingId")).orderBy(
                    F.col("_net_gap").asc_nulls_last(), F.col("net.CollectedAtUTC").asc_nulls_last()
                )
            ),
        )
        .filter(F.col("_net_rank") == 1)
        .drop("_net_rank", "_net_gap")
        .select(
            "qe.RequestId",
            "qe.QueryTrackingId",
            "qe.GatewayObjectId",
            "qe.DataSource",
            "qe.QueryType",
            "qe.QueryExecutionEndTimeUTC",
            "qe.QueryExecutionDuration",
            "qe.SpoolingTotalDataSize",
            "qe.Success",
            "qe.ErrorMessage",
            F.col("net.CollectedAtUTC").alias("NetworkSampleUTC"),
            "net.BytesTotalPerSec_max",
            "net.UtilizationPct_max",
            "net.LatencyMs_PBIRelay",
            "net.CurrentBandwidthBps",
        )
        .withColumn(
            # Estimated network throughput efficiency: how fast we transferred data
            # SpoolingTotalDataSize / (QueryExecutionDuration_s * BytesTotalPerSec)
            # [Inference] SpoolingTotalDataSize is compressed bytes; ratio is approximate
            "network_throughput_efficiency",
            F.when(
                (F.col("SpoolingTotalDataSize") > 0)
                & (F.col("BytesTotalPerSec_max") > 0)
                & (F.col("QueryExecutionDuration") > 0),
                F.col("SpoolingTotalDataSize")
                / (
                    (F.col("QueryExecutionDuration") / 1000.0)
                    * F.col("BytesTotalPerSec_max")
                ),
            ).otherwise(F.lit(None).cast(DoubleType())),
        )
        .withColumn("_partition_date", F.to_date(F.col("QueryExecutionEndTimeUTC")))
    )

    write_silver(
        correlated, "silver_network_correlated", partition_cols=["_partition_date"]
    )


# ── ENTRY POINT ─────────────────────────────────────────────────────────────
# Auto-runs in a Fabric notebook (where __name__ is not "__main__"). Tests import
# this module to call build_* directly, and set GATEWAYMON_AUTORUN=0 to suppress
# the auto-run so importing does not execute the pipeline against Fabric paths.
if __name__ == "__main__" or os.environ.get("GATEWAYMON_AUTORUN", "1") != "0":
    from gateway_bronze_lib import pipeline_run
    with pipeline_run(spark, "silver", _TABLE_FORMAT):
        print(
            f"=== 02_silver_correlate.py starting at {datetime.now(timezone.utc).isoformat()} ==="
        )
        build_silver_query_execution()
        build_silver_triage()
        build_silver_identity_attribution()
        build_silver_network_correlated()
        print("=== 02_silver_correlate.py complete ===")
