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

    def test_triage_clears_snapshot_when_all_queries_recover(self):
        silver = load_notebook("02_silver_correlate.py", "regression_triage_empty")
        self.seed_failed_queries()
        silver.build_silver_triage()
        self.assertEqual(self.read_table("silver_triage").count(), 2)
        from pyspark.sql import functions as F
        recovered = self.read_table("silver_query_execution").withColumn("Success", F.lit(True)).localCheckpoint(eager=True)
        recovered.write.format(FORMAT).mode("overwrite").save(str(self.root / "Tables/silver_query_execution"))
        silver.build_silver_triage()
        self.assertEqual(self.read_table("silver_triage").count(), 0)
        self.assertIn("EventId", self.read_table("silver_triage").columns)

    def test_gateway_health_excludes_future_and_keeps_never_live(self):
        gold = load_notebook("03_gold_aggregate.py", "regression_health")
        at = datetime(2026, 7, 2, 10)
        self.write_table("bronze_gateway_inventory", [
            ("gw", "old", "host", "Live", "1", at),
            ("gw", "new", "host", "Offline", "2", at + timedelta(minutes=4)),
            ("gw", "future", "host", "Live", "3", at + timedelta(minutes=20)),
            ("never", "new", "never", "Offline", "1", at + timedelta(minutes=1)),
        ], "GatewayObjectId string, GatewayClusterName string, GatewayNodeName string, Status string, Version string, CollectedAtUTC timestamp")
        gold.build_gold_gateway_health(as_of=at + timedelta(minutes=5))
        rows = {r.GatewayObjectId:r for r in self.read_table("gold_gateway_health").collect()}
        self.assertEqual(set(rows), {"gw", "never"})
        self.assertEqual((rows["gw"].status_current, rows["gw"].Version, rows["gw"].GatewayClusterName), ("Offline","2","new"))
        self.assertEqual(rows["gw"].heartbeat_age_minutes, 5.0)
        self.assertIsNone(rows["never"].last_heartbeat_utc)
        self.assertIsNone(rows["never"].heartbeat_age_minutes)

    def test_raw_csv_replay_does_not_duplicate_file(self):
        bronze = load_notebook("01_bronze_ingest.py", "regression_bronze_replay")
        landing = self.root / "landing"
        landing.mkdir()
        bronze.LANDING_PATH = str(landing)
        bronze.BRONZE_PATH = str(self.root / "Tables")
        header = "RequestId,QueryTrackingId,GatewayObjectId,QueryExecutionEndTimeUTC,QueryExecutionDuration,Success\n"
        (landing / "QueryExecutionReport-one.csv").write_text(header + "r1,t1,gw,2026-07-02T10:00:00,10,true\n" * 2)
        bronze.ingest_gateway_logs_via_lib()
        bronze.ingest_gateway_logs_via_lib()
        # Replaying a file is not a reason to erase identical rows INSIDE it.
        self.assertEqual(self.read_table("bronze_query_execution").count(), 2)
        (landing / "QueryExecutionReport-two.csv").write_text(header + "r2,t2,gw,2026-07-02T10:01:00,20,true\n")
        bronze.ingest_gateway_logs_via_lib()
        self.assertEqual(self.read_table("bronze_query_execution").count(), 3)

    def test_json_collector_replay_does_not_duplicate_samples(self):
        import json
        bronze = load_notebook("01_bronze_ingest.py", "regression_json_replay")
        landing = self.root / "landing"
        landing.mkdir()
        bronze.LANDING_PATH = str(landing)
        bronze.BRONZE_PATH = str(self.root / "Tables")
        payload = {"CollectedAtUtc":"2026-07-02T10:00:00Z", "GatewayHostName":"host",
                   "NicMetrics":[{"NicName":"nic", "BytesTotalPerSec_avg":50, "CurrentBandwidthBps":1000, "UtilizationPct":5}],
                   "LatencyProbe":{"LatencyMs_avg":10, "TargetHost":"synthetic"}}
        (landing / "network_metrics_one.json").write_text(json.dumps(payload))
        bronze.ingest_network_metrics()
        bronze.ingest_network_metrics()
        self.assertEqual(self.read_table("bronze_network_metrics").count(), 1)
        rows = self.read_table("bronze_network_metrics").collect()
        self.assertEqual(rows[0].GatewayHostName, "host")
        self.assertTrue(rows[0]._landing_file_id)

    def test_query_start_join_matches_tracking_id(self):
        silver = load_notebook("02_silver_correlate.py", "regression_qs_grain")
        at = self.seed_failed_queries()
        self.read_table("silver_query_execution").drop("artifact_id").write.format(FORMAT).save(
            str(self.root / "Tables/bronze_query_execution"))
        self.write_table("bronze_query_start", [
            ("req","track-a",at,"{}", "artifact-a","SemanticModel"),
            ("req","track-b",at,"{}", "artifact-b","SemanticModel"),
        ], "RequestId string, QueryTrackingId string, QueryStartTimeUTC timestamp, EvaluationContext string, artifact_id string, artifact_type string")
        silver.build_silver_query_execution()
        self.assertEqual({(r.QueryTrackingId,r.artifact_id) for r in self.read_table("silver_query_execution").collect()},
                         {("track-a","artifact-a"),("track-b","artifact-b")})

    def test_raw_query_start_uses_silver_artifact_contract(self):
        import csv
        bronze = load_notebook("01_bronze_ingest.py", "regression_qs_contract")
        landing = self.root / "landing"
        landing.mkdir()
        bronze.LANDING_PATH = str(landing)
        bronze.BRONZE_PATH = str(self.root / "Tables")
        with (landing / "QueryStartReport-one.csv").open("w") as f:
            writer = csv.writer(f)
            writer.writerow(["RequestId", "QueryTrackingId", "GatewayObjectId", "QueryStartTimeUTC", "EvaluationContext"])
            writer.writerow(["r","t","gw","2026-07-02T10:00:00",'{"artifactId":"a","artifactKind":"SemanticModel"}'])
        bronze.ingest_gateway_logs_via_lib()
        rows = self.read_table("bronze_query_start").collect()
        self.assertEqual((rows[0].artifact_id, rows[0].asDict().get("artifact_type")), ("a","SemanticModel"))

    def test_collector_envelope_preserves_host_and_nullable_schema(self):
        import json
        bronze = load_notebook("01_bronze_ingest.py", "regression_gateway_envelope")
        landing = self.root / "landing"
        landing.mkdir()
        bronze.LANDING_PATH = str(landing)
        bronze.BRONZE_PATH = str(self.root / "Tables")
        payload = {"SourceFileName":"log.csv", "LogType":"QueryExecution", "GatewayHostName":"host-a",
                   "CollectedAtUtc":"2026-07-02T10:02:00Z",
                   "RawCsvContent":"RequestId,QueryTrackingId,GatewayObjectId,QueryExecutionEndTimeUTC,QueryExecutionDuration(ms),Success\nr,t,gw,2026-07-02T10:00:00,10,true\n"}
        (landing / "gateway_logs_one.json").write_text(json.dumps([payload]))
        bronze.ingest_gateway_logs()
        bronze.ingest_gateway_logs()
        rows = self.read_table("bronze_query_execution").collect()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]._gateway_host, rows[0].QueryExecutionDuration, rows[0].Success), ("host-a",10,True))
        self.assertIsNone(rows[0].ErrorMessage)
        self.assertEqual(rows[0]._cast_errors, [])

    def test_gateway_health_uses_latest_eligible_spool_observation(self):
        gold = load_notebook("03_gold_aggregate.py", "regression_spool_asof")
        at = datetime(2026, 7, 2, 10)
        self.write_table("bronze_gateway_inventory", [("gw","cluster","host","Live","1",at), ("future-only","cluster","future-host","Live","1",at)],
                         "GatewayObjectId string, GatewayClusterName string, GatewayNodeName string, Status string, Version string, CollectedAtUTC timestamp")
        self.write_table("bronze_disk_spool", [
            ("host", 8.0, 1000, "WARN", False, at + timedelta(minutes=4)),
            ("host", 50.0, 200, "OK", False, at),
            ("host", 70.0, 100, "OK", False, at + timedelta(minutes=10)),
            ("future-host", 77.0, 100, "OK", False, at + timedelta(minutes=10)),
        ], "GatewayHostName string, FreeSpacePct double, SpoolDirSizeBytes long, AlertLevel string, StreamBeforeRequestCompletes_Warning boolean, CollectedAtUTC timestamp")
        gold.build_gold_gateway_health(as_of=at + timedelta(minutes=5))
        rows = {r.GatewayObjectId:r for r in self.read_table("gold_gateway_health").collect()}
        self.assertEqual(rows["gw"].spool_free_pct, 8.0)
        self.assertIsNone(rows["future-only"].spool_free_pct)


if __name__ == "__main__":
    unittest.main(verbosity=2)
