# =============================================================================
# 01_bronze_ingest.py
# Label: [NET-NEW + ADAPTED-FROM-FPM]
#
# Pain point addressed: #4 — PBIT breaks on gateway upgrade / log schema drift
# This is DIFFERENTIATOR #5 — the schema-adaptive parser.
#
# What this does:
#   Reads raw gateway log CSVs (staged as JSON by Collect-GatewayLogs.ps1)
#   + all other collector JSON outputs and writes them to Bronze Delta tables
#   in OneLake. The CRITICAL property is column-NAME-based parsing (not
#   positional), which means adding a new column to a gateway log file does
#   NOT cause DataFormat.Error.
#
# PARSER STATUS (read this before trusting the header):
#   The scalable, column-NAME-based, native-Spark parser lives in the shared
#   module gateway_bronze_lib.read_gateway_csv() -- PERMISSIVE mode,
#   _corrupt_record capture, RFC-4180 quoting, mergeSchema; identity extraction
#   (add_artifact_identity) via UDF-FREE native Spark SQL. BOTH starter/tests
#   tiers exercise THAT LIB and it PASSES against a real Spark engine
#   (see tests/README.md).
#
#   As of 2026-07-02 (U19 follow-up) this notebook now ROUTES its gateway-log
#   ingest THROUGH gateway_bronze_lib.read_gateway_csv() -- the native-Spark,
#   column-name-based, _sanitize_columns()-protected path that the tests exercise
#   and that is PROVEN on real Spark. This closes the pain #4 live-tenant gap:
#   the notebook path is now immune to BOTH the positional DataFormat.Error (that
#   breaks the Microsoft PBIT template) AND the InvalidColumnName failure on new
#   unit-suffixed headers like `Something(ms)` (confirmed on a real tenant via
#   Load-to-Tables -- see LIVE-TENANT-FINDINGS.md 2026-07-01). The legacy
#   driver-side parser (parse_csv_schema_adaptive, below) is RETAINED only as a
#   documented FALLBACK for the JSON-staged (RawCsvContent) collector format and
#   for non-standard dialects; the primary path is the lib.
#
#   IMPORTANT (pain #4 procedural fix, unchanged): do NOT ingest the raw gateway
#   CSV via Fabric's Load-to-Tables shortcut -- that platform path fails at schema
#   inference on `(ms)`/`(bytes)` headers BEFORE any of our code runs. Always
#   route through this notebook.
#
# Schema-adaptivity design (driver-side parser below):
#   - Known columns are mapped/renamed by name (never by position)
#   - Unknown/new columns flow through via mergeSchema on write
#   - Malformed rows captured in _corrupt_record instead of failing the job
#
# Adapted from:
#   FPM log schema mappings:
#     https://github.com/microsoft/fabric-toolbox/tree/main/monitoring/fabric-platform-monitoring
#   RuiRomano/pbigtwmonitor incremental pattern (watermark concept):
#     https://github.com/RuiRomano/pbigtwmonitor
#   MS Gateway Performance Monitoring — authoritative column names:
#     https://learn.microsoft.com/en-us/data-integration/gateway/service-gateway-performance
#
# Optional FPM bridge:
#   If USE_FPM_BRIDGE = True, reads from FPM's Eventhouse tables exposed
#   as Delta via Eventhouse OneLake availability feature:
#     https://learn.microsoft.com/en-us/fabric/real-time-intelligence/event-house-onelake-availability
#   [Assumption] Eventhouse OneLake availability is enabled on customer's Eventhouse.
#
# [Unverified] This notebook has NOT been executed in a live Fabric PySpark
#              environment. All PySpark API calls require Phase 5 validation.
#              Fabric notebook variable names (LAKEHOUSE_PATH, etc.) are
#              [Assumption]-based on Fabric notebook documentation.
#
# Column names sourced from:
#   https://learn.microsoft.com/en-us/data-integration/gateway/service-gateway-performance
# =============================================================================

# ── Fabric notebook: set these as notebook parameters or pipeline variables ──
# All three roots are overridable via env vars so the ingest can run against a
# LOCAL temp dir under the pbi-spark harness (no Fabric tenant). Defaults are
# unchanged -> Fabric runtime behavior is identical.
import os

LAKEHOUSE_PATH = os.environ.get(
    "GATEWAYMON_LAKEHOUSE_ROOT",
    "abfss://<workspace>@onelake.dfs.fabric.microsoft.com/<lakehouse>.Lakehouse",
)
LANDING_PATH = os.environ.get(
    "GATEWAYMON_LANDING_ROOT", f"{LAKEHOUSE_PATH}/Files/bronze_landing"
)  # Where PS scripts drop JSON
BRONZE_PATH = f"{LAKEHOUSE_PATH}/Tables"  # Delta tables destination
# Table storage format: delta in Fabric; local tests set GATEWAYMON_TABLE_FORMAT=parquet.
_TABLE_FORMAT = os.environ.get("GATEWAYMON_TABLE_FORMAT", "delta")
USE_FPM_BRIDGE = False  # Set True if you have FPM Eventhouse with OneLake availability

# ── FPM bridge config (only used if USE_FPM_BRIDGE = True) ──
FPM_EVENTHOUSE_DELTA_PATH = (
    ""  # Path to FPM Eventhouse Delta tables (OneLake availability)
)

# ── Configuration ──────────────────────────────────────────────────────────
from pyspark.sql import SparkSession
from pyspark.sql import functions as F
from pyspark.sql.types import (
    StructType,
    StructField,
    StringType,
    LongType,
    DoubleType,
    TimestampType,
    BooleanType,
    DateType,
    MapType,
    ArrayType,
)
from delta.tables import DeltaTable
from gateway_bronze_lib import read_table_strict
import json
import csv
import io
import base64
import binascii
import uuid
import hashlib
from datetime import datetime, timezone

# Correlates every row this notebook run writes -- schema-drift records now, and
# the pipeline run log in roadmap T13. Overridable so an orchestrator can thread
# one id through the whole bronze->silver->gold chain.
_RUN_ID = os.environ.get("GATEWAYMON_RUN_ID") or f"run-{uuid.uuid4().hex[:12]}"

spark = SparkSession.builder.getOrCreate()
try:
    spark.conf.set("spark.sql.extensions", "io.delta.sql.DeltaSparkSessionExtension")
    spark.conf.set(
        "spark.sql.catalog.spark_catalog", "org.apache.spark.sql.delta.catalog.DeltaCatalog"
    )
except Exception:
    # Static configs can only be set before the SparkContext starts, but
    # getOrCreate() above may have just returned an ALREADY-ACTIVE session (e.g.
    # this notebook imported alongside other Spark-touching modules in the same
    # process, as in test_tenant_spark.py) -- Spark rejects re-setting a static
    # config post-start even to the same value. If the caller's session already
    # has Delta wired up (via configure_spark_with_delta_pip or equivalent),
    # this is a harmless no-op; if it genuinely lacks Delta support, downstream
    # Delta reads/writes will fail there with a clear error instead.
    pass

