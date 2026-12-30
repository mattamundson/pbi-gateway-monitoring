# =============================================================================
# gateway_bronze_lib.py  |  Label: [NET-NEW]
#
# Shared bronze-ingest logic used by BOTH the Fabric notebook (01_bronze_ingest.py)
# and the PySpark test (tests/test_parser_spark.py). Single source of truth --
# fixes the earlier "keep parser copies in sync manually" weakness.
#
# PRIMARY PATH: native Spark distributed CSV reader (spark.read.csv) in PERMISSIVE
# mode. This is RFC-4180-correct (handles commas/quotes/multiline natively),
# distributed (parses on executors, not the driver), and schema-adaptive:
#   - unknown/new columns flow through (mergeSchema on write) -> survives pain #4,
#     but are first run through _sanitize_columns() so a new unit-suffixed header
#     (e.g. NewMetric(ms)) can't break the Delta write with InvalidColumnName --
#     a live-tenant-confirmed failure mode (2026-07-01, LIVE-TENANT-FINDINGS.md)
#   - malformed rows captured in _corrupt_record instead of failing the job
#
# The driver-side Python parser (parse_csv_rows) is retained as a documented
# FALLBACK for non-standard dialects and as the portable (Spark-free) test target.
#
# Column names sourced from MS Learn (authoritative):
#   https://learn.microsoft.com/en-us/data-integration/gateway/service-gateway-performance
# =============================================================================
import base64
import binascii
import csv
import io
import re

# The Spark functions below need pyspark; the pure-Python helpers (parse_csv_rows,
# normalize_eval_context_py, cast_error_columns) do NOT. Guard the import so this
# module stays importable — and therefore the single source of truth for the
# Spark-free unit tests — on a host without pyspark installed. The Spark functions
# raise clearly if called without pyspark; they are simply never called Spark-free.
try:
    from pyspark.sql import functions as F
    from pyspark.sql.types import StringType
except ImportError:  # Spark-free host (e.g. the portable test runner / CI Tier 1)
    F = None
    StringType = None

# ---- canonical CSV-header -> normalized Delta column name --------------------
QUERY_EXECUTION_RENAME = {
    "QueryExecutionDuration(ms)": "QueryExecutionDuration",
    "DataProcessingDuration(ms)": "DataProcessingDuration",
    "SpoolingDiskWritingDuration(ms)": "SpoolingDiskWritingDuration",
    "SpoolingDiskReadingDuration(ms)": "SpoolingDiskReadingDuration",
    "SpoolingTotalDataSize(bytes)": "SpoolingTotalDataSize",
    "DataReadingAndSerializationDuration(ms)": "DataReadingAndSerializationDuration",
    "DiskRead(byte/sec)": "DiskRead",
    "DiskWrite(byte/sec)": "DiskWrite",
}

QE_NUMERIC_LONG = [
    "QueryExecutionDuration",
    "DataProcessingDuration",
    "SpoolingDiskWritingDuration",
    "SpoolingDiskReadingDuration",
    "SpoolingTotalDataSize",
    "DataReadingAndSerializationDuration",
]
QE_NUMERIC_DOUBLE = ["DiskRead", "DiskWrite"]
QE_TIMESTAMPS = ["QueryExecutionEndTimeUTC", "DataProcessingEndTimeUTC"]


# ---- column-name sanitizer (pain #4 live-tenant fix, 2026-07-01) -------------
# Delta / Parquet (and Fabric's schema inference) reject these characters in a
# column identifier: space , ; { } ( ) newline tab = and '/'. Gateway exports use
# unit suffixes like "(ms)", "(bytes)", "(byte/sec)" that hit exactly this. Known
# columns are normalized by QUERY_EXECUTION_RENAME; UNKNOWN/new columns (the pain
# #4 gateway-upgrade case) are not, so without this a new "SomeMetric(ms)" header
# would break the bronze write with InvalidColumnName. See LIVE-TENANT-FINDINGS.md.
_ILLEGAL_COL_CHARS = re.compile(r"[ ,;{}()\n\t=/]+")


