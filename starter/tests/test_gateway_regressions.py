#!/usr/bin/env python3
"""Required integration regressions for replay, schema drift and query grain.

Run with a real Spark session and Delta (default), or explicitly select
Parquet for the hermetic local compatibility path. No tenant or credentials.
"""
import importlib.util
import os
from pathlib import Path
import sys
import tempfile
import unittest
from datetime import datetime, timedelta

NOTEBOOKS = Path(__file__).resolve().parent.parent / "notebooks"
sys.path.insert(0, str(NOTEBOOKS))
os.environ["GATEWAYMON_AUTORUN"] = "0"
os.environ.setdefault("PYSPARK_PYTHON", sys.executable)
os.environ.setdefault("PYSPARK_DRIVER_PYTHON", sys.executable)
FORMAT = os.environ.get("GATEWAYMON_REGRESSION_FORMAT", "delta")
if FORMAT not in {"delta", "parquet"}:
    raise ValueError("GATEWAYMON_REGRESSION_FORMAT must be delta or parquet")


def load_notebook(filename, name):
    spec = importlib.util.spec_from_file_location(name, NOTEBOOKS / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class GatewayRegressionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Unlike optional smoke tests, unavailable Spark/Delta is a failure.
        from pyspark.sql import SparkSession
        builder = (SparkSession.builder.master("local[2]")
                   .appName("gateway-regressions")
                   .config("spark.ui.enabled", "false")
                   .config("spark.sql.session.timeZone", "UTC")
                   .config("spark.sql.shuffle.partitions", "2")
                   .config("spark.databricks.delta.snapshotPartitions", "2"))
        if FORMAT == "delta":
            from delta import configure_spark_with_delta_pip
            builder = configure_spark_with_delta_pip(
                builder.config("spark.sql.extensions", "io.delta.sql.DeltaSparkSessionExtension")
                .config("spark.sql.catalog.spark_catalog", "org.apache.spark.sql.delta.catalog.DeltaCatalog"))
        cls.spark = builder.getOrCreate()
        cls.spark.sparkContext.setLogLevel("ERROR")

    @classmethod
    def tearDownClass(cls):
        cls.spark.stop()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="gwmon_regression_")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        os.environ["GATEWAYMON_LAKEHOUSE_ROOT"] = self.tmp.name
        os.environ["GATEWAYMON_TABLE_FORMAT"] = FORMAT

    def test_query_windows_replay_preserves_newer_and_reconciles_completed(self):
        gold = load_notebook("03_gold_aggregate.py", "regression_gold")
        origin = datetime(2026, 7, 2, 10)
        at = lambda minutes: origin + timedelta(minutes=minutes)
        path = str(self.root / "Tables" / "silver_query_execution")
        schema = "GatewayObjectId string, QueryExecutionEndTimeUTC timestamp, Success boolean, QueryExecutionDuration long"

        def write_queries(rows):
            self.spark.createDataFrame(rows, schema).write.format(FORMAT).mode("overwrite").save(path)

        def result():
            rows = self.spark.read.format(FORMAT).load(str(self.root / "Tables" / "gold_gateway_query_windows"))
            return [(r.window_start_utc, r.query_count_5min, r.error_count_5min, r.error_rate_pct)
                    for r in rows.orderBy("window_start_utc").collect()]

        write_queries([("gw", at(3), True, 10), ("gw", at(8), True, 11), ("gw", at(13), True, 12)])
        gold.build_gold_query_windows(as_of=at(15))
        self.assertEqual(result(), [(at(0), 1, 0, 0.0), (at(5), 1, 0, 0.0), (at(10), 1, 0, 0.0)])
        # Late failure corrects the older window; retained source no longer has
        # a query in the 10:05 window. Its completed state is reconciled away.
        # The 10:10–10:15 window is beyond the replay cutoff and must survive.
        write_queries([("gw", at(3), True, 10), ("gw", at(4), False, 10), ("gw", at(13), True, 12)])
        gold.build_gold_query_windows(as_of=at(10))
        expected = [(at(0), 2, 1, 50.0), (at(10), 1, 0, 0.0)]
        self.assertEqual(result(), expected)
        gold.build_gold_query_windows(as_of=at(10))
        self.assertEqual(result(), expected)

    def test_header_only_drift_is_recorded_once_without_bronze_rows(self):
        bronze = load_notebook("01_bronze_ingest.py", "regression_bronze")
        landing = self.root / "landing"
        landing.mkdir()
        bronze.LANDING_PATH = str(landing)
        bronze.BRONZE_PATH = str(self.root / "Tables")
        (landing / "QueryExecutionReport-empty.csv").write_text(
            "RequestId,GatewayObjectId,QueryExecutionEndTimeUTC,FutureField\n", encoding="utf-8")
        warnings = self.root / "Tables" / "bronze_schema_warnings"
        self.assertFalse(bronze.ingest_gateway_logs_via_lib(), "Header-only input has no data to ingest")
        self.assertTrue(warnings.exists(), "A changed header must be observable even with zero data rows")
        first = self.spark.read.format(FORMAT).load(str(warnings)).collect()
        self.assertEqual(len(first), 1)
        self.assertEqual(first[0].log_type, "QueryExecution")
        self.assertEqual(first[0].added_columns, "FutureField")
        self.assertIn("DataSource", first[0].missing_columns.split(","))
        self.assertFalse((self.root / "Tables" / "bronze_query_execution").exists())
        bronze.ingest_gateway_logs_via_lib()
        self.assertEqual(self.spark.read.format(FORMAT).load(str(warnings)).collect(), first)

    def write_table(self, name, rows, schema):
        self.spark.createDataFrame(rows, schema).write.format(FORMAT).mode("overwrite").save(
            str(self.root / "Tables" / name))

    def read_table(self, name):
        return self.spark.read.format(FORMAT).load(str(self.root / "Tables" / name))

    def seed_failed_queries(self):
        origin = datetime(2026, 7, 2, 10)
        rows = [("req", "track-a", "gw", "host-a", "SQL", "Refresh", origin, 10, False, "failed", 2, "art"),
                ("req", "track-b", "gw", "host-a", "SQL", "Refresh", origin + timedelta(seconds=30), 11, False, "failed", 3, "art")]
        schema = "RequestId string, QueryTrackingId string, GatewayObjectId string, _gateway_host string, DataSource string, QueryType string, QueryExecutionEndTimeUTC timestamp, QueryExecutionDuration long, Success boolean, ErrorMessage string, SpoolingTotalDataSize long, artifact_id string"
        self.write_table("silver_query_execution", rows, schema)
        return origin

    def test_network_correlation_keeps_both_tracking_ids(self):
        silver = load_notebook("02_silver_correlate.py", "regression_silver_network")
        origin = self.seed_failed_queries()
        self.write_table("bronze_network_metrics", [("host-a", origin, 1000.0, 10.0, 5.0, 10000.0)],
                         "GatewayHostName string, CollectedAtUTC timestamp, BytesTotalPerSec double, UtilizationPct double, LatencyMs_PBIRelay double, CurrentBandwidthBps double")
        silver.build_silver_network_correlated()
        result = self.read_table("silver_network_correlated")
        self.assertEqual(result.count(), 2, "A shared RequestId must not collapse two query executions")
        self.assertEqual({r.QueryTrackingId for r in result.collect()}, {"track-a", "track-b"})

    def test_triage_keeps_both_tracking_ids_and_matches_same_host(self):
        silver = load_notebook("02_silver_correlate.py", "regression_silver_triage")
        origin = self.seed_failed_queries()
        refresh = ("req", "dataset", "workspace", "Failed", origin - timedelta(seconds=10), origin, "{}")
        # Collector replay can repeat the same refresh record. It must not
        # multiply the two failed executions. An exact-time event on a foreign
        # host cannot be evidence of either gateway's failure.
        self.write_table("bronze_refresh_history", [refresh, refresh],
                         "RequestId string, DatasetId string, WorkspaceId string, Status string, StartTime timestamp, EndTime timestamp, ServiceExceptionJson string")
        self.write_table("bronze_event_log", [(origin, 101, "Error", "foreign", "host-b", "Application"),
                         (origin + timedelta(seconds=15), 202, "Error", "local", "host-a", "Application")],
                         "TimeCreated timestamp, EventId int, LevelDisplayName string, Message string, GatewayHostName string, EventSource string")
        silver.build_silver_triage()
        result = self.read_table("silver_triage")
        self.assertEqual(result.count(), 2, "Exactly one triage row per failed execution")
        self.assertEqual({(r.QueryTrackingId, r.EventId) for r in result.collect()},
                         {("track-a", 202), ("track-b", 202)})


if __name__ == "__main__":
    unittest.main(verbosity=2)