# ── Shared bronze lib: single source of truth for the schema-adaptive,
#    column-name-sanitizing gateway CSV reader (the tested, real-Spark-proven
#    pain #4 fix). The notebook's gateway-log path routes through this. ──
# In Fabric, %run the lib notebook first, OR (local/CI) import it from the same
# folder. Guarded so the notebook still loads if the lib isn't importable, in
# which case ingest_gateway_logs() falls back to the driver-side parser.
try:
    from gateway_bronze_lib import (
        read_gateway_csv,
        classify_read_failure,
        cast_query_execution,
        add_artifact_identity,
        QUERY_EXECUTION_RENAME,
    )

    _BRONZE_LIB_AVAILABLE = True
except ImportError:
    _BRONZE_LIB_AVAILABLE = False
    print(
        "[WARN] gateway_bronze_lib not importable -- gateway-log ingest will use "
        "the driver-side fallback parser. In Fabric, %run the lib notebook first."
    )

# ── KNOWN COLUMN SCHEMA — sourced from MS docs, not invented ───────────────
# Source: https://learn.microsoft.com/en-us/data-integration/gateway/service-gateway-performance
# These are the EXACT column names from the gateway log CSV files.
# Note: column names in the file include units in parens, e.g. "QueryExecutionDuration(ms)"
# We normalize by stripping units in parens for Delta column names.

QUERY_EXECUTION_KNOWN_COLS = {
    # CSV column name (as written by gateway) -> Delta column name, PySpark type
    "GatewayObjectId": ("GatewayObjectId", StringType()),
    "RequestId": ("RequestId", StringType()),
    "DataSource": ("DataSource", StringType()),
    "QueryTrackingId": ("QueryTrackingId", StringType()),
    "QueryExecutionEndTimeUTC": ("QueryExecutionEndTimeUTC", TimestampType()),
    "QueryExecutionDuration(ms)": ("QueryExecutionDuration", LongType()),
    "QueryType": ("QueryType", StringType()),
    "DataProcessingEndTimeUTC": ("DataProcessingEndTimeUTC", TimestampType()),
    "DataProcessingDuration(ms)": ("DataProcessingDuration", LongType()),
    "Success": ("Success", BooleanType()),
    "ErrorMessage": ("ErrorMessage", StringType()),
    "SpoolingDiskWritingDuration(ms)": ("SpoolingDiskWritingDuration", LongType()),
    "SpoolingDiskReadingDuration(ms)": ("SpoolingDiskReadingDuration", LongType()),
    "SpoolingTotalDataSize(bytes)": ("SpoolingTotalDataSize", LongType()),
    "DataReadingAndSerializationDuration(ms)": (
        "DataReadingAndSerializationDuration",
        LongType(),
    ),
    "DiskRead(byte/sec)": ("DiskRead", DoubleType()),
    "DiskWrite(byte/sec)": ("DiskWrite", DoubleType()),
}

QUERY_START_KNOWN_COLS = {
    "GatewayObjectId": ("GatewayObjectId", StringType()),
    "RequestId": ("RequestId", StringType()),
    "QueryTrackingId": ("QueryTrackingId", StringType()),
    "QueryStartTimeUTC": ("QueryStartTimeUTC", TimestampType()),
    "QueryType": ("QueryType", StringType()),
    "DataSource": ("DataSource", StringType()),
    # EvaluationContext is a JSON blob (artifactId etc.) — keep as string, parse below
    "EvaluationContext": ("EvaluationContext", StringType()),
}

SYSTEM_COUNTER_KNOWN_COLS = {
    "GatewayObjectId": ("GatewayObjectId", StringType()),
    "CounterTimeUTC": ("CounterTimeUTC", TimestampType()),
    "SystemCPUPercent": ("SystemCPUPercent", DoubleType()),
    "SystemMEMUsedPercent": ("SystemMEMUsedPercent", DoubleType()),
    "GatewayCPUPercent": ("GatewayCPUPercent", DoubleType()),
    "GatewayMEMKb": ("GatewayMEMKb", LongType()),
}


def parse_csv_schema_adaptive(
    raw_csv: str,
    known_cols: dict,
    source_file: str,
    log_type: str,
    host: str,
    collected_at: str,
):
    """
    Parse a raw CSV string using column-NAME-based matching (not positional).
    This is DIFFERENTIATOR #5: schema-adaptive parsing.

    Design:
      - First row = headers. Map each header to known_cols dict.
      - Known columns: cast to correct type.
      - Unknown columns: collect into _extra_cols MAP<STRING, STRING>.
      - Missing known columns: fill with None (null).
      - Result: a list of dicts suitable for spark.createDataFrame().

    Why this matters:
      The Microsoft PBIT template uses positional CSV parsing in Power Query.
      When the gateway team adds a new column between existing columns (confirmed
      in community reports post-upgrade), the positional index shifts and
      Power Query raises DataFormat.Error: "more columns in result than expected."
      Column-name-based parsing is immune to this failure mode.
    """
    # FIX (Phase 5 hardening): use a proper RFC-4180 CSV reader instead of a
    # naive line.split(","). ErrorMessage (and QueryText/EvaluationContext) can
    # contain commas, quotes, and embedded newlines; a naive split silently
    # corrupts every row where that happens -- and ErrorMessage is central to
    # Differentiator #2 (triage), so this bug would poison the highest-value join.
    # Python's csv module handles quoted fields, escaped quotes (""), and
    # embedded commas/newlines correctly. We still parse by column NAME (not
    # position), preserving schema-adaptivity (Differentiator #5).
    reader = csv.reader(io.StringIO(raw_csv))
    try:
        all_rows = list(reader)
    except csv.Error:
        # Never raise: fall back to line-based read so one bad file can't halt ingest
        all_rows = [ln.split(",") for ln in raw_csv.strip().splitlines()]

    if len(all_rows) < 2:
        return []  # Empty or header-only file

    headers = [h.strip().strip('"') for h in all_rows[0]]

    # Build a mapping: csv_header_index -> (delta_col_name, type_obj) or None
    col_map = {}  # index -> (delta_name, type) for known cols
    for i, h in enumerate(headers):
        if h in known_cols:
            col_map[i] = known_cols[h]
        # else: will go to _extra_cols

    records = []
    for values in all_rows[1:]:
        if not values or (len(values) == 1 and not values[0].strip()):
            continue
        # csv.reader already stripped the outer quotes and un-escaped "";
        # trim residual whitespace only.
        values = [v.strip() if v is not None else v for v in values]

        row = {}
        extra_cols = {}
        cast_errors = []  # U14: per-row quarantine of unparseable values

        for i, val in enumerate(values):
            if i >= len(headers):
                # More values than headers — capture as overflow
                extra_cols[f"_overflow_{i}"] = val
                continue

            header = headers[i]
            if i in col_map:
                delta_name, col_type = col_map[i]
                # U14: distinguish a genuine null from an UNPARSEABLE value. A bad
                # numeric (e.g. "N/A" in a (ms) column) must not be silently coerced
                # to null with no trace — record it in _cast_errors so data-quality
                # issues are visible in the bronze table, not masked.
                casted, cast_ok = _cast_value(val, col_type)
                row[delta_name] = casted
                if not cast_ok:
                    cast_errors.append(
                        {"column": delta_name, "raw_value": val,
                         "target_type": type(col_type).__name__}
                    )
            else:
                # Unknown column — preserve in _extra_cols
                extra_cols[header] = val

        # Fill missing known columns with None
        for csv_name, (delta_name, _) in known_cols.items():
            if delta_name not in row:
                row[delta_name] = None

        row["_extra_cols"] = extra_cols if extra_cols else {}
        # U14: sidecar of quarantined cast failures (empty list when the row is clean).
        row["_cast_errors"] = cast_errors
        row["_source_file"] = source_file
        row["_log_type"] = log_type
        row["_gateway_host"] = host
        row["_ingested_at"] = collected_at

        records.append(row)

    return records


