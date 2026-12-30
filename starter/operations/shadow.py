"""Local shadow ledger. Never contacts Activator or dispatches an action."""
import argparse
from collections import Counter, defaultdict
import hashlib
import json
import math
from pathlib import Path
import sqlite3

RULE_FILE = Path(__file__).resolve().parents[1] / "alerting/activator-rules.json"
RULES = {r["name"]: r for r in json.loads(RULE_FILE.read_text(encoding="utf8"))["rules"]}
# Each healthy sample sits at the inclusive safe boundary.
CASES = {
    "gateway-offline": (dict(status_current="Live", heartbeat_age_minutes=10), dict(heartbeat_age_minutes=11)),
    "spool-disk-critical-remediate": (dict(FreeSpacePct=5), dict(FreeSpacePct=4)),
    "mashup-container-runaway": (dict(peak_working_set_mb=6000), dict(peak_working_set_mb=6001)),
    "error-rate-spike": (dict(error_rate_pct=25, query_count_5min=11), dict(error_rate_pct=26)),
    "credential-drift": (dict(StatusSource="probe", Status="Live"), dict(Status="Offline")),
    "network-saturation": (dict(network_utilization_pct_avg=80), dict(network_utilization_pct_avg=81)),
    "schema-drift": (dict(severity="added"), dict(severity="missing")),
}
DEBOUNCE = {"credential-drift": 3, "network-saturation": 3}


def connect(path=":memory:"):
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.executescript("""
    CREATE TABLE IF NOT EXISTS gold_alert_log(
      alert_id TEXT PRIMARY KEY, rule_name TEXT NOT NULL, entity_key TEXT NOT NULL,
      fired_at_utc INTEGER NOT NULL, condition_values TEXT NOT NULL,
      verdict TEXT DEFAULT 'pending' CHECK(verdict IN ('pending','TP','FP')),
      resolution_notes TEXT, incident_id TEXT UNIQUE);
    CREATE TABLE IF NOT EXISTS observations(
      rule_name TEXT, entity_key TEXT, observed INTEGER, payload TEXT NOT NULL,
      policy TEXT NOT NULL, streak INTEGER NOT NULL, alert_id TEXT,
      PRIMARY KEY(rule_name, entity_key, observed));
    CREATE TABLE IF NOT EXISTS incidents(
      id TEXT PRIMARY KEY, rule_name TEXT NOT NULL, entity_key TEXT NOT NULL,
      observed_at_utc INTEGER NOT NULL, source_ref TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS stream(
      event_id TEXT PRIMARY KEY, body TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS _pipeline_run_log(
      run_id TEXT, layer TEXT, status TEXT, rows_in INTEGER, rows_out INTEGER,
      started_at INTEGER, ended_at INTEGER, PRIMARY KEY(run_id,layer));
    """)
    return db


def fire(db, rule, entity, timestamp, values):
    with db:
        return _fire(db, rule, entity, timestamp, values)


def _fire(db, rule, entity, timestamp, values):
    key = hashlib.sha256(json.dumps([rule, entity, timestamp]).encode()).hexdigest()
    payload = json.dumps(values, sort_keys=True, allow_nan=False)
    db.execute("INSERT OR IGNORE INTO gold_alert_log VALUES(?,?,?,?,?,'pending',NULL,NULL)",
               (key, rule, entity, timestamp, payload))
    if db.execute("SELECT condition_values FROM gold_alert_log WHERE alert_id=?", (key,)).fetchone()[0] != payload:
        raise ValueError("conflicting event replay")
    return key


def verdict(db, key, label, note, incident=None):
    if not note.strip() or label not in ("TP", "FP") or bool(incident) != (label == "TP"):
        raise ValueError("record an independent incident for each true positive")
    with db:
        if incident and not db.execute("""
            SELECT 1 FROM incidents i JOIN gold_alert_log a
              ON i.rule_name=a.rule_name AND i.entity_key=a.entity_key
            WHERE a.alert_id=? AND i.id=? AND abs(i.observed_at_utc-a.fired_at_utc)<=3600
        """, (key, incident)).fetchone():
            raise ValueError("unmatched incident")
        if db.execute("""UPDATE gold_alert_log SET verdict=?,resolution_notes=?,incident_id=?
                         WHERE alert_id=? AND verdict='pending'""", (label, note, incident, key)).rowcount != 1:
            raise ValueError("unknown or already reviewed alert")


