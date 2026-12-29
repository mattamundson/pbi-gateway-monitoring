#!/usr/bin/env python3
"""
test_tenant_spark.py  |  Label: [NET-NEW]  |  Tier 2 (PySpark) test

Exercises the tenant-breadth pipeline + the U15 fan-out guardrail against a REAL
local Spark engine (not the Spark-free mock in test_tenant_extract.py):

  1. Tenant transforms feed a real Spark DataFrame + Delta write (00 -> 01a shapes).
  2. build_silver_network_correlated-style nearest-match dedup: prove a 1-query x
     many-NIC-sample window join collapses to ONE row (U15), using real Window fns.

Requires: pyspark, delta-spark, Java 17. CI requires actual Delta execution.
Run:  python starter/tests/test_tenant_spark.py
"""
import os
import sys
import tempfile

HERE = os.path.dirname(__file__)
sys.path.insert(0, os.path.join(HERE, "..", "notebooks"))

FAILS = []


def check(name, cond):
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}")
    if not cond:
        FAILS.append(name)


def main():
    try:
        from pyspark.sql import SparkSession, functions as F
        from pyspark.sql.window import Window
        import importlib.util
    except Exception as e:  # noqa: BLE001
        print(f"[FAIL] PySpark unavailable: {e}")
        return 1

    # Build the (possibly Delta-enabled) session FIRST, before importing the
    # tenant notebooks below -- both 00_tenant_extract.py and
    # 01a_tenant_silver_gold.py call `SparkSession.builder.getOrCreate()` at
    # module-import time. getOrCreate() reuses an already-active SparkContext
    # and silently ignores new static configs on it ("Using an existing Spark
    # session; only runtime SQL configurations will take effect."), so static
    # config like spark.sql.extensions / spark.sql.catalog.* MUST be set on the
    # first session created in this process, not a later one. Building ours
    # first means the notebooks' own getOrCreate() calls reuse a session that
    # already has the Delta catalog wired up correctly.
    _have_delta = False
    try:
        builder = (SparkSession.builder.master("local[2]").appName("tenant-test")
                   .config("spark.sql.shuffle.partitions", "2")
                   .config("spark.ui.enabled", "false"))
        # Delta if the JAR actually resolves; plain parquet otherwise (the write
        # path is what matters). configure_spark_with_delta_pip() is REQUIRED to
        # fetch the delta-spark JAR via spark.jars.packages -- just setting the
        # extension/catalog config strings without it leaves spark_catalog
        # pointing at a class that was never downloaded, which fails at the
        # first Delta read/write (not at session creation) with
        # ClassNotFoundException: org.apache.spark.sql.delta.catalog.DeltaCatalog.
        try:
            from delta import configure_spark_with_delta_pip
            delta_builder = (
                builder
                .config("spark.sql.extensions", "io.delta.sql.DeltaSparkSessionExtension")
                .config("spark.sql.catalog.spark_catalog",
                        "org.apache.spark.sql.delta.catalog.DeltaCatalog")
            )
            spark = configure_spark_with_delta_pip(delta_builder).getOrCreate()
            _have_delta = True
        except Exception:  # noqa: BLE001
            if os.environ.get("CI", "").lower() == "true":
                raise
            spark = builder.getOrCreate()
    except Exception as e:  # noqa: BLE001
        print(f"[FAIL] Spark session could not start: {e}")
        return 1
    spark.sparkContext.setLogLevel("ERROR")

    # Load the tenant transform module (pure-Python fns are Spark-independent, but
    # we feed their output into real Spark to prove the Delta write + dtypes).
    # Import AFTER the session above so their own getOrCreate() reuses it.
    spec = importlib.util.spec_from_file_location(
        "tsg", os.path.join(HERE, "..", "notebooks", "01a_tenant_silver_gold.py"))
    tsg = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tsg)
    spec2 = importlib.util.spec_from_file_location(
        "ext", os.path.join(HERE, "..", "notebooks", "00_tenant_extract.py"))
    ext = importlib.util.module_from_spec(spec2)
    spec2.loader.exec_module(ext)
    tmp = tempfile.mkdtemp(prefix="tenant_spark_")

    # Helpers must import without starting a Fabric pipeline against its cloud defaults.
    os.environ["GATEWAYMON_AUTORUN"] = "0"
    os.environ["GATEWAYMON_LAKEHOUSE_ROOT"] = tmp
    os.environ["GATEWAYMON_TABLE_FORMAT"] = "delta" if _have_delta else "parquet"

    # 1) Tenant transforms -> real Spark DataFrame -> Delta/Parquet write
    print("Tier 2: tenant transforms -> Spark write")
    inv = tsg.transform_inventory([ext._mock_scan_result()])
    ref = tsg.transform_refreshables(ext._mock_refreshables())
    inv_df = spark.createDataFrame(inv)
    ref_df = spark.createDataFrame(ref)
    check("gold_inventory DataFrame has rows", inv_df.count() == 4)
    check("gold_inventory has ItemKind column", "ItemKind" in inv_df.columns)
    check("refreshables duration_seconds numeric", any(
        c[0] == "duration_seconds" and c[1] in ("double", "bigint", "long")
        for c in ref_df.dtypes))
    fmt = "delta" if _have_delta else "parquet"
    inv_df.write.format(fmt).mode("overwrite").save(os.path.join(tmp, "gold_inventory"))
    check("gold write + read round-trips",
          spark.read.format(fmt).load(os.path.join(tmp, "gold_inventory")).count() == 4)

    # 2) U15 nearest-match dedup, proven in real Spark:
    #    one query (RequestId=R1) vs 3 NIC samples within window -> exactly 1 output row.
    print("Tier 2: U15 fan-out guardrail (nearest-match dedup)")
    q = spark.createDataFrame([("R1", 1000)], ["RequestId", "qe_ts"]).alias("qe")
    nic = spark.createDataFrame(
        [("R1", 995), ("R1", 1002), ("R1", 1200)], ["nRequestId", "nic_ts"]).alias("net")
    joined = (q.join(nic, F.abs(F.col("qe.qe_ts") - F.col("net.nic_ts")) <= 300, "left")
              .withColumn("_gap", F.abs(F.col("qe.qe_ts") - F.col("net.nic_ts")))
              .withColumn("_rank", F.row_number().over(
                  Window.partitionBy(F.col("qe.RequestId")).orderBy(F.col("_gap").asc_nulls_last())))
              .filter(F.col("_rank") == 1))
    out_rows = joined.count()
    nearest = joined.select("nic_ts").collect()[0][0]
    check("fan-out collapsed to 1 row (U15)", out_rows == 1)
    check("kept the NEAREST NIC sample (1002, gap 2)", nearest == 1002)

    # 3) U14 cast quarantine (needs real pyspark types) — bad numeric flagged,
    #    legitimate null NOT flagged.
    print("Tier 2: U14 cast-error quarantine")
    try:
        import importlib.util as _il
        _s = _il.spec_from_file_location("bi", os.path.join(HERE, "..", "notebooks", "01_bronze_ingest.py"))
        _bi = _il.module_from_spec(_s); _s.loader.exec_module(_bi)
        from pyspark.sql.types import DoubleType
        _dbl = DoubleType()
        _v, _ok = _bi._cast_value("N/A", _dbl)
        check("bad numeric flagged (cast_ok=False)", _v is None and _ok is False)
        _v, _ok = _bi._cast_value("3.14", _dbl)
        check("good numeric parses, not flagged", _v == 3.14 and _ok is True)
        _v, _ok = _bi._cast_value("", _dbl)
        check("empty is legitimate null, not flagged", _v is None and _ok is True)
        check("null sentinel is valid", _bi._cast_value("null", _dbl) == (None, True))
        from pyspark.sql.types import BooleanType
        for token, expected in [(" TRUE ", (True, True)), ("no", (False, True)),
                                ("unknown", (None, False)), ("", (None, True))]:
            check(f"Success token {token!r}", _bi._cast_value(token, BooleanType()) == expected)
    except Exception as e:  # noqa: BLE001
        check(f"U14 cast checks loadable ({e})", False)

    # Verify the production dimension writer against the same local storage engine.
    from datetime import datetime
    gold_spec = importlib.util.spec_from_file_location(
        "gold", os.path.join(HERE, "..", "notebooks", "03_gold_aggregate.py"))
    gold = importlib.util.module_from_spec(gold_spec)
    gold_spec.loader.exec_module(gold)
    schema = ("GatewayObjectId string, GatewayClusterId string, GatewayClusterName string, "
              "GatewayNodeName string, Version string, Status string, DatasourceCount int, CollectedAtUTC timestamp")
    start, upgrade = datetime(2026, 7, 1), datetime(2026, 7, 2)
    tables = os.path.join(tmp, "Tables")
    for version, observed_at in [("v1", start), ("v2", upgrade)]:
        incoming = spark.createDataFrame([("one", "c1", "cluster", "node", version, "Live", 1, observed_at)], schema)
        incoming.write.format(fmt).mode("append").save(os.path.join(tables, "bronze_gateway_inventory"))
        gold.build_gold_dim_gateway()
    gold.build_gold_dim_gateway()
    versions = spark.read.format(fmt).load(os.path.join(tables, "gold_dim_gateway"))
    history = [(r.Version, r.valid_from, r.valid_to, r.is_current) for r in versions.orderBy("valid_from").collect()]
    check(f"Stored {fmt} version history survives an update and replay",
          history == [("v1", start, upgrade, False), ("v2", upgrade, None, True)])

    current = spark.read.format(fmt).load(os.path.join(tables, "gold_dim_gateway_current"))
    check("Report sees one current gateway after replay", [(r.GatewayObjectId, r.Version, r.status_current)
          for r in current.collect()] == [("one", "v2", "Live")])
    from pathlib import Path
    model_dir = Path(HERE).parent / "report/Nexus_Gateway_Observatory.Dataset/definition"
    binding = (model_dir / "tables/gold_dim_gateway.tmdl").read_text()
    check("Direct Lake binds the current entity and all of its source columns",
          "entityName: gold_dim_gateway_current" in binding and all(
              line.split(": ", 1)[1] in current.columns for line in binding.splitlines() if "sourceColumn: " in line))

    # A 10:15 evaluation includes 10:03, excludes the still-open 10:15 window,
    # and absorbs a late sixth failure when the same cutoff is replayed.
    from datetime import timedelta
    origin = datetime(2026, 7, 2, 10)
    at = lambda minutes: origin + timedelta(minutes=minutes)
    qs = "GatewayObjectId string, QueryExecutionEndTimeUTC timestamp, Success boolean, QueryExecutionDuration long"
    query_path = os.path.join(tables, "silver_query_execution")
    def add_queries(rows):
        spark.createDataFrame(rows, qs).write.format(fmt).mode("append").save(query_path)
    def windows():
        return spark.read.format(fmt).load(os.path.join(tables, "gold_gateway_query_windows")).orderBy("window_start_utc").collect()
    add_queries([("one", at(3), k >= 5, 10) for k in range(20)] + [("one", at(5), True, 11), ("one", at(15), False, 12)])
    gold.build_gold_query_windows(as_of=at(15))
    check("First late-scheduled run captures the earlier failure window and exact-boundary query",
          [(r.window_start_utc, r.query_count_5min, r.error_rate_pct) for r in windows()] ==
          [(at(0), 20, 25.0), (at(5), 1, 0.0)])
    add_queries([("one", at(4), False, 10)])
    gold.build_gold_query_windows(as_of=at(15))
    gold.build_gold_query_windows(as_of=at(15))
    check("Late event corrects a closed window without duplicate windows on replay",
          [(r.query_count_5min, r.error_count_5min, r.error_rate_pct) for r in windows()] ==
          [(21, 6, 28.57), (1, 0, 0.0)])

    ms = "GatewayObjectId string, HostName string, CollectedAtUTC timestamp, WorkingSetMB double, CpuPercent double, ProcessId long, IsMashupContainer boolean"
    spark.createDataFrame([("one", "host", at(0), 7000., 3., 1, True),
                           ("one", "host", at(4), 100., 2., 2, True)], ms).write.format(fmt).save(os.path.join(tables, "bronze_mashup_processes"))
    def mashup_at(minutes):
        gold.build_gold_mashup_health(as_of=at(minutes))
        return spark.read.format(fmt).load(os.path.join(tables, "gold_mashup_health")).collect()
    check("A memory spike clears on recovery and an expired sample ages out",
          mashup_at(1)[0].runaway_container and not mashup_at(5)[0].runaway_container and mashup_at(20) == [])
    spark.stop()
    if FAILS:
        print(f"\nRESULT: {len(FAILS)} FAILED: {FAILS}")
        return 1
    print("\n================================================\nRESULT: ALL TESTS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
