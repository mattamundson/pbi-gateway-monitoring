"""Offline acceptance controls. No remote clients or remediation executors."""
from collections import Counter
import hashlib
import json
import math
import statistics
import time


def run_layer(db, run_id, layer, rows, transform, clock=time.time):
    start = int(clock())
    with db:
        db.execute("INSERT INTO _pipeline_run_log VALUES (?,?, 'running',?,NULL,?,NULL)",
                   (run_id, layer, len(rows), start))
    status, count = "failed", None
    try:
        result = transform(rows)
        count = len(result)
        status = "success"
        return result
    finally:
        with db:
            db.execute("""UPDATE _pipeline_run_log SET status=?, rows_out=?, ended_at=?
                          WHERE run_id=? AND layer=?""", (status, count, int(clock()), run_id, layer))


def missed(db, layers, now, interval=300):
    if interval <= 0:
        raise ValueError("interval must be positive")
    last = dict(db.execute("""SELECT layer, max(ended_at) FROM _pipeline_run_log
                              WHERE status='success' GROUP BY layer"""))
    return stale_layers({"version": 1, "success": last}, layers, now, interval)


def stale_layers(snapshot, layers, now, interval=300):
    if interval <= 0 or not isinstance(snapshot, dict) or snapshot.get("version") != 1:
        raise ValueError("invalid interval or snapshot format")
    last = snapshot.get("success")
    if not isinstance(last, dict) or any(type(t) is not int or t < 0 for t in last.values()):
        raise ValueError("invalid success times")
    return [layer for layer in layers if layer not in last or
            not 0 <= now - last[layer] < 3*interval]


def bronze_gate(rows, now, history):
    if len(history) != 7 or any(n < 0 for n in history):
        raise ValueError("seven daily counts required")
    median = statistics.median(history)
    alerts = [] if median/2 <= len(rows) <= 2*median else ["volume"]
    good, quarantine = [], []
    for row in rows:
        valid = (bool(row.get("id")) and row.get("schema_ok") is True and
                 isinstance(row.get("time"), (int,float)) and 0 <= now-row["time"] <= 600)
        (good if valid else quarantine).append(row)
    if quarantine:
        alerts.append("schema_or_freshness")
    return good, quarantine, alerts


def silver_gate(rows, expected, nodes):
    # Keys represent one execution, not RequestId alone.
    actual = Counter(r.get("key") for r in rows)
    if (any(not k or not all(k) or n != 1 for k,n in actual.items()) or
            actual != Counter(expected) or any(r.get("node") not in nodes for r in rows)):
        raise ValueError("silver grain, coverage or node reference violated")
    return rows


def gold_gate(rows, silver_counts):
    counts = Counter(r.get("group") for r in rows)
    good, quarantine = [], []
    for row in rows:
        key = row.get("group")
        ok = (key in silver_counts and counts[key] == 1 and
              isinstance(row.get("queries"), int) and row["queries"] == silver_counts[key] and
              isinstance(row.get("errors"), int) and isinstance(row.get("free_pct"), (float,int)) and
              0 <= row.get("errors", -1) <= row["queries"] and
              0 <= row.get("free_pct", -1) <= 100)
        (good if ok else quarantine).append(row)
    return good, quarantine, sorted(set(silver_counts) - {r["group"] for r in good})


def slo(heartbeat_minutes, pipeline_minutes, delivery_minutes):
    def ordered(seq):
        if any(t < 0 or not math.isfinite(t) for t in seq):
            raise ValueError("invalid elapsed time")
        return sorted(seq)
    latency = ordered(pipeline_minutes)
    delivery = ordered(delivery_minutes)
    failures = sum(t is None or not 0 <= t <= 10 for t in heartbeat_minutes)
    total = len(heartbeat_minutes)
    return dict(freshness=1-failures/total if total else None,
                windows_remaining=total//100-failures if total else None,
                latency_p95=latency[math.ceil(.95*len(latency))-1] if latency else None,
                delivery_misses=sum(t > 5 for t in delivery) if delivery else None)


def stream(db, host, source, record_id, at, value):
    """Simulate an immutable event and detect conflicting redelivery."""
    if source not in {"cpu", "spool", "heartbeat"} or not host or not record_id or not math.isfinite(value):
        raise ValueError("unrecognized event")
    key = hashlib.sha256(json.dumps([host, source, record_id]).encode()).hexdigest()
    body = json.dumps(dict(version=1, node=host, metric=source, observed_at=at, value=value), sort_keys=True)
    with db:
        db.execute("INSERT OR IGNORE INTO stream VALUES(?,?)", (key, body))
        if db.execute("SELECT body FROM stream WHERE event_id=?", (key,)).fetchone()[0] != body:
            raise ValueError("conflicting stream event")
    return key


def drift(expected, observed):
    def normalized(rules):
        values = {}
        for r in rules:
            if r["name"] in values:
                raise ValueError("duplicate rule")
            values[r["name"]] = (r.get("enabled", True), r["source_table"], r["condition"],
                                 r.get("grouping"), r.get("transition"), r.get("tier"), r["action"],
                                 r.get("autonomous"), r.get("source_object"))
        return values
    a, b = normalized(expected), normalized(observed)
    return sorted(key for key in a.keys() | b.keys() if a.get(key) != b.get(key))


def forecast(free_gb):
    """Reference trend for 72 contiguous five-minute observations, no missing bins."""
    if len(free_gb) != 72 or any(x is None or not math.isfinite(x) or x < 0 for x in free_gb):
        return None
    slope, intercept = statistics.linear_regression(range(72), free_gb)
    return min(intercept + slope*i for i in range(72, 78))


def explain(alert, rule):
    # Exclude operator notes, user IDs, message text and arbitrary payload fields.
    if alert["rule_name"] != rule["name"]:
        raise ValueError("rule mismatch")
    return dict(alert_id=alert["alert_id"], observed_at=alert["fired_at_utc"],
                table=rule["source_table"], predicate=rule["condition"],
                root_cause="unconfirmed", next_step="Check independent host or operator evidence")


def rehearse(action, *, stop=True, maintenance=False, reviewed=False, approved=False,
             attempts=0, verified=False):
    """Pure transition model. A proposed action is never invoked."""
    if stop or maintenance:
        return ["suppressed"]
    if action not in {"retry-stage", "restart-mashup", "restart-gateway"}:
        return ["denied"]
    if not reviewed or attempts not in range(3):
        return ["escalate"]
    if not approved:
        return ["await-approval", "expired"]
    return ["would-request", "verify", "simulated-recovery" if verified else "escalate"]