def interval(k, n):
    if not n:
        return None
    z = 1.959963984540054
    p = k / n
    center = (p + z*z/(2*n)) / (1 + z*z/n)
    half = z * math.sqrt(p*(1-p)/n + z*z/(4*n*n)) / (1 + z*z/n)
    return {"rate": p, "lower": max(0, center-half), "upper": min(1, center+half)}


def score(db, rule, start, end, *, complete=False):
    """Fixed [start,end) cohort. Require independently audited observation coverage."""
    if end <= start or rule not in RULES:
        raise ValueError("invalid evaluation window")
    params = (rule, start, end)
    alerts = db.execute("""SELECT * FROM gold_alert_log WHERE rule_name=?
                           AND fired_at_utc>=? AND fired_at_utc<?""", params).fetchall()
    incidents = {r[0] for r in db.execute("""SELECT id FROM incidents WHERE rule_name=?
                  AND observed_at_utc>=? AND observed_at_utc<?""", params)}
    counts = Counter(a["verdict"] for a in alerts)
    tp = counts["TP"]
    matched = {a["incident_id"] for a in alerts if a["verdict"] == "TP"} & incidents
    precision = interval(tp, tp+counts["FP"])
    recall = interval(len(matched), len(incidents))
    ready = (complete and end-start >= 30*86400 and len(alerts) >= 30 and not counts["pending"]
             and len(matched) == tp and bool(recall) and RULES[rule].get("enabled", True))
    eligible = ready and precision["lower"] >= .80 and recall["lower"] >= .90
    return dict(precision=precision, recall=recall, unmatched_incidents=len(incidents)-len(matched),
                pending=counts["pending"], overdue=sum(a["verdict"] == "pending" and
                end-a["fired_at_utc"] >= 86400 for a in alerts), canary_review=eligible,
                human_action_review=eligible and precision["lower"] >= .98)


def _validate_values(expected, values):
    if not isinstance(values, dict) or values.keys() != expected.keys():
        raise ValueError("invalid observation columns")
    for name, example in expected.items():
        value = values[name]
        if name == "heartbeat_age_minutes" and value is None:
            continue
        if isinstance(example, str):
            valid = isinstance(value, str) and bool(value.strip())
        else:
            valid = (type(value) in (int, float) and math.isfinite(value) and value >= 0
                     and ("pct" not in name.lower() or value <= 100)
                     and (name != "query_count_5min" or type(value) is int))
        if not valid:
            raise ValueError(f"invalid observation value for {name}")


def replay(db, rule, entity, samples, cadence):
    """Commit an ordered batch atomically. Exact overlaps replay the original decisions."""
    if (rule not in CASES or not RULES[rule].get("enabled", True)
            or type(cadence) is not int or cadence <= 0 or not isinstance(entity, str) or not entity.strip()):
        raise ValueError("invalid entity, rule or cadence")
    healthy, _ = CASES[rule]
    threshold = DEBOUNCE.get(rule, 1)
    policy = json.dumps([RULES[rule]["condition"], threshold, cadence])
    sql = "SELECT (" + RULES[rule]["condition"] + ") FROM (SELECT " + ", ".join(
        "? AS " + k for k in healthy) + ")"
    emitted, previous = [], None
    db.execute("SAVEPOINT replay_batch")
    try:
        tail = db.execute("""SELECT observed,streak,policy FROM observations
                             WHERE rule_name=? AND entity_key=? ORDER BY observed DESC LIMIT 1""",
                          (rule,entity)).fetchone()
        if tail and tail["policy"] != policy:
            raise ValueError("policy changed, use a separate evaluation ledger")
        last, streak = (tail["observed"],tail["streak"]) if tail else (None,0)
        for timestamp, values in samples:
            if type(timestamp) is not int or (previous is not None and timestamp <= previous):
                raise ValueError("observations must be strictly ordered UTC seconds")
            previous = timestamp
            _validate_values(healthy, values)
            payload = json.dumps(values, sort_keys=True, allow_nan=False)
            if last is not None and timestamp <= last:
                seen = db.execute("""SELECT payload,alert_id FROM observations
                                     WHERE rule_name=? AND entity_key=? AND observed=?""",
                                  (rule,entity,timestamp)).fetchone()
                if not seen or seen["payload"] != payload:
                    raise ValueError("late or conflicting observation requires a separate replay")
                if seen["alert_id"]:
                    emitted.append((timestamp,seen["alert_id"]))
                continue
            if last is None or timestamp-last != cadence:
                streak = 0
            matches = db.execute(sql, [values[k] for k in healthy]).fetchone()[0]
            streak = streak+1 if matches else 0
            key = None
            if streak == threshold:
                key = _fire(db, rule, entity, timestamp, values)
                emitted.append((timestamp,key))
            db.execute("INSERT INTO observations VALUES (?,?,?,?,?,?,?)",
                       (rule,entity,timestamp,payload,policy,streak,key))
            last = timestamp
    except BaseException:
        db.execute("ROLLBACK TO replay_batch")
        raise
    finally:
        db.execute("RELEASE replay_batch")
    return emitted


