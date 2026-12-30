"""Exercise the optional notebook entry points without Spark, network or credentials."""
from pathlib import Path
import runpy
import sys
from types import ModuleType
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1] / "databricks"


class ReferenceIngest(unittest.TestCase):
    def setUp(self):
        sql = ModuleType("pyspark.sql")
        sql.functions = Mock()
        with patch.dict(sys.modules, {"requests": ModuleType("requests"), "pyspark.sql": sql}):
            self.ns = runpy.run_path(str(ROOT / "01_config_auth.py"))
        self.audit, self.writes, self.calls, self.bootstrap = [], [], [], []
        self.arrivals = {}
        self.stubs = dict(get_access_token=lambda: None,
                          ensure_catalog=lambda: self.bootstrap.append("ready"),
                          log_job_run=self.log, pbi_get_resilient=self.read,
                          insert_raw_api_payload=lambda *args: self.writes.append(args))

    def read(self, token, path):
        self.calls.append(path)
        return self.arrivals.get(path, (200, {"value": []}))

    def log(self, name, phase, detail=""):
        self.audit.append((name, phase, detail, bool(self.bootstrap)))

    def execute(self, prefix):
        # Helper globals belong to 01_config_auth. Entry globals emulate %run.
        with patch.dict(self.ns["safe_value"].__globals__, self.stubs):
            runpy.run_path(str(next(ROOT.glob(prefix + "_*.py"))), init_globals=self.ns | self.stubs)

    def test_partial_admin_is_not_complete(self):
        self.arrivals["admin/capacities"] = 403, None
        with self.assertRaisesRegex(RuntimeError, "incomplete"):
            self.execute("03")
        self.assertEqual((len(self.calls), len(self.writes)), (4, 3))
        self.assertEqual(self.audit[-1][1:3], ("FAILED", "incomplete=1"))

    def test_nested_failure_still_audits_other_sources(self):
        self.arrivals = {"groups": (200, {"value": [{"id": "x"}]}),
                         "groups/x/datasets": (200, {"value": [{"id": "d"}]}),
                         "groups/x/datasets/d/refreshes": (503, None)}
        with self.assertRaisesRegex(RuntimeError, "incomplete"):
            self.execute("02")
        self.assertEqual(self.calls[-1], "groups/x/datasets/d/datasources")
        self.assertEqual(len(self.writes), 3)
        self.assertEqual(self.audit[-1][1], "FAILED")

    def test_unusable_pages_cannot_certify_completeness(self):
        for response in [(401, None), (200, {}), (200, {"value": "bad"}),
                         (200, {"value": [None]}), (200, {"value": [{}]}),
                         (200, {"value": [], "@odata.nextLink": "more"}),
                         (200, {"value": [], "continuationToken": "more"})]:
            with self.subTest(response=response):
                self.arrivals["groups"] = response
                with self.assertRaisesRegex(RuntimeError, "incomplete"):
                    self.execute("02")
                self.assertEqual(self.audit[-1][1], "FAILED")

    def test_empty_snapshot_and_bootstrap_order(self):
        self.execute("02")
        self.assertTrue(self.audit[0][3])
        self.assertEqual(self.audit[-1][1:3], ("END", "ok"))
        self.assertEqual(len(self.writes), 1)

    def test_exception_is_audited_without_payload(self):
        self.stubs["insert_raw_api_payload"] = Mock(side_effect=OSError("sensitive source"))
        with self.assertRaises(OSError):
            self.execute("03")
        self.assertEqual(self.audit[-1][1], "FAILED")
        self.assertNotIn("sensitive", str(self.audit))

    def test_full_admin_page_needs_continuation(self):
        self.arrivals["admin/groups?$top=5000"] = 200, {"value": [{"id": "a"}]*5000}
        with self.assertRaisesRegex(RuntimeError, "incomplete"):
            self.execute("03")


if __name__ == "__main__":
    unittest.main()
