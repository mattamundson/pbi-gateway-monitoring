"""Run separately against a read-only copy of the pipeline ledger."""
import argparse
import json
from pathlib import Path
import sqlite3
import time
from controls import missed, stale_layers

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("ledger", type=Path)
    parser.add_argument("layers", nargs="+")
    parser.add_argument("--interval", type=int, default=300)
    args = parser.parse_args()
    now = int(time.time())
    try:
        if args.ledger.suffix.lower() == ".json":
            stale = stale_layers(json.loads(args.ledger.read_text(encoding="utf-8")), args.layers, now, args.interval)
        else:
            db = sqlite3.connect(args.ledger.resolve().as_uri() + "?mode=ro", uri=True)
            stale = missed(db, args.layers, now, args.interval)
    except (OSError, ValueError, sqlite3.Error):
        print("MONITOR_UNAVAILABLE")
        raise SystemExit(3)
    if stale:
        print("MONITOR_STALE", *stale)
        raise SystemExit(2)
    print("MONITOR_OK")