def _cast_value(val: str, col_type):
    """Best-effort type casting. Never raises.

    U14: returns a (value, cast_ok) tuple so the caller can distinguish a genuine
    null/empty (cast_ok=True, value=None) from an UNPARSEABLE value that was coerced
    to null (cast_ok=False). The latter is quarantined into the row's _cast_errors
    so silent data-quality loss becomes visible.
    """
    if (
        val is None
        or val.strip() == ""
        or val.strip().lower() in ("null", "nan", "none")
    ):
        return None, True  # legitimate null — not an error
    try:
        if isinstance(col_type, LongType):
            return int(float(val)), True  # float() first handles "0.0" strings
        elif isinstance(col_type, DoubleType):
            return float(val), True
        elif isinstance(col_type, BooleanType):
            token = val.strip().lower()
            if token in ("true", "1", "yes"):
                return True, True
            if token in ("false", "0", "no"):
                return False, True
            return None, False
        elif isinstance(col_type, TimestampType):
            # Gateway timestamps are UTC ISO8601 or "YYYY-MM-DD HH:MM:SS"
            # Return as string; Spark timestamp cast handles both formats
            return val, True
        else:
            return val, True
    except (ValueError, TypeError):
        # Unparseable for the target type — coerce to null but FLAG it (U14).
        return None, False


def parse_evaluation_context(df):
    """
    Parse the EvaluationContext JSON column from QueryStart logs.
    EvaluationContext contains artifactId (datasetId/dataflowId) for
    Fabric workloads only.

    [Unverified] EvaluationContext JSON structure confirmed from MS docs
    and 3Cloud blog analysis:
      https://learn.microsoft.com/en-us/data-integration/gateway/service-gateway-performance
      https://3cloudsolutions.com/resources/monitoring-power-bi-on-premises-data-gateway-performance/

    LIMITATION: Only populated for Fabric workloads.
    NOT populated for: Dataflow Gen1, Paginated Reports, or Power BI
    datasets on shared capacity. These rows will have null artifact_id.
    """

    # FIX (Phase 5 hardening): EvaluationContext may be EITHER direct JSON OR
    # base64-encoded JSON (3Cloud community analysis indicates base64; MS docs
    # confirm the field but not its encoding). The previous version called
    # get_json_object directly, which returns NULL for every row if the value is
    # base64 -- silently zeroing out Differentiator #3 (identity attribution).
    # We now normalize first: if the raw value doesn't parse as JSON but does
    # base64-decode into JSON, use the decoded form. A UDF auto-detects per-row
    # so the pipeline works regardless of which encoding this gateway version emits.
    def _normalize_eval_context(raw):
        if raw is None:
            return None
        s = raw.strip()
        if not s:
            return None
        # 1) Already JSON?
        if s.startswith("{"):
            return s
        # 2) Try base64 -> JSON
        try:
            decoded = base64.b64decode(s, validate=True).decode(
                "utf-8", errors="strict"
            )
            if decoded.strip().startswith("{"):
                return decoded
        except (binascii.Error, ValueError, UnicodeDecodeError):
            pass
        # 3) Unknown format -- return raw so get_json_object yields null, but we
        #    keep the original for debugging in _extra/inspection.
        return s

    normalize_udf = F.udf(_normalize_eval_context, StringType())
    df = df.withColumn("_eval_context_json", normalize_udf(F.col("EvaluationContext")))

    df = df.withColumn(
        "artifact_id",
        F.when(
            F.col("_eval_context_json").isNotNull(),
            F.get_json_object(F.col("_eval_context_json"), "$.artifactId"),
        ).otherwise(F.lit(None).cast(StringType())),
    ).withColumn(
        "artifact_type",
        F.when(
            F.col("_eval_context_json").isNotNull(),
            F.get_json_object(F.col("_eval_context_json"), "$.artifactKind"),
        ).otherwise(F.lit(None).cast(StringType())),
    )
    # [Phase 5] Confirm the actual JSON key names ($.artifactId / $.artifactKind).
    # MS docs confirm the field carries artifactId for Fabric workloads; exact
    # key casing/nesting is [Unverified] until inspected against real logs.
    return df


def add_partition_date(df, ts_col: str):
    """Add _partition_date from a timestamp column for Delta partitioning."""
    return df.withColumn("_partition_date", F.to_date(F.col(ts_col)))


# ── MAIN INGEST LOGIC ────────────────────────────────────────────────────────


def _staged_files(pattern):
    """File identity includes the source URI and a content digest, not row values.

    A staged file is immutable once published. A changed file at the same URI
    is a new version; operators must stage complete, non-overlapping snapshots
    rather than append to old files. Content hashes require a full file read.
    """
    try:
        rows = (spark.read.format("binaryFile").load(pattern)
                .select("path", F.sha2("content", 256).alias("digest")).collect())
    except Exception as exc:
        if classify_read_failure(exc) == "missing":
            return []
        raise
    return [(r.path, hashlib.sha256((r.path + "|" + r.digest).encode()).hexdigest()) for r in rows]


def _with_file_provenance(frame, files):
    # Spark and Hadoop render local file URIs with different slash counts.
    # Normalize only the local URI prefix; ABFSS paths remain untouched.
    def normalized(col):
        return F.regexp_replace(col, r"^file:/+", "file:/")
    metadata = spark.createDataFrame(files, "_landing_file string, _landing_file_id string")
    metadata = metadata.withColumn("_file_join", normalized(F.col("_landing_file")))
    return (frame.withColumn("_file_join", normalized(F.input_file_name()))
            .join(F.broadcast(metadata), "_file_join", "left").drop("_file_join"))


def _read_staged_json(pattern, multiline=True, schema=None):
    files = _staged_files(pattern)
    if not files:
        return None
    reader = spark.read.option("multiLine", multiline).option("mode", "FAILFAST")
    if schema is not None:
        reader = reader.schema(schema)
    return _with_file_provenance(reader.json([p for p, _ in files]), files)


