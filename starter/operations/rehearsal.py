"""Offline fleet replay, forecast comparison and rule drift. No clients or actions."""
import argparse
import json
from pathlib import Path

import controls
import shadow


def fleet(db, hosts=100):
    """Exercise the same ledger twice, splitting the first pass mid-breach."""
    results = {}
    for rule, (healthy, changed) in sorted(shadow.CASES.items()):
        cadence = 900 if rule == "credential-drift" else 300
        samples = list(enumerate([healthy] + [healthy | changed] * 4 + [healthy]))
        samples = [(t * cadence, row) for t, row in samples]
        identities = set()
        for i in range(hosts):
            host = f"fixture-{i:03d}"
            first = shadow.replay(db, rule, host, samples[:3], cadence)
            second = shadow.replay(db, rule, host, samples[3:], cadence)
            full = shadow.replay(db, rule, host, samples, cadence)
            if len(full) != 1 or first + second != full:
                raise ValueError("split replay diverged from complete replay")
            identities.add(full[0][1])
        if len(identities) != hosts:
            raise ValueError("alert identities collided across hosts")
        results[rule] = len(identities)
    return results


def compare_spool(free_gib):
    """Rolling origin. At each step only the last 72 completed bins are visible."""
    predicted = reactive = None
    for i in range(71, len(free_gib)):
        observed = free_gib[i]
        if observed is not None and observed * 100 / 200 < 5:
            reactive = i
            break
        projection = controls.forecast(free_gib[i-71:i+1])
        if predicted is None and projection is not None and projection < 10:
            predicted = i
    return dict(forecast_bin=predicted, reactive_bin=reactive,
                lead_minutes=None if predicted is None or reactive is None else (reactive-predicted)*5)


def run():
    db = shadow.connect()
    try:
        counts = fleet(db)
        return dict(synthetic=True, hosts=100, alert_counts=counts,
                    stored=db.execute("SELECT count(*) FROM gold_alert_log").fetchone()[0],
                    observations=db.execute("SELECT count(*) FROM observations").fetchone()[0],
                    spool=compare_spool([90-i for i in range(86)]))
    finally:
        db.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--compare", type=Path, help="offline JSON in the repository rule format")
    args = parser.parse_args()
    if args.compare:
        other = json.loads(args.compare.read_text(encoding="utf-8"))
        changed = controls.drift(shadow.RULES.values(), other["rules"])
        print(json.dumps({"changed_rules": changed}))
        return int(bool(changed))
    print(json.dumps(run(), indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
