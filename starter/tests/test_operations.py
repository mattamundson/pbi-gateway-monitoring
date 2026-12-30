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

    def test_source_validates_entire_csv_and_utc_clock(self):
        header = "RequestId,QueryTrackingId,QueryExecutionEndTimeUTC\n"
        def send(csv, **changes):
            stage.validate("gateway_logs_1.json", json.dumps(dict(self.payload, RawCsvContent=csv, **changes)).encode())
        send(header)
        send(header + '"r\nx",t,2026-12-01T00:00:00Z\n')
        for broken in ('"open,t,2026', 'r,t', 'r,t,2026,extra'):
            with self.assertRaises((stage.csv.Error, ValueError)):
                send(header + broken)
        for bad in ("bogus", "2026-12-01T00:00:00", "2026-12-01T00:00:00-03:00"):
            with self.assertRaises(ValueError):
                send(header, CollectedAtUtc=bad)
        with self.assertRaises(ValueError):
            stage.validate("event_log_1.json", json.dumps(dict(self.common, Events=[None])).encode())

    def test_external_watchdog_consumes_snapshot_without_spark(self):
        import subprocess
        import time
        path = self.root / "heartbeat.json"
        def status(raw):
            path.write_text(raw)
            return subprocess.run([sys.executable, "-S", str(ROOT / "operations/watchdog.py"),
                                   str(path), "bronze"], capture_output=True).returncode
        for value, expected in [(int(time.time()), 0), (0, 2), (int(time.time()) + 3600, 2), ("1", 3)]:
            self.assertEqual(status(json.dumps({"version": 1, "success": {"bronze": value}})), expected)
        self.assertEqual(status("{"), 3)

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

    def test_remote_adapter_requires_create_only_and_verifies_chunks(self):
        from unittest.mock import Mock
        container = Mock()
        sink = stage.BlobSink(container, "11111111-1111-4111-8111-111111111111")
        blob = container.get_blob_client.return_value
        missing = OSError()
        missing.status_code = 404
        body = Mock()
        body.chunks.return_value = [b"ab", b"cd"]
        blob.download_blob.side_effect = [missing, body]
        self.assertEqual(stage.transfer(sink, "test.json", b"abcd", stage.identity(b"abcd"), self.fail), "published")
        blob.upload_blob.assert_called_once_with(b"abcd", overwrite=False)
        self.assertTrue(container.get_blob_client.call_args.args[0].endswith("/Files/bronze_landing/test.json"))
        failure = OSError()
        failure.status_code = 403
        blob.download_blob.side_effect = failure
        with self.assertRaises(OSError):
            stage.transfer(sink, "test.json", b"abcd", stage.identity(b"abcd"), self.fail)
        self.assertEqual(blob.upload_blob.call_count, 1)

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


import controls as c
import shadow as sh
import random