def ingest_gateway_logs_via_lib():
    """PRIMARY gateway-log path (U19): read the raw gateway CSVs directly with
    gateway_bronze_lib.read_gateway_csv -- native distributed Spark, column-NAME
    based (positional-drift immune, pain #4) AND _sanitize_columns-protected so
    new `(ms)`/`(bytes)` headers can't break the Delta write with
    InvalidColumnName (the live-tenant failure, LIVE-TENANT-FINDINGS.md).

    Reads QueryExecutionReport / QueryStartReport CSVs staged in LANDING_PATH.
    Returns True if it handled ingest, False to signal the caller to fall back
    to the JSON-staged driver-side parser.
    """
    if not _BRONZE_LIB_AVAILABLE:
        return False

    handled_any = False
    sources = [
        ("QueryExecution", QUERY_EXECUTION_KNOWN_COLS, "QueryExecutionEndTimeUTC", "bronze_query_execution"),
        ("QueryStart", QUERY_START_KNOWN_COLS, "QueryStartTimeUTC", "bronze_query_start"),
    ]
    for log_type, contract, timestamp, table in sources:
        pattern = f"{LANDING_PATH}/{log_type}Report*.csv"
        files = _staged_files(pattern)
        if not files:
            continue

        # Spark binds CSV fields by position within a read. Files written by
        # different gateway versions can reorder columns or add a new one.
        # Group identical headers before reading the data under that schema.
        groups = {}
        for path, file_id in files:
            header = tuple(spark.read.option("header", True).option("multiLine", True)
                           .option("escape", '"').csv(path).columns)
            if header:
                groups.setdefault(header, []).append((path, file_id))
        for header, group in groups.items():
            paths = [p for p, _ in group]
            normalized = {contract[c][0] if c in contract else c: None for c in header}
            # A header is a schema observation even when no query rows arrived.
            _emit_schema_warnings([normalized], contract, log_type)
            if log_type == "QueryExecution":
                frame = cast_query_execution(read_gateway_csv(spark, paths, rename_map=QUERY_EXECUTION_RENAME))
            else:
                frame = add_artifact_identity(read_gateway_csv(spark, paths)).withColumnRenamed("artifact_kind", "artifact_type")
            frame = _with_file_provenance(frame, group)
            if frame.isEmpty():
                continue
            if timestamp in frame.columns:
                frame = frame.withColumn(timestamp, F.to_timestamp(timestamp))
                frame = add_partition_date(frame, timestamp)
            _write_bronze_delta(frame, table, ["_partition_date"] if timestamp in frame.columns else [])
            handled_any = True

    return handled_any


def _gateway_envelope_frame(records, contract):
    """Use the documented types, even when a batch has only null/empty fields.

    The raw CSV path publishes cast-error column names; preserve the richer
    envelope diagnostics in a separate compatible sidecar.
    """
    fields = [StructField(name, StringType() if isinstance(dtype, TimestampType) else dtype, True)
              for name, dtype in contract.values()]
    detail = StructType([StructField("column", StringType()), StructField("raw_value", StringType()),
                         StructField("target_type", StringType())])
    fields.extend([
        StructField("_extra_cols", MapType(StringType(), StringType())),
        StructField("_cast_errors", ArrayType(StringType())),
        StructField("_cast_error_details", ArrayType(detail)),
        *[StructField(name, StringType()) for name in
          ("_source_file", "_log_type", "_gateway_host", "_ingested_at", "_landing_file", "_landing_file_id")],
    ])
    normalized = []
    for row in records:
        details = row.get("_cast_errors") or []
        normalized.append({**row, "_cast_errors": [e["column"] for e in details],
                           "_cast_error_details": details,
                           "_ingested_at": str(row["_ingested_at"]) if row.get("_ingested_at") is not None else None})
    return spark.createDataFrame(normalized, StructType(fields))


def ingest_gateway_logs():
    """
    Gateway log ingest. PRIMARY path is the shared lib (ingest_gateway_logs_via_lib,
    reading raw CSVs). This function is the FALLBACK for the JSON-staged form
    (Collect-GatewayLogs.ps1 wraps CSV text in RawCsvContent) and for dialects the
    Spark reader mishandles; it uses the driver-side column-NAME parser.
    """
    # Try the tested, sanitizing lib path first (raw CSVs).
    if ingest_gateway_logs_via_lib():
        print(
            "[01_bronze_ingest] gateway logs ingested via gateway_bronze_lib "
            "(schema-adaptive + column-name-sanitized)."
        )

    print(f"[01_bronze_ingest] checking JSON-staged gateway logs in: {LANDING_PATH}")

    # Read all staged gateway log JSON files
    # [Assumption] Fabric Lakehouse Files/ is accessible via ABFSS path
    landing_df = _read_staged_json(f"{LANDING_PATH}/gateway_logs_*.json")
    if landing_df is None:
        return

    if landing_df.rdd.isEmpty():
        print("[INFO] No new gateway log records to ingest")
        return

    rows = landing_df.collect()
    print(f"[INFO] Found {len(rows)} staged file records")

    # Separate by log type
    qe_records = []  # QueryExecution
    qs_records = []  # QueryStart
    sc_records = []  # SystemCounter
    agg_records = []  # QueryAggregation (simplified for now)

    checked_headers = set()
    for row in rows:
        raw_csv = row["RawCsvContent"]
        log_type = row["LogType"]
        source_file = row["SourceFileName"]
        host = row["GatewayHostName"]
        collected = row["CollectedAtUtc"]

        contracts = {"QueryExecution": QUERY_EXECUTION_KNOWN_COLS, "QueryStart": QUERY_START_KNOWN_COLS,
                     "SystemCounter": SYSTEM_COUNTER_KNOWN_COLS}
        if log_type in contracts and raw_csv:
            header = tuple(c.strip() for c in next(csv.reader(io.StringIO(raw_csv)), []))
            if header and (log_type, header) not in checked_headers:
                contract = contracts[log_type]
                normalized = {contract[c][0] if c in contract else c: None for c in header}
                _emit_schema_warnings([normalized], contract, log_type)
                checked_headers.add((log_type, header))

        if log_type == "QueryExecution":
            parsed = parse_csv_schema_adaptive(
                raw_csv,
                QUERY_EXECUTION_KNOWN_COLS,
                source_file,
                log_type,
                host,
                collected,
            )
            for record in parsed:
                record["_landing_file"] = row["_landing_file"]
                record["_landing_file_id"] = row["_landing_file_id"]
            qe_records.extend(parsed)
        elif log_type == "QueryStart":
            parsed = parse_csv_schema_adaptive(
                raw_csv, QUERY_START_KNOWN_COLS, source_file, log_type, host, collected
            )
            for record in parsed:
                record["_landing_file"] = row["_landing_file"]
                record["_landing_file_id"] = row["_landing_file_id"]
            qs_records.extend(parsed)
        elif log_type == "SystemCounter":
            parsed = parse_csv_schema_adaptive(
                raw_csv,
                SYSTEM_COUNTER_KNOWN_COLS,
                source_file,
                log_type,
                host,
                collected,
            )
            for record in parsed:
                record["_landing_file"] = row["_landing_file"]
                record["_landing_file_id"] = row["_landing_file_id"]
            sc_records.extend(parsed)
        elif log_type == "QueryAggregation":
            agg_records.extend(
                [{"_raw": raw_csv, "_source_file": source_file, "_host": host}]
            )

    print(
        f"[INFO] Parsed: QE={len(qe_records)}, QS={len(qs_records)}, SC={len(sc_records)}, Agg={len(agg_records)}"
    )

    # ── Write QueryExecution Bronze Delta ──────────────────────────────────
    if qe_records:
        qe_df = _gateway_envelope_frame(qe_records, QUERY_EXECUTION_KNOWN_COLS)
        # Cast timestamp columns explicitly (Spark accepts ISO8601 strings)
        for ts_col in ["QueryExecutionEndTimeUTC", "DataProcessingEndTimeUTC"]:
            if ts_col in qe_df.columns:
                qe_df = qe_df.withColumn(ts_col, F.to_timestamp(F.col(ts_col)))
        qe_df = add_partition_date(qe_df, "QueryExecutionEndTimeUTC")

        _write_bronze_delta(
            qe_df, "bronze_query_execution", partition_cols=["_partition_date"]
        )


    # ── Write QueryStart Bronze Delta ──────────────────────────────────────
    if qs_records:
        qs_df = _gateway_envelope_frame(qs_records, QUERY_START_KNOWN_COLS)
        if "QueryStartTimeUTC" in qs_df.columns:
            qs_df = qs_df.withColumn(
                "QueryStartTimeUTC", F.to_timestamp(F.col("QueryStartTimeUTC"))
            )
        qs_df = parse_evaluation_context(qs_df)
        qs_df = add_partition_date(qs_df, "QueryStartTimeUTC")
        _write_bronze_delta(
            qs_df, "bronze_query_start", partition_cols=["_partition_date"]
        )

    # ── Write SystemCounter Bronze Delta ───────────────────────────────────
    if sc_records:
        sc_df = _gateway_envelope_frame(sc_records, SYSTEM_COUNTER_KNOWN_COLS)
        if "CounterTimeUTC" in sc_df.columns:
            sc_df = sc_df.withColumn(
                "CounterTimeUTC", F.to_timestamp(F.col("CounterTimeUTC"))
            )
        sc_df = add_partition_date(sc_df, "CounterTimeUTC")
        _write_bronze_delta(
            sc_df, "bronze_system_counter", partition_cols=["_partition_date"]
        )