def _safe_col_name(name):
    """Pure-Python (Spark-free, unit-testable) column-name sanitizer.

    Collapses each run of Delta/Parquet-illegal characters to a single '_' and
    trims leading/trailing '_'. Info-preserving and collision-avoiding:
    'QueryExecutionDuration(ms)' -> 'QueryExecutionDuration_ms',
    'DiskRead(byte/sec)' -> 'DiskRead_byte_sec'. A name with no illegal chars is
    returned unchanged. If sanitizing would empty the name, the original is kept.
    """
    safe = _ILLEGAL_COL_CHARS.sub("_", name).strip("_")
    return safe if safe else name


def _sanitize_columns(df):
    """Rename any DataFrame column whose name contains Delta/Parquet-illegal
    characters to its `_safe_col_name`. No-op for already-safe names. Collisions
    (two raw names sanitizing to the same safe name) are disambiguated with a
    numeric suffix so no column is silently dropped."""
    used = set(df.columns)
    for c in list(df.columns):
        safe = _safe_col_name(c)
        if safe == c:
            continue
        if safe in used and safe != c:
            i = 2
            while f"{safe}_{i}" in used:
                i += 1
            safe = f"{safe}_{i}"
        df = df.withColumnRenamed(c, safe)
        used.discard(c)
        used.add(safe)
    return df


def read_gateway_csv(spark, path, rename_map=None):
    """
    PRIMARY PATH — native distributed Spark CSV read.

    - header=True: column-NAME based (positional drift immune -> pain #4)
    - mode=PERMISSIVE + columnNameOfCorruptRecord: malformed rows captured,
      never fail the job
    - multiLine + escape='"': RFC-4180 quoted commas / embedded quotes handled
    - inferSchema=False: read as strings, cast explicitly downstream (safe)
    - _sanitize_columns: after known-column renames, scrub any remaining
      illegal-char headers (unknown unit-suffixed columns) so the Delta write
      never fails with InvalidColumnName (pain #4 live-tenant fix).
    """
    df = (
        spark.read.option("header", True)
        .option("inferSchema", False)
        .option("multiLine", True)
        .option("quote", '"')
        .option("escape", '"')
        .option("mode", "PERMISSIVE")
        .option("columnNameOfCorruptRecord", "_corrupt_record")
        .csv(path)
    )
    if rename_map:
        for src, dst in rename_map.items():
            if src in df.columns:
                df = df.withColumnRenamed(src, dst)
    # Scrub any remaining illegal-character headers (unknown/new columns).
    df = _sanitize_columns(df)
    return df


def cast_query_execution(df):
    """Keep malformed values as flagged nulls, including under ANSI mode."""
    err_cols = []
    targets = ([(c, "bigint") for c in QE_NUMERIC_LONG]
               + [(c, "double") for c in QE_NUMERIC_DOUBLE]
               + [(c, "timestamp") for c in QE_TIMESTAMPS])
    # Only the fixed schema allowlist above supplies SQL identifiers and types.
    for c, target in targets:
        if c not in df.columns:
            continue
        raw = F.trim(F.col(c).cast("string"))
        parsed = F.expr(f"try_cast(`{c}` AS {target})")
        marker = f"_casterr_{c}"
        df = df.withColumn(marker, F.when((raw != "") & parsed.isNull(), F.lit(c)))
        df = df.withColumn(c, parsed)
        err_cols.append(marker)
    if "Success" in df.columns:
        token = F.lower(F.trim(F.col("Success").cast("string")))
        yes, no = token.isin("true", "1", "yes"), token.isin("false", "0", "no")
        invalid = token.isNotNull() & ~token.isin("", "none", "null", "nan") & ~yes & ~no
        df = df.withColumn("_casterr_Success", F.when(invalid, F.lit("Success")))
        err_cols.append("_casterr_Success")
        df = df.withColumn("Success", F.when(yes, True).when(no, False))
    # Fold the per-column markers into one array<string>, dropping the null (no-error) slots.
    if err_cols:
        arr = F.array(*[F.col(x) for x in err_cols])
        df = df.withColumn("_cast_errors", F.filter(arr, lambda x: x.isNotNull()))
        df = df.drop(*err_cols)
    else:
        df = df.withColumn("_cast_errors", F.array().cast("array<string>"))
    return df


