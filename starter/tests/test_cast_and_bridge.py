#!/usr/bin/env python3
"""
test_cast_and_bridge.py  |  Label: [NET-NEW]  |  Spark-free (Tier 1)

Covers the two pure-code MVP items:
  U14 — validate the portable numeric cast diagnostics. The required Spark
        suite exercises the typed notebook parser, including null sentinels.
  M6  — capacity_metrics_xmla response normalization: executeQueries JSON
        (keys like "Capacities[Capacity Id]" / "[CU_s]") maps to the
        gold_capacities schema, tolerant of table-prefix/rename drift.
No Spark, no network (requests is monkeypatched).
"""
import importlib.util
import os
import sys
import types

NB = os.path.join(os.path.dirname(__file__), "..", "notebooks")


def _load(mod_file, name):
    spec = importlib.util.spec_from_file_location(name, os.path.join(NB, mod_file))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _run_u14():
    lib = _load("gateway_bronze_lib.py", "cast_lib")
    for raw, expected in [("N/A", ["value"]), ("3.14", []), ("", []), (None, [])]:
        assert lib.cast_error_columns({"value": raw}, long_cols=[], double_cols=["value"]) == expected
    return 4


def _run_m6():
    br = _load("04_capacity_bridge.py", "capacity_bridge")

    # Monkeypatch a fake requests.post returning an executeQueries-shaped payload.
    fake_payload = {"results": [{"tables": [{"rows": [
        {"Capacities[Capacity Id]": "cap-1", "Capacities[Capacity Name]": "Finance",
         "Capacities[Region]": "East US", "Capacities[SKU]": "F16",
         "TimePoints[Date]": "2026-07-01", "[CU_s]": 1800000.0},
        {"Capacities[Capacity Id]": "cap-2", "Capacities[Capacity Name]": "Ops",
         "Capacities[Region]": "West US", "Capacities[SKU]": "F8",
         "TimePoints[Date]": "2026-07-01", "[CU_s]": 900000.0},
    ]}]}]}

    class _Resp:
        def raise_for_status(self): pass
        def json(self): return fake_payload

    fake_requests = types.SimpleNamespace(post=lambda *a, **k: _Resp())
    br.requests = fake_requests
    br._REQUESTS = True

    rows = br.bridge_capacity_metrics_xmla(dataset_id="ds-guid", token="tok")
    assert len(rows) == 2, rows
    r0 = rows[0]
    assert r0["CapacityId"] == "cap-1" and r0["CapacityName"] == "Finance"
    assert r0["Region"] == "East US" and r0["Sku"] == "F16"
    assert r0["cu_seconds"] == 1800000.0, "CU_s must map to cu_seconds"
    assert r0["_partition_date"] == "2026-07-01"
    # schema matches gold_capacities / TMDL columns
    assert set(r0.keys()) == {"CapacityId", "CapacityName", "Region", "Sku",
                              "cu_seconds", "_partition_date"}
    # guardrails: missing dataset/token raise clearly
    try:
        br.bridge_capacity_metrics_xmla(dataset_id="", token="tok"); assert False
    except ValueError:
        pass
    # Even HTTP 200 can contain partial data alongside an application error.
    for fake_payload in [
        {"results": [{"error": {"code":"incomplete"}, "tables":[{"rows":[r0]}]}]},
        {"results": [{"tables":[{}]}]},
        {"results": [{"tables":[{"rows":[{"[Date]":"2026-07-01"}]}]}]},
    ]:
        try:
            br.bridge_capacity_metrics_xmla(dataset_id="ds-guid", token="tok")
        except ValueError:
            continue
        raise AssertionError("An incomplete response must not replace the snapshot")
    fake_payload = {"results":[{"tables":[{"rows":[]}]}]}
    assert br.bridge_capacity_metrics_xmla(dataset_id="ds-guid", token="tok") == []
    return 6


if __name__ == "__main__":
    try:
        u14 = _run_u14()
        print(f"PASS: U14 cast quarantine ({u14} checks)")
        m6 = _run_m6()
        print(f"PASS: M6 executeQueries normalization ({m6} checks)")
        print(f"RESULT: ALL PASSED ({u14 + m6} checks)")
    except AssertionError as e:
        print(f"FAIL: {e}"); sys.exit(1)