def _write_bronze_delta(df, table_name: str, partition_cols: list):
    """Append each immutable file version exactly once in Delta.

    The file ID lives on the rows and is also the Delta transaction application
    ID. The data and transaction marker commit together; a retry after an
    interrupted multi-file batch cannot duplicate previously committed files.
    Parquet is a single-writer local compatibility path, not an atomic checkpoint.
    """
    table_path = f"{BRONZE_PATH}/{table_name}"

    def append(frame, file_id=None):
        writer = (frame.write.format(_TABLE_FORMAT).mode("append")
                  .option("mergeSchema", "true").partitionBy(*partition_cols))
        if file_id is not None and _TABLE_FORMAT == "delta":
            writer = writer.option("txnAppId", "gatewaymon:" + file_id).option("txnVersion", 0)
        writer.save(table_path)

    if "_landing_file_id" not in df.columns:
        # Internal tables (e.g. schema observations) have their own reconciliation.
        append(df)
        return
    pending = {r[0] for r in df.select("_landing_file_id").distinct().collect()}
    if not pending:
        return
    if None in pending:
        raise ValueError(f"{table_name}: source file provenance missing; refusing uncheckpointed append")
    existing = read_table_strict(spark, table_path, table_name, _TABLE_FORMAT)
    completed = set()
    if existing is not None and "_landing_file_id" in existing.columns:
        # Bound driver results by staged files, even after years of ingestion.
        matches = existing.select("_landing_file_id").where(F.col("_landing_file_id").isin(sorted(pending)))
        completed = {r[0] for r in matches.distinct().collect()}
    for file_id in sorted(pending - completed):
        append(df.filter(F.col("_landing_file_id") == file_id), file_id)
    print(f"[INFO] {table_name}: {len(pending - completed)} new file versions; {len(completed)} already ingested")


_INTERNAL_COLS = {
    "_extra_cols",
    "_source_file",
    "_log_type",
    "_gateway_host",
    "_ingested_at",
    "_cast_errors",
}


def detect_schema_drift(records: list, known_cols: dict, log_type: str) -> dict:
    """Compare the columns actually present against the expected contract.

    Pure function (no Spark, no IO) so it is directly unit-testable. Returns a
    drift record; ``severity`` is:
      ``none``     -- schema matches the contract
      ``added``    -- new columns appeared (forward-compatible; mergeSchema absorbs)
      ``missing``  -- expected columns vanished (BREAKING: downstream transforms
                      and DAX measures reference them by name)
      ``both``     -- columns both appeared and vanished, i.e. a likely rename
    """
    if not records:
        return {"severity": "none", "missing": [], "added": []}

    actual = set(records[0].keys()) - _INTERNAL_COLS
    expected = {v[0] for v in known_cols.values()}

    missing = sorted(expected - actual)
    added = sorted(actual - expected)

    if missing and added:
        severity = "both"
    elif missing:
        severity = "missing"
    elif added:
        severity = "added"
    else:
        severity = "none"

    return {
        "severity": severity,
        "missing": missing,
        "added": added,
        "expected": sorted(expected),
        "actual": sorted(actual),
        "log_type": log_type,
    }


def _emit_schema_warnings(records: list, known_cols: dict, log_type: str):
    """Detect gateway log schema drift and PERSIST it to bronze_schema_warnings.

    Roadmap T7. This previously only print()ed to notebook stdout -- which
    nobody reads -- while its own docstring claimed the warning was "captured in
    a Delta table for Activator alerting". It was not. Pain point #4 (a gateway
    upgrade silently renames or drops a log column) is exactly this signal, so
    it has to land somewhere queryable and alertable.

    Also now detects ADDED columns, not just missing ones. The previous version
    checked one direction only, so a gateway upgrade that introduced a new
    column -- the leading indicator of a schema change -- was invisible.
    """
    drift = detect_schema_drift(records, known_cols, log_type)
    if drift["severity"] == "none":
        return

    if drift["missing"]:
        print(
            f"[SCHEMA_WARN] {log_type}: expected columns not found: "
            f"{drift['missing']} -- these may have been renamed or removed in "
            f"the current gateway version. Downstream transforms and DAX "
            f"measures reference them by name."
        )
    if drift["added"]:
        print(
            f"[SCHEMA_WARN] {log_type}: new columns appeared: {drift['added']} "
            f"-- absorbed by mergeSchema, but confirm the gateway version change."
        )
    print(
        "[SCHEMA_WARN] Validate against: https://learn.microsoft.com/en-us/"
        "data-integration/gateway/service-gateway-performance"
    )

    now = datetime.now(timezone.utc)
    row = {
        "run_id": _RUN_ID,
        "detected_at_utc": now,
        "log_type": log_type,
        "severity": drift["severity"],
        "missing_columns": ",".join(drift["missing"]),
        "added_columns": ",".join(drift["added"]),
        "expected_column_count": len(drift["expected"]),
        "actual_column_count": len(drift["actual"]),
    }
    df = spark.createDataFrame([row]).withColumn(
        "_partition_date", F.to_date(F.col("detected_at_utc"))
    )
    # A persistent schema difference is one incident per distinct shape.
    # Preserve its first observation on reruns. Historic rows predate this policy.
    target = f"{BRONZE_PATH}/bronze_schema_warnings"
    keys = ["log_type", "severity", "missing_columns", "added_columns"]
    df.limit(0).write.format(_TABLE_FORMAT).mode("ignore").partitionBy("_partition_date").save(target)
    if _TABLE_FORMAT == "delta":
        match = " AND ".join(f"t.{k} <=> s.{k}" for k in keys)
        (DeltaTable.forPath(spark, target).alias("t").merge(df.alias("s"), match)
         .whenNotMatchedInsertAll().execute())
    else:
        # Single-writer path used by the local Parquet harness.
        exists = spark.read.schema(df.schema).format(_TABLE_FORMAT).load(target).filter(
            (F.col("log_type") == log_type) & (F.col("severity") == row["severity"]) &
            (F.col("missing_columns") == row["missing_columns"]) & (F.col("added_columns") == row["added_columns"]))
        if not exists.isEmpty():
            return
        _write_bronze_delta(df, "bronze_schema_warnings", ["_partition_date"])
    print(
        f"[SCHEMA_WARN] persisted to bronze_schema_warnings "
        f"(severity={drift['severity']})"
    )