# ---- Portable (Spark-free) mirror of the cast-error detection (U14) ----------
def _cast_present(v):
    return v is not None and str(v).strip() != ""


def _parses_long(v):
    try:
        return -(2**63) <= int(str(v).strip()) < 2**63
    except (ValueError, TypeError):
        return False


def _parses_double(v):
    try:
        float(str(v).strip())
        return True
    except (ValueError, TypeError):
        return False


def cast_error_columns(row, long_cols=None, double_cols=None):
    """Spark-free mirror of the numeric cast in `cast_query_execution`.

    Returns the list of column names whose raw value is present (non-empty) but
    would NOT parse to its target numeric type — i.e. a silent cast-to-null that
    should be surfaced (U14) rather than masked. Used by the Spark-free regression
    test so the detection rule is verifiable without a Spark session.
    """
    long_cols = QE_NUMERIC_LONG if long_cols is None else long_cols
    double_cols = QE_NUMERIC_DOUBLE if double_cols is None else double_cols
    errs = []
    for c in long_cols:
        if _cast_present(row.get(c)) and not _parses_long(row.get(c)):
            errs.append(c)
    for c in double_cols:
        if _cast_present(row.get(c)) and not _parses_double(row.get(c)):
            errs.append(c)
    return errs


# ---- EvaluationContext normalizer (direct-JSON OR base64) --------------------
# Implemented with NATIVE Spark SQL functions only (no Python UDF): faster (runs
# in the JVM, not a Python worker) and avoids UDF serialization pitfalls. We trim,
# detect direct JSON by a leading '{', else base64-decode via unbase64/decode,
# then extract artifact fields with get_json_object.
def add_artifact_identity(df, ctx_col="EvaluationContext"):
    """Extract datasetId/kind from EvaluationContext (handles both encodings), UDF-free."""
    if ctx_col not in df.columns:
        return df
    trimmed = F.trim(F.col(ctx_col))
    # base64 -> utf8 string (invalid base64 yields garbage, guarded by the '{' check below)
    valid = trimmed.rlike(r"^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$")
    decoded_b64 = F.when(valid, F.decode(F.unbase64(trimmed), "UTF-8"))
    normalized = (
        F.when(trimmed.isNull() | (trimmed == ""), F.lit(None).cast(StringType()))
        .when(trimmed.startswith("{"), trimmed)  # already JSON
        .when(F.trim(decoded_b64).startswith("{"), decoded_b64)  # base64 JSON
        .otherwise(F.lit(None).cast(StringType()))  # unknown -> null
    )
    df = df.withColumn("_eval_context_json", normalized)
    df = df.withColumn(
        "artifact_id", F.get_json_object("_eval_context_json", "$.artifactId")
    ).withColumn(
        "artifact_kind", F.get_json_object("_eval_context_json", "$.artifactKind")
    )
    return df


# ---- Portable (Spark-free) EvaluationContext normalizer ----------------------
# Retained for the Spark-free portable test and non-Spark callers. Mirrors the
# native-SQL logic above.
def normalize_eval_context_py(raw):
    if raw is None:
        return None
    s = raw.strip()
    if not s:
        return None
    if s.startswith("{"):
        return s
    try:
        decoded = base64.b64decode(s, validate=True).decode("utf-8", "strict")
        if decoded.strip().startswith("{"):
            return decoded
    except (binascii.Error, ValueError, UnicodeDecodeError):
        pass
    return s