class Shadow(unittest.TestCase):
    def setUp(self):
        self.db = sh.connect()
        self.addCleanup(self.db.close)

    def test_inventory_handles_multiple_artifacts_without_accepting_unlocked_inputs(self):
        from inventory import python_pins
        prefix = "example==1.2.3"
        a, b = "a"*64, "b"*64
        first = prefix + " --hash=sha256:" + a
        for separator in (" ", " " + chr(92) + "\n  "):
            double = first + separator + "--hash=sha256:" + b
            self.assertEqual(list(python_pins(double)), [("example", "1.2.3", [a,b])])
        for invalid in (prefix, first[:-1], first+" --hash=sha256:xyz", first.replace("==", ">=")):
            with self.assertRaises(ValueError):
                list(python_pins(invalid))

    def test_fleet_manifest_scope_and_multiplicity(self):
        import fleet
        config = json.loads((ROOT/"config/fleet.sample.json").read_text())
        plan = fleet.manifest(config)
        self.assertEqual(len(plan["files"]), 11)
        self.assertNotIn("spoolPath", plan["hosts"]["gw-01"]["gateway"])
        self.assertIn("spoolPath", plan["hosts"]["gw-02"]["gateway"])
        config["clusters"][0]["hosts"] = [{"id":f"host-{i}"} for i in range(99)]
        self.assertEqual(len(fleet.hosts(config)),100)
        config["clusters"][1]["hosts"].append({"id":"host-1"})
        with self.assertRaises(ValueError):
            fleet.hosts(config)
        grants = {("a","lab","east")}
        self.assertTrue(fleet.visible("a",grants,"lab","east"))
        self.assertFalse(fleet.visible("a",grants,"other","east"))
        self.assertFalse(fleet.visible(None,grants,"lab","east"))
        old = [{"k":1},{"k":1},{"k":None}]
        new = [{"k":1,"added":True},{"k":None},{"k":2}]
        self.assertEqual(fleet.reconcile(old,new,["k"]), {"missing":1,"extra":1})

    def test_resume_and_transactional_replay(self):
        rule = "network-saturation"
        base, bad = sh.CASES[rule]
        with TemporaryDirectory() as folder:
            path = str(Path(folder)/"shadow.sqlite")
            db = sh.connect(path)
            self.assertEqual(sh.replay(db,rule,"host",[(0,bad),(300,bad)],300), [])
            db.close()
            db = sh.connect(path)
            try:
                out = sh.replay(db,rule,"host",[(300,bad),(600,bad)],300)
                self.assertEqual([t for t,_ in out],[600])
                self.assertEqual(sh.replay(db,rule,"host",[(600,bad)],300),out)
                self.assertEqual(sh.replay(db,rule,"host",[(900,bad)],300),[])
                for samples in [[(600,base)],[(150,bad)],[(1200,base),(1200,bad)]]:
                    with self.assertRaises(ValueError):
                        sh.replay(db,rule,"host",samples,300)
                self.assertEqual(db.execute("SELECT count(*) FROM observations").fetchone()[0],4)
                self.assertEqual(db.execute("SELECT count(*) FROM gold_alert_log").fetchone()[0],1)
            finally:
                db.close()

    def test_invalid_batch_cannot_publish_a_prefix(self):
        rule = "error-rate-spike"
        base, delta = sh.CASES[rule]
        for invalid in ["1", True, float("nan"), float("inf"), -1, 101, None]:
            with self.assertRaises(ValueError):
                sh.replay(self.db, rule, "x", [(0,base|delta),(300,dict(base,error_rate_pct=invalid))],300)
            self.assertEqual(self.db.execute("SELECT count(*) FROM gold_alert_log").fetchone()[0],0)
        self.assertEqual(len(sh.replay(self.db,"gateway-offline","x",
            [(0,dict(status_current="Offline",heartbeat_age_minutes=None))],300)),1)

    def test_rules_and_replay(self):
        first = sh.simulate(self.db)
        self.assertEqual(first, sh.simulate(self.db))
        self.assertEqual(first["credential-drift"]["simulated_seconds_from_first_breach"], 1800)
        self.assertEqual(self.db.execute("SELECT count(*) FROM gold_alert_log").fetchone()[0], 7)
        rule = "network-saturation"
        base, delta = sh.CASES[rule]
        bad = base | delta
        self.assertFalse(sh.replay(self.db, rule, "b", [(0,bad),(300,base),(600,bad),(1200,bad),(1500,bad)], 300))
        key = first[rule]["alert_id"]
        with self.assertRaises(ValueError):
            sh.verdict(self.db, key, "TP", "unconfirmed", "absent")
        sh.verdict(self.db, key, "FP", "false signal")
        with self.assertRaises(ValueError):
            sh.verdict(self.db, key, "FP", "duplicate")
        stats = sh.score(self.db, rule, 0, 40*86400)
        self.assertEqual(stats["precision"]["rate"], 0)
        self.assertIsNone(stats["recall"])
        self.assertFalse(stats["canary_review"])
        alert = self.db.execute("SELECT * FROM gold_alert_log WHERE alert_id=?", (key,)).fetchone()
        packet = c.explain(alert, sh.RULES[rule])
        self.assertEqual(packet["root_cause"], "unconfirmed")
        self.assertNotIn("resolution_notes", packet)

    def test_independent_denominator_and_wilson_gates(self):
        rule = "gateway-offline"
        for i in range(201):
            self.db.execute("INSERT INTO incidents VALUES(?,?,?,?,?)", (str(i),rule,"a",i,"ticket"))
            if i < 200:
                key = sh.fire(self.db, rule, "a", i, {})
                sh.verdict(self.db, key, "TP", "reviewed", str(i))
        def evaluate(days, complete=True):
            return sh.score(self.db, rule, 0, days*86400, complete=complete)
        self.assertFalse(evaluate(29)["canary_review"])
        self.assertFalse(evaluate(31, False)["canary_review"])
        self.assertTrue(evaluate(31)["human_action_review"])
        self.assertEqual(evaluate(31)["recall"]["rate"], 200/201)
        self.assertLess(sh.interval(30,30)["lower"], .98)
        sh.fire(self.db, rule, "a", 201, {})
        self.assertFalse(evaluate(31)["canary_review"])
        self.assertEqual(evaluate(31)["overdue"], 1)

    def test_gap_protocol_and_percentiles(self):
        rows = [dict(matched=True), dict(wider_match=True, item="x"), dict(item="x"),
                dict(workspace="off"), {}, dict(workspace="on", item="y", wider_match=False)]
        result = sh.classify(rows, {"x":"Paginated","y":"SemanticModel"}, {"off":False,"on":True})
        self.assertEqual(result["eligible_item_share"], .5)
        self.assertEqual(result["query_match_rate"], 1/6)
        self.assertEqual(set(result["breakdown"]), {"MATCH","TIMING","TRUE_GAP","MONITORING_OFF","UNKNOWN","SUSPECT_BUG"})
        self.assertIsNone(sh.classify([], {}, {})["query_match_rate"])
        baseline = list(sh.calibrate(("a", "cpu", i) for i in range(1,101)))
        self.assertEqual([baseline[0][k] for k in ("p1","p50","p90","p99")], [1,50,90,99])

    def test_separate_watchdog_treats_absent_layer_as_stale(self):
        import subprocess
        with TemporaryDirectory() as root:
            ledger = str(Path(root)/"gateway-ops.sqlite")
            def run(*args):
                return subprocess.run([sys.executable, "-S", *map(str, args)], capture_output=True, text=True)
            job = run(ROOT/"operations/shadow.py", "--db", ledger, "simulate")
            self.assertEqual(job.returncode, 0, job.stderr)
            self.assertEqual(run(ROOT/"operations/watchdog.py", ledger, "simulation").returncode, 0)
            self.assertEqual(run(ROOT/"operations/watchdog.py", ledger, "absent").returncode, 2)

    def test_monitor_failure_and_slo(self):
        c.run_layer(self.db, "1", "silver", [1], list, lambda: 10)
        with self.assertRaises(ZeroDivisionError):
            c.run_layer(self.db, "2", "silver", [1], lambda _: 1/0, lambda: 900)
        self.assertEqual(c.missed(self.db, ["silver","gold"],909), ["gold"])
        self.assertEqual(c.missed(self.db, ["silver"],910), ["silver"])
        self.assertEqual(self.db.execute("SELECT status FROM _pipeline_run_log WHERE run_id='2'").fetchone()[0], "failed")
        status = c.slo([10]*99+[None], [20]*19+[50], [5,6])
        self.assertEqual((status["windows_remaining"],status["latency_p95"],status["delivery_misses"]), (0,20,1))

    def test_layer_policies_and_seeded_invariants(self):
        good = dict(id=1, time=50, schema_ok=True)
        self.assertEqual(c.bronze_gate([good,{}], 100, [20]*7), ([good],[{}],["volume","schema_or_freshness"]))
        rng = random.Random(42)
        for _ in range(100):
            keys = [("request", str(i)) for i in range(rng.randint(1,50))]
            rows = [dict(key=k,node="a") for k in keys]
            rng.shuffle(rows)
            self.assertEqual(c.silver_gate(rows,keys,{"a"}),rows)
            with self.assertRaises(ValueError):
                c.silver_gate(rows+[rng.choice(rows)],keys,{"a"})
            self.assertFalse(lib.cast_error_columns({"v":rng.choice([None, "", str(rng.randint(-999,999))])}, ["v"], []))
        a = dict(group="a",queries=2,errors=2,free_pct=100)
        b = dict(group="b",queries=1,errors=2,free_pct=0)
        incomplete = dict(a, errors=None)
        self.assertEqual(c.gold_gate([incomplete], {"a":2}), ([], [incomplete], ["a"]))
        self.assertEqual(c.gold_gate([a,b],dict(a=2,b=1,c=2)), ([a],[b],["b","c"]))

    def test_fleet_batch_replay_and_rolling_forecast(self):
        import rehearsal
        result = rehearsal.run()
        self.assertEqual((result["stored"], result["observations"]), (700, 4200))
        self.assertEqual(result["spool"], dict(forecast_bin=75, reactive_bin=81, lead_minutes=30))
        self.assertIsNone(rehearsal.compare_spool([30]*86)["forecast_bin"])
        ramp = [90-i for i in range(86)]
        ramp[70] = None
        self.assertIsNone(rehearsal.compare_spool(ramp)["lead_minutes"])
        rule = rehearsal.shadow.RULES["spool-disk-forecast-low"]
        self.assertFalse(rule["enabled"])
        self.assertIn("05_spool_forecast.kql", rule["source_object"])
        self.assertIn("30-minute", rule["transition"])
        self.assertEqual(rule["condition"], "min_forecast_free_gb < 10")
        self.assertEqual(rehearsal.shadow.RULES["spool-disk-critical-remediate"]["condition"], "FreeSpacePct < 5")
        changed = dict(rule, autonomous=not rule["autonomous"])
        self.assertEqual(rehearsal.controls.drift([rule], [changed]), [rule["name"]])

    def test_stream_drift_forecast_and_inert_action_policy(self):
        for _ in range(2):
            c.stream(self.db, "a","cpu","evt",0,30)
        self.assertEqual(self.db.execute("SELECT count(*) FROM stream").fetchone()[0],1)
        with self.assertRaises(ValueError):
            c.stream(self.db,"a","cpu","evt",0,99)
        rules = list(sh.RULES.values())
        self.assertFalse(c.drift(rules,reversed(rules)))
        self.assertEqual(c.drift(rules,[dict(rules[0],enabled=False)]+rules[1:]), ["gateway-offline"])
        self.assertIsNone(c.forecast([None]*72))
        free = [84-i for i in range(72)]
        self.assertGreater(free[-1],10)
        self.assertLess(c.forecast(free),10)
        self.assertEqual(c.forecast([20]*72),20)
        for _ in range(1000):
            self.assertEqual(c.rehearse("restart-gateway", approved=True, reviewed=True), ["suppressed"])
        for action, options, expected in [
                ("restart-gateway", dict(reviewed=True,approved=True,maintenance=True), "suppressed"),
                ("credentials", {}, "denied"), ("restart-gateway", {}, "escalate"),
                ("restart-gateway", dict(reviewed=True), "expired"),
                ("retry-stage", dict(reviewed=True,approved=True,attempts=3), "escalate"),
                ("retry-stage", dict(reviewed=True,approved=True), "escalate"),
                ("retry-stage", dict(reviewed=True,approved=True,verified=True), "simulated-recovery")]:
            self.assertEqual(c.rehearse(action, stop=False, **options)[-1],expected)


if __name__ == "__main__":
    unittest.main()
