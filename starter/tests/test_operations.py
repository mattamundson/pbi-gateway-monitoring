"""Offline tests using temporary, synthetic data only."""
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "operations"))
import stage
import gateway_bronze_lib as lib


class Handoff(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.sink = stage.LocalSink(self.root / "landing")
        self.common = dict(CollectedAtUtc="2026-12-01T00:00:00Z", GatewayHostName="gw")
        self.payload = dict(self.common, LogType="QueryExecution", SourceFileName="closed.csv",
                            RawCsvContent="\ufeffRequestId,QueryTrackingId,QueryExecutionEndTimeUTC\nr,t,2026-12-01T00:00:00Z\n")

    def put(self, name, value):
        path = self.root / (name + "_1.json")
        path.write_text(json.dumps(value))
        os.utime(path, (1, 1))
        return path

    def run_drain(self, now=21601, node="a"):
        self.waits = []
        return stage.drain(self.root, self.sink, node, now=lambda: now, sleep=self.waits.append)

    def test_contract_export_and_rename(self):
        self.assertEqual(json.loads((ROOT / "schemas/bronze_contract.json").read_text()),
                         dict(common=["CollectedAtUtc"], headers=lib.REQUIRED_HEADERS, envelopes=lib.ENVELOPES))
        self.payload["RawCsvContent"] = self.payload["RawCsvContent"].replace("RequestId", "RequestTypo")
        with self.assertRaisesRegex(ValueError, "header"):
            lib.validate_envelope("gateway_logs", self.payload)
        self.put("gateway_logs", [self.payload])
        self.assertEqual(self.run_drain()["rejected"], 1)
        self.assertFalse(list(self.sink.root.iterdir()))

    def test_backfill_replay_host_isolation_and_conflict(self):
        self.put("gateway_logs", [self.payload])
        for name, fields in dict(network_metrics=dict(NicMetrics=[]), event_log=dict(Events=[]),
                                 gateway_inventory=dict(Inventory=[]), disk_spool=dict(DiskInfo=None),
                                 refresh_history=dict(RefreshRecords=[]),
                                 MashupProcesses=dict(HostName="gw", ProcessId=1),
                                 collector_health=dict(CollectorName="disk", Status="OK")).items():
            self.put(name, {**self.common, **fields})
        self.put("pending_event_log", {"private": True})
        self.assertEqual(self.run_drain(now=20)["held"], 8)
        self.assertEqual(self.run_drain()["published"], 8)
        self.assertEqual(self.run_drain()["skipped"], 8)
        self.assertEqual(self.run_drain(node="b")["published"], 8)
        path = next(self.sink.root.glob("gateway_logs_*"))
        path.write_bytes(b"x" * path.stat().st_size)
        self.assertEqual(sum(self.run_drain(node=n)["rejected"] for n in ("a", "b")), 1)
        self.assertEqual(len(list(self.sink.root.iterdir())), 16)

    def test_lost_ack_and_transient_failures(self):
        self.put("gateway_logs", [self.payload])
        publish = self.sink.publish

        def flaky(name, data):
            if len(self.waits) < 2:
                exc = OSError()
                exc.status_code = [429, 503][len(self.waits)]
                raise exc
            publish(name, data)
            raise TimeoutError

        self.sink.publish = flaky
        self.assertEqual(self.run_drain()["skipped"], 1)
        self.assertEqual(self.waits, [1, 2, 4])
        self.assertEqual(len(list(self.sink.root.iterdir())), 1)


if __name__ == "__main__":
    unittest.main()