def ingest_network_metrics():
    """Ingest network metrics JSON from Collect-NetworkMetrics.ps1."""
    df = _read_staged_json(f"{LANDING_PATH}/network_metrics_*.json", schema=(
        "CollectedAtUtc string, GatewayHostName string, "
        "NicMetrics array<struct<NicName:string,BytesTotalPerSec_avg:double,CurrentBandwidthBps:double,UtilizationPct:double>>, "
        "LatencyProbe struct<LatencyMs_avg:double,TargetHost:string>"))
    if df is None:
        return

    # Explode NicMetrics array into rows
    df_exploded = (
        df.select(
            "_landing_file", "_landing_file_id",
            F.col("CollectedAtUtc").cast(TimestampType()).alias("CollectedAtUTC"),
            F.col("GatewayHostName"),
            F.explode(F.col("NicMetrics")).alias("nic"),
            F.col("LatencyProbe"),
        )
        .select(
            "_landing_file", "_landing_file_id",
            "CollectedAtUTC",
            "GatewayHostName",
            F.col("nic.NicName").alias("NicName"),
            F.col("nic.BytesTotalPerSec_avg")
            .cast(DoubleType())
            .alias("BytesTotalPerSec"),
            F.col("nic.CurrentBandwidthBps")
            .cast(DoubleType())
            .alias("CurrentBandwidthBps"),
            F.col("nic.UtilizationPct").cast(DoubleType()).alias("UtilizationPct"),
            F.col("LatencyProbe.LatencyMs_avg")
            .cast(DoubleType())
            .alias("LatencyMs_PBIRelay"),
            F.col("LatencyProbe.TargetHost").alias("LatencyProbeTarget"),
        )
        .withColumn("_partition_date", F.to_date(F.col("CollectedAtUTC")))
    )
    _write_bronze_delta(
        df_exploded, "bronze_network_metrics", partition_cols=["_partition_date"]
    )


def ingest_event_log():
    """Ingest Windows Event Log JSON from Collect-EventLog.ps1."""
    df = _read_staged_json(f"{LANDING_PATH}/event_log_*.json", schema=(
        "CollectedAtUtc string, GatewayHostName string, Events array<struct<TimeCreated:string,"
        "EventId:int,EventRecordId:long,EventKey:string,LevelDisplayName:string,ProviderName:string,LogName:string,Message:string,EventSource:string>>"))
    if df is None:
        return

    df_exploded = (
        df.select(
            "_landing_file", "_landing_file_id",
            F.col("CollectedAtUtc").cast(TimestampType()).alias("_ingested_at"),
            F.col("GatewayHostName"),
            F.explode(F.col("Events")).alias("evt"),
        )
        .select(
            "_landing_file", "_landing_file_id",
            "_ingested_at",
            "GatewayHostName",
            F.col("evt.TimeCreated").cast(TimestampType()).alias("TimeCreated"),
            F.col("evt.EventId").cast("int").alias("EventId"),
            F.col("evt.EventRecordId").alias("EventRecordId"),
            F.col("evt.EventKey").alias("EventKey"),
            F.col("evt.LevelDisplayName").alias("LevelDisplayName"),
            F.col("evt.ProviderName").alias("ProviderName"),
            F.col("evt.LogName").alias("LogName"),
            F.col("evt.Message").alias("Message"),
            F.col("evt.EventSource").alias("EventSource"),
        )
        .withColumn("_partition_date", F.to_date(F.col("TimeCreated")))
    )
    _write_bronze_delta(
        df_exploded, "bronze_event_log", partition_cols=["_partition_date"]
    )


def ingest_disk_spool():
    """Ingest disk spool JSON from Collect-DiskSpool.ps1."""
    df = _read_staged_json(f"{LANDING_PATH}/disk_spool_*.json", schema=(
        "CollectedAtUtc string, GatewayHostName string, DiskInfo struct<DriveLetter:string,"
        "FreeSpaceBytes:long,TotalSpaceBytes:long,FreeSpacePct:double>, SpoolDirSizeBytes long, "
        "AlertLevel string, AlertMessage string, StreamBeforeRequestCompletes_Warning boolean"))
    if df is None:
        return

    df_clean = df.select(
        "_landing_file", "_landing_file_id",
        F.col("CollectedAtUtc").cast(TimestampType()).alias("CollectedAtUTC"),
        F.col("GatewayHostName"),
        F.col("DiskInfo.DriveLetter").alias("SpoolDriveLetter"),
        F.col("DiskInfo.FreeSpaceBytes").cast(LongType()).alias("FreeSpaceBytes"),
        F.col("DiskInfo.TotalSpaceBytes").cast(LongType()).alias("TotalSpaceBytes"),
        F.col("DiskInfo.FreeSpacePct").cast(DoubleType()).alias("FreeSpacePct"),
        F.col("SpoolDirSizeBytes").cast(LongType()).alias("SpoolDirSizeBytes"),
        F.col("AlertLevel"),
        F.col("AlertMessage"),
        F.col("StreamBeforeRequestCompletes_Warning").cast(BooleanType()),
    ).withColumn("_partition_date", F.to_date(F.col("CollectedAtUTC")))
    _write_bronze_delta(
        df_clean, "bronze_disk_spool", partition_cols=["_partition_date"]
    )


_INVENTORY_TYPES = {
    "Inventory": ("GatewayClusterId string, GatewayClusterName string, GatewayObjectId string, "
                  "GatewayNodeName string, Status string, Version string, DatasourceCount int, ClusterScope string, "
                  "LatestAvailableVersion string, VersionsBehind long, DaysUntilExpiry long, VersionVerdict string"),
    "Datasources": ("GatewayClusterId string, GatewayClusterName string, DatasourceId string, DatasourceName string, "
                    "DatasourceType string, ConnectionDetails string, Status string, LastUpdated string, StatusSource string"),
}


def _inventory_envelopes():
    files = _staged_files(f"{LANDING_PATH}/gateway_inventory_*.json")
    if not files:
        return None
    raw = _with_file_provenance(
        spark.read.option("wholetext", True).text([path for path, _ in files]), files)
    envelopes = raw.select("_landing_file", "_landing_file_id", "value",
                           F.to_timestamp(F.get_json_object("value", "$.CollectedAtUtc")).alias("CollectedAtUTC"),
                           F.get_json_object("value", "$.InventoryComplete").cast("boolean").alias("inventory_complete"),
                           F.get_json_object("value", "$.DatasourceEnumerationComplete").cast("boolean").alias("datasource_enumeration_complete"))
    for field, ddl in _INVENTORY_TYPES.items():
        value = F.trim(F.get_json_object("value", "$." + field))
        as_array = F.when(value.startswith("{"), F.concat(F.lit("["), value, F.lit("]"))).otherwise(value)
        envelopes = envelopes.withColumn(field, F.from_json(as_array, f"array<struct<{ddl}>>", {"mode": "FAILFAST"}))
        if not envelopes.where(value.isNotNull() & F.col(field).isNull()).isEmpty():
            raise ValueError(f"Invalid inventory envelope: {field} must be an object or array")
    return envelopes.drop("value")


