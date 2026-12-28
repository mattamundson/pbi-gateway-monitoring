#!/usr/bin/env python3
"""Offline API boundary regressions. Real extraction loops; fake HTTP only."""
import importlib.util
from pathlib import Path
import unittest
from unittest.mock import patch

def load():
    spec = importlib.util.spec_from_file_location("extract", Path(__file__).resolve().parents[1] / "notebooks/00_tenant_extract.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.MOCK = False
    return module

class TenantApiContracts(unittest.TestCase):
    def setUp(self):
        self.m = load()

    def test_full_snapshot_includes_unchanged_workspaces(self):
        m = self.m
        def get(url, token, params=None):
            if url.endswith("/modified"):
                return [{"id": "changed"}] if params and "modifiedSince" in params else [{"id": "changed"}, {"id": "unchanged"}]
            if "/scanStatus/" in url:
                return {"status": "Succeeded"}
            return {"workspaces": [{"id": i} for i in ids]}
        def post(url, token, params=None, body=None):
            ids.extend(body["workspaces"])
            return {"id": "scan"}
        ids = []
        with patch.object(m, "_get", get), patch.object(m, "_post", post):
            result = m.extract_scanner("synthetic")
        self.assertEqual([w["id"] for batch in result for w in batch["workspaces"]], ["changed", "unchanged"])

    def test_failed_scan_never_returns_partial_snapshot(self):
        m = self.m
        def get(url, token, params=None):
            if url.endswith("/modified"):
                return [{"id": "workspace"}]
            if "/scanStatus/" in url:
                return {"status": "Failed"}
            self.fail("Failed scan must never fetch or publish results")
        with patch.object(m, "_get", get), patch.object(m, "_post", return_value={"id":"scan"}), patch.object(m.time, "sleep"):
            with self.assertRaises(RuntimeError):
                m.extract_scanner("synthetic")

    def test_refreshables_fetches_beyond_first_page(self):
        m = self.m
        rows = [{"id":"a"}, {"id":"b"}, {"id":"c"}]
        def get(url, token, params=None):
            start = params.get("$skip", 0)
            return {"value":rows[start:start+params["$top"]]}
        with patch.object(m, "_get", get):
            self.assertEqual(m.extract_refreshables("synthetic", top=2), rows)

    def test_activity_events_follow_token_without_uri(self):
        m = self.m
        def get(url, token, params=None):
            if params and params.get("continuationToken"):
                return {"activityEventEntities":[{"Id":"b"}], "lastResultSet":True}
            return {"activityEventEntities":[{"Id":"a"}], "continuationToken":"next", "lastResultSet":False}
        with patch.object(m, "_get", get):
            self.assertEqual(m.extract_activity_events("synthetic", since_days=0), [{"Id":"a"},{"Id":"b"}])

    def test_missing_bronze_does_not_erase_existing_gold(self):
        import json
        import tempfile
        import os
        spec = importlib.util.spec_from_file_location("tenant_gold", Path(__file__).resolve().parents[1] / "notebooks/01a_tenant_silver_gold.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"FORCE_JSON_LANDING":"1"}):
            module.LANDING_PATH = tmp
            module.GOLD_PATH = tmp
            output = Path(tmp) / "gold_inventory.json"
            output.write_text(json.dumps([{"ItemId":"existing"}]))
            with self.assertRaises(RuntimeError):
                module.run()
            self.assertEqual(json.loads(output.read_text()), [{"ItemId":"existing"}])

    def test_disabled_feeds_leave_existing_gold_unchanged(self):
        import json
        import tempfile
        import os
        spec = importlib.util.spec_from_file_location("tenant_gold", Path(__file__).resolve().parents[1] / "notebooks/01a_tenant_silver_gold.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"FORCE_JSON_LANDING":"1"}):
            module.LANDING_PATH = tmp
            module.GOLD_PATH = tmp
            output = Path(tmp) / "gold_inventory.json"
            output.write_text(json.dumps([{"ItemId":"existing"}]))
            (Path(tmp) / "bronze_activity_events.json").write_text("[]")
            counts = module.run({"features":{"collectInventory":False,"collectActivityEvents":True,"collectRefreshables":False}})
            self.assertEqual(counts, {"gold_activities":0})
            self.assertEqual(json.loads(output.read_text()), [{"ItemId":"existing"}])

if __name__ == "__main__":
    unittest.main(verbosity=2)
