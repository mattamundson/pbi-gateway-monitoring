#!/usr/bin/env python3
"""Evaluate configured gateway-offline rule on independent state fixtures."""
import json
from pathlib import Path
import sqlite3
import unittest

class HealthAlertContract(unittest.TestCase):
    def test_known_offline_or_stale_live_heartbeat_alerts(self):
        rules = json.loads((Path(__file__).resolve().parents[1] / "alerting/activator-rules.json").read_text())
        condition = next(r["condition"] for r in rules["rules"] if r["name"] == "gateway-offline")
        with sqlite3.connect(":memory:") as db:
            db.execute("CREATE TABLE health (id TEXT, status_current TEXT, heartbeat_age_minutes REAL)")
            db.executemany("INSERT INTO health VALUES (?, ?, ?)", [
                ("never-live", "Offline", None), ("explicit-offline", "Offline", 5),
                ("stale", "Live", 11), ("healthy", "Live", 5),
                ("unknown", None, None), ("threshold", "Live", 10),
            ])
            self.assertEqual({r[0] for r in db.execute("SELECT id FROM health WHERE " + condition)},
                             {"never-live", "explicit-offline", "stale"})

if __name__ == "__main__":
    unittest.main(verbosity=2)