def simulate(db):
    if set(CASES) != {k for k,r in RULES.items() if r.get("enabled", True)}:
        raise ValueError("each enabled rule needs a simulation")
    result = {}
    for rule, (base, delta) in CASES.items():
        cadence = 900 if rule == "credential-drift" else 300
        sequence = [base] + [base | delta]*4 + [base]
        alerts = replay(db, rule, "synthetic-01", [(i*cadence, v) for i,v in enumerate(sequence)], cadence)
        if len(alerts) != 1 or alerts[0][0] != cadence*DEBOUNCE.get(rule, 1):
            raise AssertionError(rule)
        result[rule] = dict(simulated_seconds_from_first_breach=alerts[0][0]-cadence, alert_id=alerts[0][1])
    return result


def calibrate(samples):
    grouped = defaultdict(list)
    for host, metric, value in samples:
        if not math.isfinite(value):
            raise ValueError("nonfinite baseline")
        grouped[host, metric].append(value)
    for (host, metric), values in sorted(grouped.items()):
        values.sort()
        yield dict(host=host, metric=metric, n=len(values), **{
            f"p{q}": values[math.ceil(q*len(values)/100)-1] for q in (1,50,90,99)})


def classify(rows, inventory, monitored):
    """Input inventory maps only routed item IDs to canonical kinds."""
    excluded = {"DataflowGen1", "Paginated"}
    counts = Counter()
    for row in rows:
        kind = inventory.get(row.get("item"))
        coverage = monitored.get(row.get("workspace"))
        if row.get("matched"):
            label = "MATCH"
        elif row.get("wider_match"):
            label = "TIMING"
        elif kind in excluded:
            label = "TRUE_GAP"
        elif coverage is False:
            label = "MONITORING_OFF"
        elif not kind or coverage is not True or row.get("wider_match") is not False:
            label = "UNKNOWN"
        else:
            label = "SUSPECT_BUG"
        counts[label] += 1
    total = counts.total()
    return dict(query_count=total, query_match_rate=counts["MATCH"]/total if total else None,
                routed_item_count=len(inventory), eligible_item_share=(
                    sum(k not in excluded for k in inventory.values())/len(inventory)
                    if inventory and all(inventory.values()) else None), breakdown=dict(counts))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default=":memory:")
    commands = parser.add_subparsers(dest="mode", required=True)
    commands.add_parser("simulate")
    commands.add_parser("pending")
    ingest = commands.add_parser("replay")
    ingest.add_argument("file", type=Path)
    incident = commands.add_parser("incident")
    incident.add_argument("id")
    incident.add_argument("rule", choices=RULES)
    incident.add_argument("entity")
    incident.add_argument("time", type=int)
    incident.add_argument("reference")
    review = commands.add_parser("review")
    review.add_argument("id")
    review.add_argument("label", choices=("TP", "FP"))
    review.add_argument("note")
    review.add_argument("--incident")
    report = commands.add_parser("score")
    report.add_argument("rule", choices=RULES)
    report.add_argument("start", type=int)
    report.add_argument("end", type=int)
    args = parser.parse_args()
    if args.db == ":memory:" and args.mode != "simulate":
        parser.error("specify --db for a persistent local ledger")
    db = connect(args.db)
    if args.mode == "simulate":
        from controls import run_layer
        from uuid import uuid4
        result = run_layer(db, str(uuid4()), "simulation", CASES, lambda _: simulate(db))
        print(json.dumps(result, indent=2))
    elif args.mode == "replay":
        batch = json.loads(args.file.read_text())
        print(json.dumps(replay(db, batch["rule"], batch["entity"], batch["samples"], batch["cadence"])))
    elif args.mode == "pending":
        for row in db.execute("SELECT * FROM gold_alert_log WHERE verdict='pending'"):
            print(json.dumps(dict(row)))
    elif args.mode == "incident":
        with db:
            db.execute("INSERT INTO incidents VALUES(?,?,?,?,?)",
                       (args.id, args.rule, args.entity, args.time, args.reference))
    elif args.mode == "review":
        verdict(db, args.id, args.label, args.note, args.incident)
    else:
        print(json.dumps(score(db, args.rule, args.start, args.end), indent=2))


if __name__ == "__main__":
    main()
