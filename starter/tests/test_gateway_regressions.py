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
from unittest.mock import patch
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

    def test_optional_unmapped_bridge_fails_when_requested(self):
        bronze = load_notebook("01_bronze_ingest.py", "unmapped_fpm")
        bronze.USE_FPM_BRIDGE = True
        with self.assertRaises(NotImplementedError):
            bronze.ingest_fpm_bridge()

    def test_activity_fallback_is_bounded_and_preserves_execution_grain(self):
        silver = load_notebook("02_silver_correlate.py", "regression_activity")
        at = datetime(2026, 7, 2, 10)
        self.write_table("silver_query_execution", [
            ("req" if i <= 2 else str(i), str(i), "gw", at if i != 6 else None, at,
             "src", "Refresh", 1, True, "direct" if i == 1 else None, None)
            for i in range(1, 8)
        ], "RequestId string, QueryTrackingId string, GatewayObjectId string, QueryStartTimeUTC timestamp, "
           "QueryExecutionEndTimeUTC timestamp, DataSource string, QueryType string, QueryExecutionDuration long, "
           "Success boolean, artifact_id string, artifact_type string")
        self.write_table("bronze_activity_events", [
            (key, target, (at + timedelta(seconds=offset)).isoformat()+"Z", mock)
            for key, target, offset, mock in [
                ("req", "far", 10, False), ("req", "near", -1, False), ("req", "near", -1, False),
                ("req", "synthetic", 0, True), ("3", "boundary", 60, False),
                ("4", "outside", 60.001, False), ("5", "a", 1, False), ("5", "b", -1, False),
                ("6", "missing-start", 0, False), ("other", "wrong-request", 0, False)]
        ], "RequestId string, DatasetId string, CreationTime string, _mock boolean")
        silver.build_silver_identity_attribution()
        rows = self.read_table("silver_identity_attribution").orderBy("QueryTrackingId").collect()
        self.assertEqual([r.artifact_id for r in rows], ["direct", "near", "boundary", None, None, None, None])
        self.assertEqual([r.attribution_confidence for r in rows],
                         ["EVALUATION_CONTEXT"] + ["FUZZY_TIME_WINDOW"] * 2 + ["UNATTRIBUTED"] * 4)
        self.assertIn("Ambiguous", rows[4].attribution_method_note)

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

    def test_side_by_side_event_migration(self):
        from migration_001_event_keys import project_v1, rehearse
        record = ("node", datetime(2026, 7, 2, 10), 1)
        old = self.spark.createDataFrame([record, record],
            "GatewayHostName string, TimeCreated timestamp, EventId int")
        result = rehearse(old)
        self.assertEqual(result.schema, project_v1(result).schema)
        self.assertEqual(result.filter("EventKey IS NULL AND EventRecordId IS NULL").count(), 2)
        with self.assertRaises(ValueError):
            project_v1(old.selectExpr("*", "1 AS EventKey"))

    def test_pipeline_log_preserves_failure_and_success(self):
        from gateway_bronze_lib import pipeline_run, heartbeat_snapshot
        path = str(self.root / "run_log")
        with patch.dict(os.environ, {"GATEWAYMON_RUN_LOG": path}):
            with self.assertRaisesRegex(ValueError, "fixture"):
                with pipeline_run(self.spark, "silver", FORMAT):
                    raise ValueError("fixture")
            with pipeline_run(self.spark, "bronze", FORMAT):
                pass
        log = self.spark.read.format(FORMAT).load(path)
        snapshot = heartbeat_snapshot(log)
        self.assertEqual(set(snapshot["success"]), {"bronze"})
        self.assertGreater(snapshot["success"]["bronze"], 0)
        rows = log.collect()
        self.assertCountEqual([r.status for r in rows], ["running","running","success","failed"])
        self.assertEqual(len({r.run_id for r in rows}), 2)
        self.assertTrue(all((r.ended_at is None) == (r.status == "running") for r in rows))

    def test_hundred_nodes_with_shared_cluster_labels(self):
        gold = load_notebook("03_gold_aggregate.py", "fleet_100")
        at = datetime(2026, 7, 2, 10)
        nodes = [(f"gw-{i:03d}", f"c-{i//10}", "shared name", at) for i in range(100)]
        self.write_table("bronze_gateway_inventory", nodes,
                         "GatewayObjectId string, GatewayClusterId string, GatewayClusterName string, CollectedAtUTC timestamp")
        self.write_table("silver_query_execution", [(n[0], at) for n in nodes],
                         "GatewayObjectId string, QueryExecutionEndTimeUTC timestamp")
        gold.build_gold_cluster_load()
        rows = self.read_table("gold_cluster_load").collect()
        self.assertEqual(len(rows), 10)
        self.assertEqual({r.GatewayClusterId for r in rows}, {n[1] for n in nodes})
        self.assertTrue(all((r.node_count, r.total_cluster_queries, r.queries_per_node_cv,
                             r.hottest_node_query_pct) == (10, 10, 0.0, 10.0) for r in rows))

    def test_cluster_hour_tie_and_membership(self):
        gold = load_notebook("03_gold_aggregate.py", "cluster_hour")
        at = datetime(2026, 7, 2, 10)
        self.write_table("silver_query_execution", [("a", at), ("b", at)],
                         "GatewayObjectId string, QueryExecutionEndTimeUTC timestamp")
        self.write_table("bronze_gateway_inventory", [
            ("a", "old", "old name", at - timedelta(hours=1)),
            ("a", "c", "fleet", at), ("b", "c", "fleet", at)],
            "GatewayObjectId string, GatewayClusterId string, GatewayClusterName string, CollectedAtUTC timestamp")
        gold.build_gold_cluster_load()
        rows = self.read_table("gold_cluster_load").collect()
        self.assertEqual([(r.GatewayClusterId, r.total_cluster_queries, r.hottest_node_id,
                           r.hottest_node_query_pct) for r in rows], [("c", 2, "b", 50.0)])

    def test_scd_rejects_conflicts_and_backdated_changes(self):
        gold = load_notebook("03_gold_aggregate.py", "dimension")
        at = datetime(2026, 7, 2, 10)
        schema = ("GatewayObjectId string, GatewayClusterId string, GatewayClusterName string, "
                  "GatewayNodeName string, Version string, Status string, DatasourceCount long, CollectedAtUTC timestamp")
        base = ("a", "c", "fleet", "host", "1")
        self.write_table("bronze_gateway_inventory", [base + ("Live", 1, at)], schema)
        gold.build_gold_dim_gateway()
        for samples in [[base + ("Offline", 1, at - timedelta(hours=1))],
                        [base + ("Offline", 1, at)],
                        [base + ("Offline", 1, at), base + ("Live", 1, at)]]:
            with self.subTest(samples=samples):
                self.write_table("bronze_gateway_inventory", samples, schema)
                with self.assertRaises(ValueError):
                    gold.build_gold_dim_gateway()
                self.assertEqual([r.Status for r in self.read_table("gold_dim_gateway").collect()], ["Live"])

    def test_success_tokens_are_explicit(self):
        from gateway_bronze_lib import cast_query_execution
        frame = self.spark.createDataFrame([(" TRUE ",), ("no",), ("unknown",), (None,)], "Success string")
        rows = cast_query_execution(frame).collect()
        self.assertCountEqual([(r.Success, r._cast_errors) for r in rows],
                              [(True, []), (False, []), (None, ["Success"]), (None, [])])

    def test_completed_refresh_is_context_only(self):
        silver = load_notebook("02_silver_correlate.py", "completed_refresh")
        at = self.seed_failed_queries()
        self.write_table("bronze_refresh_history", [("req", "d", "w", "Completed", at, at, None)],
                         "RequestId string, DatasetId string, WorkspaceId string, Status string, StartTime timestamp, EndTime timestamp, ServiceExceptionJson string")
        silver.build_silver_triage()
        rows = self.read_table("silver_triage").collect()
        self.assertEqual([(r.triage_confidence, r.failure_layer) for r in rows],
                         [("EXACT_REQUESTID", "GATEWAY_LOG_ERROR")] * 2)

    def test_file_checkpoint_limits_collected_history(self):
        from pyspark.sql import DataFrame
        bronze = load_notebook("01_bronze_ingest.py", "checkpoint")
        schema = "_landing_file_id string, shard int"
        self.write_table("bronze_example", [(str(i), 1) for i in range(32)], schema)
        batch = self.spark.createDataFrame([("0", 1), ("new", 1), ("new", 1)], schema)
        collect = DataFrame.collect

        def bounded(frame):
            rows = collect(frame)
            if frame.columns == ["_landing_file_id"]:
                self.assertLessEqual(len(rows), 2)
            return rows

        with patch.object(DataFrame, "collect", bounded):
            bronze._write_bronze_delta(batch, "bronze_example", [])
        self.assertEqual(self.read_table("bronze_example").count(), 34)

    def test_execution_keys_conflicts_and_sparse_context(self):
        silver = load_notebook("02_silver_correlate.py", "sparse_context")
        at = datetime(2026, 7, 2, 10)
        schema = "RequestId string, QueryTrackingId string, QueryExecutionEndTimeUTC timestamp, SpoolingTotalDataSize long"
        row = ("req", "id", at, 0)
        sparse = self.spark.createDataFrame([row], schema)
        with patch.object(silver, "read_bronze", side_effect=[sparse, None]):
            with self.assertRaisesRegex(ValueError, "Success"):
                silver.build_silver_query_execution()
        schema += ", Success boolean"
        row = (*row, True)
        for bad in [(None, "id", at, 0, True), ("req", " ", at, 0, True), ("req", "id", at, 5, True)]:
            with self.subTest(bad=bad):
                self.write_table("bronze_query_execution", [row, bad], schema)
                with self.assertRaises(ValueError):
                    silver.build_silver_query_execution()
        self.write_table("bronze_query_execution", [row, row], schema)
        self.write_table("bronze_query_start", [("req", "id", at)],
                         "RequestId string, QueryTrackingId string, QueryStartTimeUTC timestamp")
        silver.build_silver_query_execution()
        self.assertEqual([r.artifact_id for r in self.read_table("silver_query_execution").collect()], [None])
        correction = ("req", "id", at + timedelta(seconds=1), 0, None)
        self.write_table("bronze_query_execution", [row, correction], schema)
        with self.assertRaisesRegex(ValueError, "unknown"):
            silver.build_silver_query_execution()
        self.assertTrue(self.read_table("silver_query_execution").first().Success)

    def test_network_correlation_keeps_both_tracking_ids(self):
        silver = load_notebook("02_silver_correlate.py", "regression_silver_network")
        origin = self.seed_failed_queries()
        self.write_table("bronze_network_metrics", [("host-a", origin, 1000.0, 10.0, 5.0, 10000.0),
                         (" HOST-A ", origin, 800.0, 20.0, 3.0, 4000.0)],
                         "GatewayHostName string, CollectedAtUTC timestamp, BytesTotalPerSec double, UtilizationPct double, LatencyMs_PBIRelay double, CurrentBandwidthBps double")
        silver.build_silver_network_correlated()
        result = self.read_table("silver_network_correlated")
        self.assertEqual(result.count(), 2, "A shared RequestId must not collapse two query executions")
        self.assertEqual({r.QueryTrackingId for r in result.collect()}, {"track-a", "track-b"})

        self.assertEqual({(r.BytesTotalPerSec_max, r.UtilizationPct_max, r.LatencyMs_PBIRelay,
                           r.CurrentBandwidthBps) for r in result.collect()}, {(800.0, 20.0, 3.0, 4000.0)})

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
        self.write_table("silver_network_correlated", [
            ("gw", at, at, 50., 1., 2.),  # lower query boundary is exclusive
            ("gw", at + timedelta(minutes=1), at, 10., 2., 8.),
            ("gw", at + timedelta(minutes=4), at + timedelta(minutes=6), 90., 4., 10.)],
            "GatewayObjectId string, QueryExecutionEndTimeUTC timestamp, NetworkSampleUTC timestamp, BytesTotalPerSec_max double, LatencyMs_PBIRelay double, UtilizationPct_max double")
        gold.build_gold_gateway_health(as_of=at + timedelta(minutes=5))
        rows = {r.GatewayObjectId:r for r in self.read_table("gold_gateway_health").collect()}
        self.assertEqual(set(rows), {"gw", "never"})
        self.assertEqual(rows["gw"].nic_bytes_per_sec_avg, 10.0)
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
        for _ in range(3):
            bronze.ingest_gateway_logs_via_lib()
        # Replaying a file is not a reason to erase identical rows INSIDE it.
        self.assertEqual(self.read_table("bronze_query_execution").count(), 2)
        (landing / "QueryExecutionReport-two.csv").write_text(header + "r2,t2,gw,2026-07-02T04:00:00,20,true\n")
        for _ in range(2):
            bronze.ingest_gateway_logs_via_lib()
            result = self.read_table("bronze_query_execution")
            self.assertEqual(tuple(result.selectExpr("count(*)", "sum(QueryExecutionDuration)").first()), (3, 40))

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
        payload["NicTypo"] = payload.pop("NicMetrics")
        (landing / "network_metrics_bad.json").write_text(json.dumps(payload))
        with self.assertRaisesRegex(ValueError, "network_metrics"):
            bronze.ingest_network_metrics()
        self.assertTrue(rows[0]._landing_file_id)

    def test_event_recovery_replays_same_file_and_preserves_record_identity(self):
        import json
        bronze = load_notebook("01_bronze_ingest.py", "regression_event_recovery")
        landing = self.root / "landing"
        landing.mkdir()
        bronze.LANDING_PATH = str(landing)
        bronze.BRONZE_PATH = str(self.root / "Tables")
        common = {"CollectedAtUtc": "2026-07-02T10:05:00Z", "GatewayHostName": "host"}
        legacy = {"TimeCreated":"2026-07-02T10:01:00Z", "EventId":7034, "LogName":"System"}
        keyed = {**legacy, "EventRecordId": 9000000001, "EventKey": "a" * 64}
        (landing / "event_log_legacy.json").write_text(json.dumps({**common, "Events":[legacy]}))
        bronze.ingest_event_log()
        f = landing / "event_log_retry.json"
        raw = json.dumps({**common, "Events":[keyed]})
        f.write_text(raw)
        bronze.ingest_event_log()
        f.unlink()
        f.write_text(raw)
        bronze.ingest_event_log()
        rows = self.spark.read.format(FORMAT).option("mergeSchema", "true").load(str(self.root / "Tables/bronze_event_log")).collect()
        self.assertEqual(len(rows), 2)
        self.assertEqual({r.EventKey for r in rows}, {None, "a" * 64})
        self.assertEqual(next(r.EventRecordId for r in rows if r.EventKey), 9000000001)

    def test_conflicting_latest_start_cannot_choose_an_artifact_by_name(self):
        silver = load_notebook("02_silver_correlate.py", "ambiguous_start")
        at = self.seed_failed_queries()
        self.read_table("silver_query_execution").drop("artifact_id").write.format(FORMAT).save(
            str(self.root / "Tables/bronze_query_execution"))
        schema = "RequestId string, QueryTrackingId string, QueryStartTimeUTC timestamp, artifact_id string"
        same = ("req","track-a",at,"a")
        self.write_table("bronze_query_start", [same,same,("req","track-a",at,"z")], schema)
        with self.assertRaisesRegex(ValueError,"Conflicting query starts"):
            silver.build_silver_query_execution()
        self.assertEqual(self.read_table("silver_query_execution").count(), 2)
        self.write_table("bronze_query_start", [same,same,("req","track-a",at-timedelta(seconds=1),"z")], schema)
        silver.build_silver_query_execution()
        self.assertEqual(self.read_table("silver_query_execution").where("artifact_id='a'").count(),1)

    def test_invalid_outcome_is_quarantined_and_does_not_lower_gold_rate(self):
        bronze = load_notebook("01_bronze_ingest.py", "actual_bronze")
        silver = load_notebook("02_silver_correlate.py", "actual_silver")
        gold = load_notebook("03_gold_aggregate.py", "actual_gold")
        landing = self.root / "landing"
        landing.mkdir()
        bronze.LANDING_PATH = str(landing)
        header = "RequestId,QueryTrackingId,GatewayObjectId,QueryExecutionEndTimeUTC,QueryExecutionDuration(ms),Success,SpoolingTotalDataSize(bytes)\n"
        (landing / "QueryExecutionReport-errors.csv").write_text(header +
            "r,t,gw,2026-07-02T10:00:00,10,false,0\nr,u,gw,2026-07-02T10:01:00,11,unknown,0\n")
        for _ in range(2):
            bronze.ingest_gateway_logs_via_lib()
        self.assertEqual(self.read_table("bronze_query_execution").count(),2)
        quality = self.read_table("bronze_query_quarantine").collect()
        self.assertEqual([(r.QueryTrackingId, r.reason) for r in quality], [("u","missing_outcome")])
        silver.build_silver_query_execution()
        self.assertEqual(self.read_table("silver_query_execution").count(),1)
        gold.build_gold_query_windows(as_of=datetime(2026,7,2,10,5))
        self.assertEqual(self.read_table("gold_gateway_query_windows").first().error_rate_pct,100.0)

    def test_gateway_envelope_audit_and_timestamp_errors(self):
        import json
        bronze = load_notebook("01_bronze_ingest.py", "agg_archive")
        landing = self.root / "landing"
        landing.mkdir()
        bronze.LANDING_PATH = str(landing)
        sample = dict(GatewayHostName="node", CollectedAtUtc="2026-07-02T10:00:00Z", SourceFileName="one.log")
        rows = [dict(sample, LogType="QueryAggregation", RawCsvContent="group,count\na,2\n"),
                dict(sample, LogType="SystemCounter", RawCsvContent="GatewayObjectId,CounterTimeUTC\ngw,broken\n")]
        (landing / "gateway_logs_mix.json").write_text(json.dumps(rows))
        for _ in range(2):
            bronze.ingest_gateway_logs()
        archive = self.read_table("bronze_query_aggregation").collect()
        self.assertEqual([r.RawCsvContent for r in archive], ["group,count\na,2\n"])
        self.assertEqual(self.read_table("bronze_system_counter").first()._cast_errors,["CounterTimeUTC"])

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

        silver.build_silver_identity_attribution()
        self.assertEqual({r.QueryTrackingId for r in self.read_table("silver_identity_attribution").collect()},
                         {"track-a", "track-b"})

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
        (landing / "gateway_logs_one.json").write_text(json.dumps([payload, payload]))
        (landing / "gateway_logs_two.json").write_text(json.dumps([dict(payload, GatewayHostName="host-b")]))
        bronze.ingest_gateway_logs()
        bronze.ingest_gateway_logs()
        rows = self.read_table("bronze_query_execution").orderBy("_gateway_host").collect()
        self.assertEqual([r._gateway_host for r in rows], ["host-a", "host-a", "host-b"])
        self.assertEqual(len({r._landing_file_id for r in rows}), 2)
        self.assertEqual((rows[0]._gateway_host, rows[0].QueryExecutionDuration, rows[0].Success), ("host-a",10,True))
        self.assertIsNone(rows[0].ErrorMessage)
        self.assertEqual(rows[0]._cast_errors, [])
        payload["RawCsvContent"] = payload["RawCsvContent"].replace("RequestId", "RequestTypo")
        (landing / "gateway_logs_typo.json").write_text(json.dumps([payload]))
        with self.assertRaisesRegex(ValueError, "header"):
            bronze.ingest_gateway_logs()

    def test_health_rejects_contradictory_latest_inventory(self):
        gold = load_notebook("03_gold_aggregate.py", "inventory_conflict")
        at = datetime(2026, 7, 2, 10)
        self.write_table("bronze_gateway_inventory",
                         [("a", "cluster", "host", "1", status, at) for status in ("Offline","Live")],
                         "GatewayObjectId string, GatewayClusterName string, GatewayNodeName string, Version string, Status string, CollectedAtUTC timestamp")
        with self.assertRaisesRegex(ValueError, "conflicting latest"):
            gold.build_gold_gateway_health(as_of=at)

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


    def test_inventory_shapes_and_replay_preserve_observations(self):
        import json
        bronze = load_notebook("01_bronze_ingest.py", "regression_inventory_shapes")
        landing = self.root / "landing"
        landing.mkdir()
        bronze.LANDING_PATH = str(landing)
        bronze.BRONZE_PATH = str(self.root / "Tables")
        fixtures = [
            ("singleton", {"GatewayObjectId": "single", "Status": "Live"},
             {"DatasourceId": "ds1", "Status": "ProbeFailed", "StatusSource": "probe-failed"}),
            ("array", [{"GatewayObjectId": "array", "Status": "Live"}],
             [{"DatasourceId": "ds2", "Status": "Error", "StatusSource": "probe"}]),
            ("empty", [], []),
            ("absent", [], None),
            ("incomplete", [{"GatewayObjectId": "partial", "Status": "Unknown"}],
             [{"DatasourceId": "ds3", "Status": "Unknown"}]),
        ]
        for name, nodes, sources in fixtures:
            e = {"CollectedAtUtc": "2026-07-02T10:00:00Z", "Inventory": nodes}
            if sources is not None:
                e["Datasources"] = sources
            if name == "incomplete":
                e.update(InventoryComplete=False, DatasourceEnumerationComplete=False)
            (landing / f"gateway_inventory_{name}.json").write_text(json.dumps(e))
        for _ in range(2):
            bronze.ingest_gateway_inventory()
            bronze.ingest_gateway_datasources()
        inventory = self.read_table("bronze_gateway_inventory").collect()
        self.assertEqual(sorted(r.GatewayObjectId for r in inventory), ["array", "partial", "single"])
        self.assertTrue(all(r._landing_file_id for r in inventory))
        observations = self.read_table("bronze_inventory_observations").collect()
        self.assertEqual(len(observations), 5)
        self.assertEqual(sorted(r.inventory_count for r in observations if r.inventory_count is not None), [0, 0, 1, 1])
        self.assertEqual(sum(r.datasource_count is None for r in observations), 2)
        self.assertEqual(sorted(r.datasource_count for r in observations if r.datasource_count is not None), [0, 1, 1])
        ds = self.read_table("bronze_gateway_datasources")
        self.assertEqual(ds.count(), 3)
        partial = next(r for r in observations if r.inventory_complete is False)
        self.assertIsNone(partial.inventory_count)
        self.assertIsNone(partial.datasource_count)
        self.assertFalse(partial.datasource_enumeration_complete)
        rules = json.loads((NOTEBOOKS.parent / "alerting" / "activator-rules.json").read_text())["rules"]
        rule = next(r["condition"] for r in rules if r["name"] == "credential-drift")
        self.assertEqual([r.DatasourceId for r in ds.where(rule).collect()], ["ds2"])

    def test_datasource_snapshot_requires_complete_unambiguous_enumeration(self):
        gold = load_notebook("03_gold_aggregate.py", "datasource_snapshot")
        stamp = datetime(2026, 7, 2, 10)
        obs = ("_landing_file_id string, CollectedAtUTC timestamp, "
               "datasource_enumeration_complete boolean, datasource_count int")
        schema = ("_landing_file_id string, GatewayClusterId string, GatewayClusterName string, "
                  "DatasourceId string, DatasourceName string, DatasourceType string, "
                  "Status string, StatusSource string, CollectedAtUTC timestamp, ConnectionDetails string")
        row = ("a", "cluster", "east", "d", "warehouse", "SQL", "Error", "probe", stamp, "omit")
        other = ("a", "other", "west", "d", "warehouse", "SQL", "ProbeFailed", "probe-failed", stamp, "omit")
        self.write_table("bronze_gateway_datasources", [row, other], schema)
        self.write_table("bronze_inventory_observations", [("a", stamp, True, 2)], obs)
        gold.build_gold_gateway_datasources()
        target = "gold_gateway_datasources"
        self.assertNotIn("ConnectionDetails", self.read_table(target).columns)
        self.assertEqual({r.StatusSource for r in self.read_table(target).collect()}, {"probe", "probe-failed"})
        for records, reason in [
            ([("a", stamp, False, None)], "Incomplete"),
            ([("a", stamp, True, 1)], "count"),
            ([("a", stamp, True, 2), ("b", stamp, True, 0)], "Ambiguous"),
        ]:
            self.write_table("bronze_inventory_observations", records, obs)
            with self.assertRaisesRegex(ValueError, reason):
                gold.build_gold_gateway_datasources()
        self.write_table("bronze_inventory_observations", [("a", stamp, True, 2)], obs)
        self.write_table("bronze_gateway_datasources", [row, row], schema)
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            gold.build_gold_gateway_datasources()
        self.write_table("bronze_inventory_observations", [("b", stamp, None, None)], obs)
        gold.build_gold_gateway_datasources()
        self.assertEqual(self.read_table(target).count(), 2)
        self.write_table("bronze_inventory_observations", [("a", stamp, True, 2),
                         ("b", stamp + timedelta(minutes=1), True, 0)], obs)
        gold.build_gold_gateway_datasources()
        self.assertEqual(self.read_table(target).count(), 0)

    def test_empty_collector_payloads_and_null_disk_schema(self):
        import json
        bronze = load_notebook("01_bronze_ingest.py", "regression_empty_collectors")
        landing = self.root / "landing"
        landing.mkdir()
        bronze.LANDING_PATH = str(landing)
        bronze.BRONZE_PATH = str(self.root / "Tables")
        now = datetime.now().astimezone().isoformat()
        common = {"CollectedAtUtc": now, "GatewayHostName": "host"}
        fixtures = {
            "network_metrics_empty.json": {"NicMetrics": [], "LatencyProbe": None},
            "event_log_empty.json": {"Events": []},
            "refresh_history_empty.json": {"RefreshRecords": []},
            "disk_spool_failed.json": {"DiskInfo": None, "SpoolDirSizeBytes": None,
                                       "AlertLevel": "UNKNOWN"},
            "collector_health_disk.json": {"CollectorName": "Collect-DiskSpool",
                "Status": "DEGRADED", "ErrorCount": 1, "CollectionErrors": ["unavailable"],
                "RecordCount": 0, "SchemaVersion": 1},
        }
        for name, payload in fixtures.items():
            (landing / name).write_text(json.dumps({**common, **payload}))
        with patch.dict(os.environ, {"GATEWAYMON_EXPECTED_HOSTS": "host"}):
            bronze.ingest_collector_health()
        bronze.ingest_network_metrics()
        bronze.ingest_event_log()
        bronze.ingest_refresh_history()
        (landing / "MashupProcesses_empty.json").write_text("")
        bronze.ingest_disk_spool()
        bronze.ingest_mashup_processes()
        for name in ("bronze_network_metrics", "bronze_event_log", "bronze_refresh_history", "bronze_mashup_processes"):
            if (self.root / "Tables" / name).exists():
                self.assertEqual(self.read_table(name).count(), 0)
        disk = self.read_table("bronze_disk_spool").collect()
        self.assertEqual(len(disk), 1)
        self.assertIsNone(disk[0].FreeSpacePct)
        self.assertIsNone(disk[0].SpoolDirSizeBytes)
        health = self.read_table("bronze_collector_health").collect()
        self.assertEqual(len(health), len(bronze.COLLECTOR_ROSTER))
        self.assertEqual(next(r.Status for r in health if r.CollectorName == "Collect-DiskSpool"), "DEGRADED")

    def test_invalid_inventory_not_published(self):
        import json
        bronze = load_notebook("01_bronze_ingest.py", "regression_inventory_invalid")
        landing = self.root / "landing"
        landing.mkdir()
        bronze.LANDING_PATH = str(landing)
        bronze.BRONZE_PATH = str(self.root / "Tables")
        (landing / "gateway_inventory_bad.json").write_text(json.dumps({
            "CollectedAtUtc": "2026-07-02T10:00:00Z", "Inventory": [{"Status": "Live"}]
        }))
        with self.assertRaises(ValueError):
            bronze.ingest_gateway_inventory()
        self.assertFalse((self.root / "Tables" / "bronze_gateway_inventory").exists())

    def test_collector_health_roster_clock_and_conflicting_observations(self):
        from pyspark.sql import functions as F
        bronze = load_notebook("01_bronze_ingest.py", "regression_collector_health")
        origin = datetime(2026, 7, 2, 10)
        t = lambda m: origin + timedelta(minutes=m)
        logs, events = "Collect-GatewayLogs", "Collect-EventLog"
        sidecars = self.spark.createDataFrame([
            ("alpha", logs, t(-90), "OK", 0, [], 1, 1),
            ("BETA", logs, t(-1), "OK", 0, [], 0, 1),
            ("beta", events, t(0), "OK", 0, [], 1, 1),
            ("beta", events, t(0), "DEGRADED", 1, ["denied"], 0, 1),
            ("fast", logs, t(1), "OK", 0, [], 0, 1),
            ("wild", logs, t(120), "OK", 0, [], 0, 1),
        ], bronze.HEALTH_SCHEMA)
        out = bronze.collector_health_snapshot(sidecars, ["ALPHA", "beta", "gamma"], origin, 60)
        rows = out.collect()
        by_key = {(r.GatewayHostName, r.CollectorName): r for r in rows}
        self.assertEqual(len(by_key), len(rows))
        self.assertEqual(len(rows), 5 * len(bronze.COLLECTOR_ROSTER))
        self.assertEqual(by_key["alpha", logs].Status, "MISSING")
        self.assertEqual(by_key["beta", logs].Status, "OK")
        self.assertEqual(by_key["beta", events].Status, "DEGRADED")
        self.assertEqual(by_key["gamma", logs].Status, "MISSING")
        self.assertEqual(by_key["fast", logs].Status, "OK")
        self.assertEqual(by_key["wild", logs].Status, "DEGRADED")
        self.assertTrue(by_key["wild", logs].ClockSkewExceeded)
        with self.assertRaises(ValueError):
            bronze.collector_health_snapshot(sidecars.withColumn("CollectorName", F.lit("bad")), [], origin, 60)
        with self.assertRaises(ValueError):
            bronze.collector_health_snapshot(sidecars.withColumn("RecordCount", F.lit(-1)), [], origin, 60)
        with self.assertRaises(ValueError):
            bronze.collector_health_snapshot(sidecars.withColumn("ErrorCount", F.lit(99)), [], origin, 60)

    def test_health_ingest_missing_sidecars_is_not_healthy(self):
        bronze = load_notebook("01_bronze_ingest.py", "regression_health_ingest")
        landing = self.root / "landing"
        landing.mkdir()
        bronze.LANDING_PATH = str(landing)
        bronze.BRONZE_PATH = str(self.root / "Tables")
        with patch.dict(os.environ, {"GATEWAYMON_EXPECTED_HOSTS": "NeverReported"}):
            bronze.ingest_collector_health()
        rows = self.read_table("bronze_collector_health").collect()
        self.assertEqual(len(rows), len(bronze.COLLECTOR_ROSTER))
        self.assertEqual({r.GatewayHostName for r in rows}, {"neverreported"})
        self.assertEqual({r.Status for r in rows}, {"MISSING"})


if __name__ == "__main__":
    # Report actual calls to the Bronze module. A single-test invocation
    # should remain useful when debugging, so gate only the full suite.
    calls = set()
    def record(frame, event, arg):
        if event == "call" and frame.f_code.co_filename.endswith("01_bronze_ingest.py"):
            calls.add(frame.f_code.co_name)

    sys.setprofile(record)
    try:
        result = unittest.main(verbosity=2, exit=False).result
    finally:
        sys.setprofile(None)
    if not result.wasSuccessful() or result.skipped:
        raise SystemExit(1)
    if len(sys.argv) == 1:
        import ast
        tree = ast.parse((NOTEBOOKS / "01_bronze_ingest.py").read_text(encoding="utf-8"))
        required = {node.name for node in tree.body if isinstance(node, ast.FunctionDef)
                    and node.name.startswith("ingest_")} | {"_write_bronze_delta", "_emit_schema_warnings"}
        print("Bronze calls observed:", ", ".join(sorted(required & calls)))
        if required - calls:
            raise SystemExit(f"Missing Bronze calls: {sorted(required - calls)}")