# ---- FALLBACK: driver-side Python parser (portable / non-standard dialects) --
def parse_csv_rows(raw_csv, known_cols):
    """
    Spark-free RFC-4180 parser. Column-name based; unknown -> _extra_cols.
    Retained as (a) the portable test target and (b) a fallback for dialects the
    Spark reader mishandles. NOT the primary production path.
    """
    rows = csv.reader(io.StringIO(raw_csv.lstrip("\ufeff")), strict=True)
    headers = [h.strip() for h in next(rows, [])]
    if len(headers) != len(set(headers)):
        raise ValueError("Duplicate CSV header")
    out = []
    for values in rows:
        if not values or (len(values) == 1 and not values[0].strip()):
            continue
        rec, extra = {}, {}
        for i, val in enumerate(values):
            if i >= len(headers):
                extra[f"_overflow_{i}"] = val
                continue
            h = headers[i]
            (rec if h in known_cols else extra)[h] = val
        for h in known_cols:
            rec.setdefault(h, None)
        rec["_extra_cols"] = extra
        out.append(rec)
    return out


def _cast_value(val, col_type):
    """Return (value, valid). Preserve 64-bit IDs and flag invalid casts."""
    from decimal import Decimal, InvalidOperation
    import math
    if val is None or val.strip().lower() in ("", "null", "nan", "none"):
        return None, True
    val = val.strip()
    kind = type(col_type).__name__
    try:
        if kind == "LongType":
            n = Decimal(val)
            if not n.is_finite() or not -(2**63) <= n < 2**63 or n != n.to_integral_value():
                return None, False
            return int(n), True
        if kind == "DoubleType":
            n = float(val)
            return (n, True) if math.isfinite(n) else (None, False)
        if kind == "BooleanType":
            token = val.lower()
            if token in ("true", "1", "yes", "false", "0", "no"):
                return token in ("true", "1", "yes"), True
            return None, False
        return val, True
    except (ValueError, OverflowError, InvalidOperation):
        return None, False


def parse_envelope_csv(raw_csv, known_cols, source_file, log_type, host, collected_at):
    """Apply the Spark schema to the same RFC-4180 records used by portable tests."""
    records = []
    for raw in parse_csv_rows(raw_csv, known_cols):
        row = {"_source_file": source_file, "_log_type": log_type, "_gateway_host": host,
               "_ingested_at": collected_at, "_extra_cols": raw["_extra_cols"], "_cast_errors": []}
        for header, (name, dtype) in known_cols.items():
            row[name], ok = _cast_value(raw[header], dtype)
            if not ok:
                row["_cast_errors"].append({"column": name, "raw_value": raw[header],
                                            "target_type": type(dtype).__name__})
        records.append(row)
    return records


# ---- Mashup process telemetry (PAIN #5) --------------------------------------
# Reads newline-delimited JSON emitted by collectors/Collect-MashupProcesses.ps1
# and aggregates per-process memory/CPU so operators can see WHICH mashup
# container is bloating — the visibility no existing tool provides. [NET-NEW]
def read_mashup_processes(spark, path):
    """Read NDJSON mashup-process samples into a typed DataFrame."""
    return type_mashup_processes(spark.read.option("multiLine", False).json(path))


def type_mashup_processes(df):
    """Apply the same casts to direct reads and provenance-bearing staged reads."""
    for c, t in [
        ("WorkingSetMB", "double"),
        ("PrivateBytesMB", "double"),
        ("CpuPercent", "double"),
        ("ThreadCount", "int"),
        ("HandleCount", "int"),
        ("ProcessId", "long"),
        ("LogicalCores", "int"),
    ]:
        if c in df.columns:
            df = df.withColumn(c, F.col(c).cast(t))
    if "CollectedAtUtc" in df.columns:
        df = df.withColumn("CollectedAtUtc", F.to_timestamp("CollectedAtUtc"))
    return df


# =============================================================================
# Medallion table IO -- roadmap T8
#
# WHY THIS EXISTS
# ---------------
# 02_silver_correlate.read_bronze() and 03_gold_aggregate.read_silver() both
# wrapped EVERY table read in:
#
#     except Exception as e:
#         print(f"[WARN] Could not read {table_name}: {e}")
#         return None
#
# That is the largest silent-failure blast radius in the codebase: every
# build_silver_* and build_gold_* function reads through those helpers, so a
# Delta corruption, a credential expiry, or an ABFS permission denial was
# indistinguishable from "this table doesn't exist yet on a first run." Both
# printed a [WARN] to notebook stdout that nobody reads, returned None, and the
# caller silently dropped that entire data source from the medallion. The gold
# tables would publish looking healthy, just quietly missing a signal.
#
# Only ONE of those cases is benign. This classifier separates them.
# =============================================================================