def _inventory_rows(envelopes, field):
    key = "GatewayObjectId" if field == "Inventory" else "DatasourceId"
    rows = envelopes.select("_landing_file", "_landing_file_id", "CollectedAtUTC", F.explode(field).alias("item")).select("_landing_file", "_landing_file_id", "CollectedAtUTC", "item.*")
    if not rows.filter(F.col(key).isNull() | (F.length(F.trim(key)) == 0) | F.col("CollectedAtUTC").isNull()).isEmpty():
        raise ValueError(f"Invalid {field} record: {key} and CollectedAtUtc are required")
    return rows.withColumn("_partition_date", F.to_date("CollectedAtUTC"))


def ingest_gateway_inventory():
    envelopes = _inventory_envelopes()
    if envelopes is None:
        return
    if not envelopes.where("Inventory IS NULL OR CollectedAtUTC IS NULL").isEmpty():
        raise ValueError("Inventory envelope requires Inventory and CollectedAtUtc")
    inventory = _inventory_rows(envelopes, "Inventory")
    _inventory_rows(envelopes, "Datasources")  # validate both payload contracts before any write
    observations = envelopes.select("_landing_file", "_landing_file_id", "CollectedAtUTC",
        "inventory_complete", "datasource_enumeration_complete",
        F.when(F.coalesce("inventory_complete", F.lit(True)), F.size("Inventory")).alias("inventory_count"),
        F.when(F.col("Datasources").isNotNull() & F.coalesce("datasource_enumeration_complete", F.lit(True)),
               F.size("Datasources")).alias("datasource_count"))
    _write_bronze_delta(observations.withColumn("_partition_date", F.to_date("CollectedAtUTC")),
                        "bronze_inventory_observations", ["_partition_date"])
    _write_bronze_delta(inventory, "bronze_gateway_inventory", ["_partition_date"])


def ingest_gateway_datasources():
    envelopes = _inventory_envelopes()
    if envelopes is not None:
        if not envelopes.where("Inventory IS NULL OR CollectedAtUTC IS NULL").isEmpty():
            raise ValueError("Inventory envelope requires Inventory and CollectedAtUtc")
        _write_bronze_delta(_inventory_rows(envelopes, "Datasources"), "bronze_gateway_datasources", ["_partition_date"])


def ingest_refresh_history():
    """Ingest Power BI Service refresh history JSON from Collect-RefreshHistory.ps1.

    Produces bronze_refresh_history — the Service-side leg of the Differentiator #2
    triage join (02_silver_correlate reads exactly these columns). Without this the
    silver triage falls back to gateway-log + event-log only and cannot reconcile
    against the refresh error the operator actually sees.
    """
    df = _read_staged_json(f"{LANDING_PATH}/refresh_history_*.json", schema=(
        "CollectedAtUtc string, RefreshRecords array<struct<RequestId:string,DatasetId:string,"
        "DatasetName:string,WorkspaceId:string,RefreshType:string,Status:string,StartTime:string,"
        "EndTime:string,ServiceExceptionJson:string>>"))
    if df is None:
        return

    df_exploded = (
        df.select(
            "_landing_file", "_landing_file_id",
            F.col("CollectedAtUtc").cast(TimestampType()).alias("_ingested_at"),
            F.explode(F.col("RefreshRecords")).alias("r"),
        )
        .select(
            "_landing_file", "_landing_file_id",
            "_ingested_at",
            # RequestId: the join key back to the gateway log RequestId.
            F.col("r.RequestId").alias("RequestId"),
            F.col("r.DatasetId").alias("DatasetId"),
            F.col("r.DatasetName").alias("DatasetName"),
            F.col("r.WorkspaceId").alias("WorkspaceId"),
            F.col("r.RefreshType").alias("RefreshType"),
            F.col("r.Status").alias("Status"),
            F.col("r.StartTime").cast(TimestampType()).alias("StartTime"),
            F.col("r.EndTime").cast(TimestampType()).alias("EndTime"),
            F.col("r.ServiceExceptionJson").alias("ServiceExceptionJson"),
        )
        # Drop rows with no RequestId — they cannot join to a gateway query.
        .filter(F.col("RequestId").isNotNull())
        .withColumn("_partition_date", F.to_date(F.col("EndTime")))
    )
    _write_bronze_delta(
        df_exploded, "bronze_refresh_history", partition_cols=["_partition_date"]
    )


def ingest_mashup_processes():
    """Ingest per-process mashup telemetry (NDJSON) from Collect-MashupProcesses.ps1
    into bronze_mashup_processes -- per-container memory/CPU visibility (Pain #5).

    Unlike the other collectors, the mashup collector emits newline-delimited JSON
    (one flat record per line, no wrapper), so this reads with multiLine=False and
    does NOT explode. Column casts mirror gateway_bronze_lib.read_mashup_processes
    (the tested reference exercised by run_local_smoke STEP 6).
    """
    df = _read_staged_json(f"{LANDING_PATH}/MashupProcesses_*.json", multiline=False, schema=(
        "CollectedAtUtc string, GatewayObjectId string, HostName string, ProcessId long, "
        "ProcessName string, IsMashupContainer boolean, WorkingSetMB double, PrivateBytesMB double, "
        "CpuPercent double, ThreadCount int, HandleCount int, StartTimeUtc string, LogicalCores int"))
    if df is None:
        return

    for c, t in [
        ("ProcessId", "long"),
        ("WorkingSetMB", "double"),
        ("PrivateBytesMB", "double"),
        ("CpuPercent", "double"),
        ("ThreadCount", "int"),
        ("HandleCount", "int"),
        ("LogicalCores", "int"),
    ]:
        if c in df.columns:
            df = df.withColumn(c, F.col(c).cast(t))

    df_mashup = df.withColumn(
        "CollectedAtUTC", F.col("CollectedAtUtc").cast(TimestampType())
    ).withColumn("_partition_date", F.to_date(F.col("CollectedAtUTC")))
    _write_bronze_delta(
        df_mashup, "bronze_mashup_processes", partition_cols=["_partition_date"]
    )


# ── COLLECTOR SELF-HEALTH ────────────────────────────────────────────────────
# Roster of every collector that lands a JSON file, its landing glob, and whether
# it emits a CollectionErrors array. This is the SSOT for "which collectors are
# supposed to be running" -- a collector that stops producing files entirely is
# invisible in its own table (no rows) and can only be caught by comparing against
# an expected roster. Absence of evidence is the failure mode that matters most:
# a gateway host whose scheduled task died looks exactly like a quiet gateway.
COLLECTOR_ROSTER = [
    "Collect-GatewayLogs",
    "Collect-NetworkMetrics",
    "Collect-EventLog",
    "Collect-DiskSpool",
    "Get-GatewayInventory",
    "Collect-RefreshHistory",
    "Collect-MashupProcesses",
]


