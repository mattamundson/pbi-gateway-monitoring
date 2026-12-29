"""Run separately against a read-only copy of the pipeline ledger."""
import argparse
from pathlib import Path
import sqlite3
import time
from controls import missed

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("ledger", type=Path)
    parser.add_argument("layers", nargs="+")
    parser.add_argument("--interval", type=int, default=300)
    args = parser.parse_args()
    db = sqlite3.connect(args.ledger.resolve().as_uri() + "?mode=ro", uri=True)
    stale = missed(db, args.layers, int(time.time()), args.interval)
    if stale:
        print("MONITOR_STALE", *stale)
        raise SystemExit(2)
    print("MONITOR_OK")
