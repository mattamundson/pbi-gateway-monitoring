#!/usr/bin/env python3
"""Exercise the production tenant Delta I/O path with mock API responses.

No Fabric workspace, real tenant credentials or live network API calls.
A real Delta runtime is required; missing prerequisites fail this test.
"""
import importlib.util
import os
from pathlib import Path
import sys
import tempfile
import unittest

NOTEBOOKS = Path(__file__).resolve().parent.parent / "notebooks"
sys.path.insert(0, str(NOTEBOOKS))
os.environ.setdefault("PYSPARK_PYTHON", sys.executable)
os.environ.setdefault("PYSPARK_DRIVER_PYTHON", sys.executable)


def load_notebook(filename, name):
    spec = importlib.util.spec_from_file_location(name, NOTEBOOKS / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TenantDeltaChain(unittest.TestCase):
    def test_capacity_bridge_writes_typed_delta_snapshot(self):
        from pyspark.sql import SparkSession
        from delta import configure_spark_with_delta_pip
        with tempfile.TemporaryDirectory(prefix="capacity_delta_chain_") as tmp:
            os.environ.update({"GOLD_LANDING_PATH": tmp + "/gold", "CAPACITY_BRIDGE_MODE": "mock"})
            os.environ.pop("FORCE_JSON_LANDING", None)
            builder = (SparkSession.builder.master("local[2]")
                       .appName("capacity-delta-chain").config("spark.ui.enabled", "false")
                       .config("spark.sql.session.timeZone", "UTC")
                       .config("spark.sql.shuffle.partitions", "2")
                       .config("spark.databricks.delta.snapshotPartitions", "2")
                       .config("spark.sql.warehouse.dir", tmp + "/warehouse")
                       .config("spark.sql.extensions", "io.delta.sql.DeltaSparkSessionExtension")
                       .config("spark.sql.catalog.spark_catalog", "org.apache.spark.sql.delta.catalog.DeltaCatalog"))
            spark = configure_spark_with_delta_pip(builder).getOrCreate()
            spark.sparkContext.setLogLevel("ERROR")
            try:
                # Offline Databricks reference adapter. Never request a service token.
                from unittest.mock import patch
                from types import ModuleType
                with patch.dict(sys.modules, {"requests": ModuleType("requests")}):
                    ref = load_notebook("../databricks/01_config_auth.py", "reference_adapter")
                ref.spark, ref.BRONZE = spark, "default"
                ref.insert_raw_api_payload("raw_groups", "groups", {"value": []}, "fixture")
                raw = spark.table("default.raw_groups")
                self.assertEqual(dict(raw.dtypes)["ingestion_ts"], "timestamp")
                self.assertEqual(raw.where("ingestion_ts IS NOT NULL AND entity_type = 'groups'").count(), 1)
                self.assertEqual(raw.first().source_file, "fixture")
                bridge = load_notebook("04_capacity_bridge.py", "regression_capacity_bridge")
                self.assertEqual(bridge.run({}), 60)
                self.assertEqual(spark.table("gold_capacities").count(), 60)
                self.assertEqual(dict(spark.table("gold_capacities").dtypes)["_partition_date"], "date")
                # Local Delta adapter contract. No assumption of access to a real Eventhouse.
                path = tmp + "/fpm"
                spark.createDataFrame([("c", "C", "east", "F2", "2026-07-01", v) for v in (2.0, 3.0)],
                    "CapacityId string, CapacityName string, Region string, Sku string, Date string, CuSeconds double"
                ).write.format("delta").save(path)
                self.assertEqual(bridge.bridge_fpm_eventhouse(path)[0]["cu_seconds"], 5.0)
                bridge._write_gold([])
                self.assertEqual(spark.table("gold_capacities").count(), 0)
            finally:
                spark.stop()

    def test_mock_api_payload_flows_through_real_delta_tables_and_empty_snapshot(self):
        from pyspark.sql import SparkSession
        from delta import configure_spark_with_delta_pip
        with tempfile.TemporaryDirectory(prefix="tenant_delta_chain_") as tmp:
            os.environ.update({"TENANT_EXTRACT_MOCK": "1", "BRONZE_LANDING_PATH": tmp + "/bronze",
                               "GOLD_LANDING_PATH": tmp + "/gold", "CAPACITY_BRIDGE_MODE": "mock"})
            os.environ.pop("FORCE_JSON_LANDING", None)
            builder = (SparkSession.builder.master("local[2]")
                       .appName("tenant-delta-chain").config("spark.ui.enabled", "false")
                       .config("spark.sql.session.timeZone", "UTC")
                       .config("spark.sql.shuffle.partitions", "2")
                       .config("spark.databricks.delta.snapshotPartitions", "2")
                       .config("spark.sql.warehouse.dir", tmp + "/warehouse")
                       .config("spark.sql.extensions", "io.delta.sql.DeltaSparkSessionExtension")
                       .config("spark.sql.catalog.spark_catalog", "org.apache.spark.sql.delta.catalog.DeltaCatalog"))
            spark = configure_spark_with_delta_pip(builder).getOrCreate()
            spark.sparkContext.setLogLevel("ERROR")
            try:
                extract = load_notebook("00_tenant_extract.py", "regression_tenant_extract")
                transforms = load_notebook("01a_tenant_silver_gold.py", "regression_tenant_transforms")
                bronze_counts = extract.run({})
                self.assertEqual(bronze_counts, {"bronze_scanner_result": 1,
                                                 "bronze_activity_events": 24,
                                                 "bronze_refreshables": 6})
                self.assertEqual(transforms.run(), {"gold_inventory": 4, "gold_activities": 24,
                                                     "gold_refreshables": 6})
                self.assertEqual(spark.table("gold_inventory").count(), 4)
                self.assertEqual(spark.table("gold_activities").count(), 24)
                self.assertEqual(spark.table("gold_activities").where("UserId LIKE '%@%'").count(), 0)
                self.assertEqual(spark.table("gold_refreshables").count(), 6)
                self.assertEqual(dict(spark.table("gold_activities").dtypes)["ActivityDate"], "timestamp")
                self.assertEqual(dict(spark.table("gold_refreshables").dtypes)["RefreshDate"], "timestamp")
                for table in ("gold_activities", "gold_refreshables"):
                    self.assertEqual(dict(spark.table(table).dtypes)["_partition_date"], "date")
                row = spark.table("gold_inventory").where("ItemId = 'rp-1'").collect()[0]
                self.assertEqual((row.ItemName, row.WorkspaceId, row.CapacityId),
                                 ("Exec Dashboard", "ws-001", "cap-eastus"))
                spark.conf.set("spark.sql.ansi.enabled", "true")
                transforms._write_gold(transforms.transform_activities([
                    {"Id":"missing"}, {"Id":"offset", "CreationTime":"2026-07-01T23:30:00-05:00"}
                ]), "gold_activities")
                dates = spark.sql("SELECT ActivityId, CAST(ActivityDate AS STRING) FROM gold_activities")
                self.assertEqual(dict(dates.collect()), {"missing":None, "offset":"2026-07-02 04:30:00"})
                days = spark.sql("SELECT ActivityId, CAST(_partition_date AS STRING) FROM gold_activities")
                self.assertEqual(dict(days.collect()), {"missing": None, "offset": "2026-07-02"})
                # An authoritative empty extraction replaces its previous snapshot;
                # a stale nonempty Delta table is not a correct empty result.
                extract._write_bronze_json([], "bronze_activity_events")
                counts = transforms.run()
                self.assertEqual(counts["gold_activities"], 0)
                self.assertEqual(spark.table("bronze_activity_events").count(), 0)
                self.assertEqual(spark.table("gold_activities").count(), 0)
                self.assertEqual(dict(spark.table("gold_activities").dtypes)["ActivityDate"], "timestamp")
            finally:
                spark.stop()


if __name__ == "__main__":
    unittest.main(verbosity=2)