HEALTH_SCHEMA = (
    "GatewayHostName string, CollectorName string, CollectedAtUtc timestamp, "
    "Status string, ErrorCount int, CollectionErrors array<string>, RecordCount long, SchemaVersion int"
)


def collector_health_snapshot(sidecars, expected_hosts, as_of, max_age_minutes, clock_skew_minutes=2):
    """Return the latest status for each expected host and collector at a fixed instant."""
    from datetime import timedelta
    from pyspark.sql.window import Window

    if max_age_minutes < 1:
        raise ValueError("Collector freshness must be at least one minute")
    if clock_skew_minutes < 0:
        raise ValueError("Clock skew tolerance cannot be negative")
    cutoff = F.lit(as_of - timedelta(minutes=max_age_minutes))
    future = F.col("CollectedAtUtc") > F.lit(as_of + timedelta(minutes=clock_skew_minutes))
    invalid = sidecars.where(
        F.col("GatewayHostName").isNull() | (F.length(F.trim("GatewayHostName")) == 0)
        | F.col("CollectorName").isNull() | ~F.col("CollectorName").isin(COLLECTOR_ROSTER)
        | F.col("CollectedAtUtc").isNull() | F.col("ErrorCount").isNull() | (F.col("ErrorCount") < 0)
        | (F.col("RecordCount").isNotNull() & (F.col("RecordCount") < 0))
        | (F.col("ErrorCount") != F.when(F.col("CollectionErrors").isNull(), F.lit(0)).otherwise(F.size("CollectionErrors")))
        | F.col("Status").isNull() | ~F.col("Status").isin("OK", "DEGRADED")
        | F.col("SchemaVersion").isNull() | (F.col("SchemaVersion") != 1)
    )
    if not invalid.isEmpty():
        raise ValueError("Invalid collector health sidecar; required host, collector, time, status, error count or version")
    observed = sidecars.withColumn("GatewayHostName", F.lower(F.trim("GatewayHostName"))).filter(
        F.length("GatewayHostName") > 0
    )
    configured = spark.createDataFrame([(h.strip().lower(),) for h in expected_hosts if h.strip()],
                                       "GatewayHostName string")
    hosts = configured.unionByName(observed.select("GatewayHostName")).distinct()
    roster = spark.createDataFrame([(name,) for name in COLLECTOR_ROSTER], "CollectorName string")
    keys = ["GatewayHostName", "CollectorName"]
    # A simultaneous failure wins over success, regardless of file read order.
    observed = observed.withColumn("Status", F.when(
        (~future) & (F.col("Status") == "OK") & (F.col("ErrorCount") == 0), "OK"
    ).otherwise("DEGRADED"))
    observed = observed.withColumn("ClockSkewExceeded", future)
    priority = F.when((~future) & (F.col("CollectedAtUtc") >= cutoff), 2).when(future, 1).otherwise(0)
    rank = Window.partitionBy(*keys).orderBy(
        priority.desc(),
        F.col("CollectedAtUtc").desc(), F.col("Status").asc(), F.col("ErrorCount").desc_nulls_last(),
        F.to_json(F.struct("CollectionErrors", "RecordCount", "SchemaVersion")).asc()
    )
    latest = observed.withColumn("_rn", F.row_number().over(rank)).filter("_rn = 1").drop("_rn")
    cutoff = F.lit(as_of - timedelta(minutes=max_age_minutes))
    return hosts.crossJoin(roster).join(latest, keys, "left").withColumn(
        "Status", F.when(F.col("CollectedAtUtc").isNull() | (F.col("CollectedAtUtc") < cutoff),
                         "MISSING").otherwise(F.col("Status"))
    ).withColumn("CheckedAtUTC", F.lit(as_of))


def ingest_collector_health():
    try:
        sidecars = spark.read.schema(HEALTH_SCHEMA).option("multiLine", True).option(
            "mode", "FAILFAST"
        ).json(f"{LANDING_PATH}/collector_health_*.json")
    except Exception as exc:
        if classify_read_failure(exc) != "missing":
            raise
        sidecars = spark.createDataFrame([], HEALTH_SCHEMA)
    snapshot = collector_health_snapshot(
        sidecars, os.environ.get("GATEWAYMON_EXPECTED_HOSTS", "").split(","),
        datetime.now(timezone.utc), int(os.environ.get("GATEWAYMON_COLLECTOR_MAX_AGE_MINUTES", "60")),
        int(os.environ.get("GATEWAYMON_CLOCK_SKEW_MINUTES", "2"))
    )
    if snapshot.isEmpty():
        print("[WARN] No collector hosts observed or configured; coverage is unknown.")
    snapshot.write.format(_TABLE_FORMAT).mode("overwrite").option("overwriteSchema", "true").save(
        f"{BRONZE_PATH}/bronze_collector_health"
    )


# ── OPTIONAL FPM BRIDGE ───────────────────────────────────────────────────────
def ingest_fpm_bridge():
    """
    If USE_FPM_BRIDGE = True, read FPM Eventhouse tables exposed as Delta
    via Eventhouse OneLake availability and write to our bronze tables.
    Reference: https://learn.microsoft.com/en-us/fabric/real-time-intelligence/event-house-onelake-availability
    [Assumption] Eventhouse OneLake availability is enabled; Delta path is configured.
    [Unverified] FPM table schemas (GatewaysHeartbeat, GatewayReports-Raw) may differ
                 from the column names we expect. Validate in Phase 5.
    """
    if not USE_FPM_BRIDGE or not FPM_EVENTHOUSE_DELTA_PATH:
        return

    print("[INFO] FPM bridge mode: reading from Eventhouse Delta tables")
    # TODO (Phase 5): implement FPM bridge column mapping
    # Tables to bridge: GatewaysHeartbeat, GatewayReports-Raw, SystemCounters, QueryConnections
    # Map FPM column names -> our bronze schema column names
    # Key difference: FPM uses Eventhouse ingestion time column "_timestamp"; our schema uses QueryExecutionEndTimeUTC
    print(
        "[STUB] FPM bridge: column mapping not yet implemented. See phase4_architecture.md §1.2"
    )


# ── ENTRY POINT ──────────────────────────────────────────────────────────────
# Auto-runs in a Fabric notebook (where __name__ is not "__main__"). Set
# GATEWAYMON_AUTORUN=0 to suppress the auto-run when importing this module (tests).
if __name__ == "__main__" or os.environ.get("GATEWAYMON_AUTORUN", "1") != "0":
    print(
        f"=== 01_bronze_ingest.py starting at {datetime.now(timezone.utc).isoformat()} ==="
    )
    ingest_collector_health()
    ingest_gateway_logs()
    ingest_network_metrics()
    ingest_event_log()
    ingest_disk_spool()
    ingest_gateway_inventory()
    ingest_gateway_datasources()
    ingest_refresh_history()
    ingest_mashup_processes()
    if USE_FPM_BRIDGE:
        ingest_fpm_bridge()
    print("=== 01_bronze_ingest.py complete ===")