# Substrings that indicate a genuinely absent table (benign on a first run).
# Kept deliberately narrow -- anything not matched here is treated as a real
# failure and re-raised. Fail-closed: we would rather halt on an unfamiliar
# error than silently drop a data source.
_MISSING_TABLE_MARKERS = (
    "path does not exist",
    "path_not_found",
    "table or view not found",
    "table_or_view_not_found",
)

# Substrings that positively identify a NON-benign failure, even if the message
# happens to also contain a missing-table marker. Checked first.
_HARD_FAILURE_MARKERS = (
    "accessdenied",
    "access denied",
    "permission denied",
    "unauthorized",
    "403",
    "authentication",
    "credential",
    "invalid_token",
    "operation timed out",
    "checksum",
    "corrupt",
)


class TableReadError(RuntimeError):
    """A medallion table exists but could not be read.

    Raised instead of returning None so a permissions failure, an expired
    credential, or a corrupt Delta log halts the pipeline loudly rather than
    silently publishing a gold table with a missing input.
    """


def classify_read_failure(exc: Exception) -> str:
    """Return 'missing' if the exception means the table is not there yet,
    otherwise 'error'. Unknown exceptions classify as 'error' (fail-closed)."""
    msg = f"{type(exc).__name__}: {exc}".lower()
    for marker in _HARD_FAILURE_MARKERS:
        if marker in msg:
            return "error"
    for marker in _MISSING_TABLE_MARKERS:
        if marker in msg:
            return "missing"
    return "error"


def read_table_strict(spark, path: str, table_name: str, fmt: str = "delta"):
    """Read a medallion table.

    Returns None ONLY when the table genuinely does not exist yet -- the one
    benign case, normal on a first run before an upstream layer has written.

    Raises TableReadError for every other failure (permissions, expired
    credential, corrupt Delta log, unreadable schema), because those mean the
    data source exists but we cannot see it, and continuing would publish a
    silently incomplete result.
    """
    try:
        return spark.read.format(fmt).load(path)
    except Exception as exc:  # noqa: BLE001 -- classified immediately below
        kind = classify_read_failure(exc)
        if kind == "missing":
            print(
                f"[INFO] {table_name} does not exist yet at {path} "
                f"(normal before its upstream layer has run) -- skipping."
            )
            return None
        raise TableReadError(
            f"{table_name} exists but could not be read from {path}. "
            f"This is NOT a missing-table condition and must not be treated as "
            f"one -- continuing would publish a result silently missing this "
            f"input. Original error: {type(exc).__name__}: {exc}"
        ) from exc


def write_registered_delta_snapshot(spark, df, table_name):
    """Create a registered Delta table, or transactionally replace its snapshot.

    Resolve the existing Delta location rather than dropping/recreating the
    table. OSS Delta's V2 catalog can reject saveAsTable(mode='overwrite') as
    unsupported truncate; the Delta path writer preserves table registration.
    """
    from delta.tables import DeltaTable

    if not spark.catalog.tableExists(table_name):
        df.write.format("delta").mode("errorifexists").saveAsTable(table_name)
        return
    location = DeltaTable.forName(spark, table_name).detail().select("location").first()[0]
    df.write.format("delta").mode("overwrite").option("overwriteSchema", "true").save(location)
    spark.catalog.refreshTable(table_name)


def gold_mashup_health(df, runaway_working_set_mb=6000.0):
    """Per-gateway mashup rollup: peak/avg working set, container count, and a
    runaway flag when any container's working set exceeds the threshold."""
    agg = (
        df.groupBy("GatewayObjectId", "HostName")
        .agg(
            F.max("WorkingSetMB").alias("peak_working_set_mb"),
            F.avg("WorkingSetMB").alias("avg_working_set_mb"),
            F.max("CpuPercent").alias("peak_cpu_pct"),
            F.countDistinct("ProcessId").alias("distinct_processes"),
            F.sum(F.when(F.col("IsMashupContainer") == True, 1).otherwise(0)).alias(
                "mashup_samples"
            ),
        )
        .withColumn(
            "runaway_container",
            F.col("peak_working_set_mb") > F.lit(runaway_working_set_mb),
        )
    )
    return agg


