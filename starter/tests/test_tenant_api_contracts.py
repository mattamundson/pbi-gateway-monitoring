#!/usr/bin/env python3
"""Offline API boundary regressions. Real extraction loops; fake HTTP only."""
import importlib.util
from pathlib import Path
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

def load():
    spec = importlib.util.spec_from_file_location("extract", Path(__file__).resolve().parents[1] / "notebooks/00_tenant_extract.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.MOCK = False
    return module

class TenantApiContracts(unittest.TestCase):
    def setUp(self):
        self.m = load()

    def test_activity_identity_minimized_before_landing(self):
        import os
        event = {"Id": "one", "UserId": "User@example.invalid", "UserKey": "secret", "ClientIP": "private"}
        with patch.dict(os.environ, {"PSEUDONYMIZE_IDENTITY":"1", "GATEWAYMON_IDENTITY_KEY":""}):
            row = self.m.minimize_activity(event)
            self.assertIsNone(row["UserId"])
            self.assertNotIn("UserKey", row)
            self.assertNotIn("ClientIP", row)
            os.environ["GATEWAYMON_IDENTITY_KEY"] = "a" * 32
            digest = self.m.minimize_activity(event)["UserId"]
            self.assertEqual(len(digest), 64)
            self.assertEqual(self.m.minimize_activity(dict(event, UserId=" user@example.invalid "))["UserId"], digest)
            os.environ["GATEWAYMON_IDENTITY_KEY"] = "b" * 32
            self.assertNotEqual(self.m.minimize_activity(event)["UserId"], digest)
            os.environ.update(PSEUDONYMIZE_IDENTITY="0", GATEWAYMON_ALLOW_RAW_IDENTITY="0")
            with self.assertRaises(ValueError):
                self.m.minimize_activity(event)

    def test_throttled_and_transient_get_has_bounded_retries(self):
        from unittest.mock import Mock
        m = self.m
        with patch.object(m, "requests", create=True) as http, patch.object(m.time, "sleep") as sleep:
            ok = Mock(status_code=200)
            ok.json.return_value = {"value": []}
            http.get.side_effect = [Mock(status_code=429, headers={"Retry-After":"3"}),
                                    Mock(status_code=503, headers={}), ok]
            self.assertEqual(m._get("synthetic", "token"), {"value":[]})
            self.assertEqual([c.args[0] for c in sleep.call_args_list], [3, 2])
            http.get.side_effect = None
            http.get.return_value = Mock(status_code=503, headers={})
            with self.assertRaises(RuntimeError):
                m._get("synthetic", "token")
            self.assertEqual(http.get.call_count, 9)

    def test_bad_lookback_precedes_all_writes(self):
        m = self.m
        m.MOCK = True
        with patch.object(m, "_write_bronze_json") as write:
            for value in (-1, "-1", False, 0.5):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    m.run({"activityLookbackDays":value})
            write.assert_not_called()

    def test_nested_lookback_and_disabled_feeds(self):
        m = self.m
        m.MOCK = True
        cfg = {"features":{"collectInventory":False, "collectRefreshables":False},
               "tenantExtract":{"activityLookbackDays":0}}
        with patch.object(m, "extract_activity_events") as read, patch.object(m, "_write_bronze_json"):
            m.run(cfg)
            read.assert_called_once_with("MOCK_TOKEN", since_days=0)

    def test_activity_pagination_reconciles_identity(self):
        m = self.m
        a = {"Id":"a", "Operation":"view"}
        for second in [a, {"Id":"a", "Operation":"edit"}, {}]:
            pages = [{"activityEventEntities":[a], "continuationToken":"page2"},
                     {"activityEventEntities":[second], "lastResultSet":True}]
            with self.subTest(second=second), patch.object(m, "_get", side_effect=pages):
                if second == a:
                    self.assertEqual(m.extract_activity_events("synthetic", 0), [a])
                else:
                    with self.assertRaises(RuntimeError):
                        m.extract_activity_events("synthetic", 0)

    def test_activity_token_survives_http_query_encoding(self):
        m = self.m
        # The API returns an escaped token. Exercise _get and serialize its
        # params at the HTTP boundary without a network or requests dependency.
        token = "%2BRID%3Aabc%2F%3D%23RT%3A1%26x%252B"
        with patch.object(m, "requests", create=True) as http:
            http.get.return_value.status_code = 200
            http.get.return_value.json.side_effect = [
                {"activityEventEntities": [], "continuationToken": token, "lastResultSet": False},
                {"activityEventEntities": [{"Id": "a"}], "lastResultSet": True},
            ]
            self.assertEqual(m.extract_activity_events("synthetic", 0), [{"Id": "a"}])
            self.assertEqual(http.get.call_count, 2)
            self.assertEqual(urlencode(http.get.call_args.kwargs["params"]), "continuationToken=" + token)

    def test_equivalent_activity_tokens_cannot_loop(self):
        pages = [{"activityEventEntities": [], "continuationToken": value}
                 for value in ("%2Babc", "+abc")]
        with patch.object(self.m, "_get", side_effect=pages):
            with self.assertRaisesRegex(RuntimeError, "repeated"):
                self.m.extract_activity_events("synthetic", 0)

    def test_duplicate_workspace_snapshot_rejected(self):
        m = self.m
        responses = [[{"id":"w"}], {"status":"Succeeded"}, {"workspaces":[{"id":"w"}, {"id":"w"}]}]
        with patch.object(m, "_get", side_effect=responses), patch.object(m, "_post", return_value={"id":"scan"}):
            with self.assertRaises(RuntimeError):
                m.extract_scanner("synthetic")

    def test_optional_dates_and_timezone_offsets(self):
        spec = importlib.util.spec_from_file_location("tenant_gold", Path(__file__).resolve().parents[1] / "notebooks/01a_tenant_silver_gold.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        events = [{}, {"CreationTime":"2026-07-01T23:30:00-05:00"}]
        self.assertEqual([r["ActivityDate"] for r in module.transform_activities(events)], [None, "2026-07-02T04:30:00"])
        self.assertIsNone(module.transform_refreshables([{}])[0]["RefreshDate"])
        self.assertIsNone(module.transform_refreshables([{}])[0]["duration_seconds"])
        start = "2026-07-01T00:00:00Z"
        self.assertEqual(module._duration_seconds(start, start), 0.0)
        self.assertIsNone(module._duration_seconds(start, "2026-06-30T23:59:59Z"))
        with self.assertRaises(ValueError):
            module.transform_activities([{"CreationTime":"bad timestamp"}])

    def test_inventory_excludes_principals_and_expressions(self):
        scan = {"workspaces": [{"id":"ws","name":"lab","capacityId":"cap","users":["private"],
                "datasets":[{"id":"d","name":"model","expressions":["private"], "users":["private"]}]}]}
        result = self.m.minimize_scan(scan)
        self.assertNotIn("private", str(result))
        self.assertEqual(result["workspaces"][0]["datasets"], [{"id":"d","name":"model"}])

    def test_full_snapshot_includes_unchanged_workspaces(self):
        m = self.m
        def get(url, token, params=None):
            if url.endswith("/modified"):
                return [{"id": "changed"}] if params and "modifiedSince" in params else [{"id": "changed"}, {"id": "unchanged"}]
            if "/scanStatus/" in url:
                return {"status": "Succeeded"}
            return {"workspaces": [{"id": i} for i in ids]}
        def post(url, token, params=None, body=None):
            self.assertEqual(params, {})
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