# Authoritative JSON handoff contract. Exported to schemas/bronze_contract.json.
ENVELOPES = {
    "gateway_logs": ["SourceFileName", "LogType", "GatewayHostName", "RawCsvContent"],
    "network_metrics": ["GatewayHostName", "NicMetrics"],
    "event_log": ["GatewayHostName", "Events"],
    "disk_spool": ["GatewayHostName", "DiskInfo"],
    "gateway_inventory": ["Inventory"],
    "refresh_history": ["RefreshRecords"],
    "MashupProcesses": ["HostName", "ProcessId"],
    "collector_health": ["CollectorName", "GatewayHostName", "Status"],
}
REQUIRED_HEADERS = {
    "QueryExecution": ["RequestId", "QueryTrackingId", "QueryExecutionEndTimeUTC"],
    "QueryStart": ["RequestId", "QueryTrackingId", "QueryStartTimeUTC"],
    "SystemCounter": ["GatewayObjectId", "CounterTimeUTC"],
    "QueryAggregation": [],  # Preserved for audit, no aggregate table yet.
}


def validate_envelope(kind, row):
    if kind not in ENVELOPES or not isinstance(row, dict):
        raise ValueError("unknown envelope")
    for field in ["CollectedAtUtc", *ENVELOPES[kind]]:
        if field not in row or (field != "DiskInfo" and row[field] in (None, "")):
            raise ValueError(f"missing {kind}.{field}")
    for field in ("NicMetrics", "Events", "RefreshRecords"):
        if field in ENVELOPES[kind] and not isinstance(row[field], list):
            raise ValueError(f"expected array {field}")
    if kind == "gateway_logs":
        report = row["LogType"]
        if report not in REQUIRED_HEADERS or not isinstance(row["RawCsvContent"], str):
            raise ValueError("unsupported gateway report")
        reader = csv.reader(io.StringIO(row["RawCsvContent"].lstrip("\ufeff")), strict=True)
        header = [c.strip() for c in next(reader, [])]
        if not header or len(set(header)) != len(header) or set(REQUIRED_HEADERS[report]) - set(header):
            raise ValueError(f"invalid {report} header")


from contextlib import contextmanager


@contextmanager
def pipeline_run(spark, layer, fmt, run_id=None):
    """Optional, append-only execution telemetry. Never include exception text."""
    from datetime import datetime, timezone
    import os
    import uuid

    path = os.environ.get("GATEWAYMON_RUN_LOG")
    if not path:
        yield
        return
    run_id = run_id or os.environ.get("GATEWAYMON_RUN_ID") or str(uuid.uuid4())
    started = datetime.now(timezone.utc)

    def append(status):
        ended = None if status == "running" else datetime.now(timezone.utc)
        row = (run_id, layer, status, started, ended)
        frame = spark.createDataFrame([row],
            "run_id string, layer string, status string, started_at timestamp, ended_at timestamp")
        frame.write.format(fmt).mode("append").save(path)

    append("running")
    try:
        yield
    except BaseException:
        try:
            append("failed")
        except Exception:
            print("[ERROR] Could not record the failed run")
        raise
    else:
        append("success")


def heartbeat_snapshot(run_log):
    """Export only successful layer times, in UTC epoch seconds, for a separate observer."""
    from pyspark.sql import functions as F
    rows = (run_log.where((F.col("status") == "success") & F.col("ended_at").isNotNull())
            .where(F.col("layer").isin("bronze", "silver", "gold"))
            .groupBy("layer").agg(F.max("ended_at").cast("long").alias("last_success")))
    return {"version": 1, "success": {r.layer: r.last_success for r in rows.collect()}}
