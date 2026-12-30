#!/usr/bin/env python3
"""Generate a reproducible reviewer-facing roadmap from the committed ledger."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
LEDGER = REPO / "docs" / "roadmap_tasks.json"
OUTPUT = REPO / "docs" / "TASKLIST.md"
STATUSES = {"verified-complete", "offline-verified", "partial", "externally-blocked",
            "human-review", "deferred", "superseded"}


def render(ledger: Path) -> str:
    data = json.loads(ledger.read_text(encoding="utf-8"))
    tasks = data["tasks"]
    phases = data["phases"]
    ids = [task["id"] for task in tasks]
    if set(ids) != {f"T{i}" for i in range(1, 51)} or len(ids) != 50:
        raise ValueError("Roadmap must contain exactly one of each task T1–T50")
    for task in tasks:
        if (task["status"] not in STATUSES or not 0 <= task["phase"] < len(phases)
                or not task["title"] or not task["evidence"]):
            raise ValueError(f"Invalid roadmap task: {task['id']}")
    out = ["# Implementation task list", "",
           "> Generated from [roadmap_tasks.json](roadmap_tasks.json). Regenerate with",
           "> `python scripts/render_tasklist.py`. The historical project roadmap is",
           "> not the portfolio graduation gate; see [Engineering review](ENGINEERING-REVIEW.md).", "",
           "See [offline acceptance](OFFLINE-ACCEPTANCE.md) and [release gates](../VALIDATED.md).", "",
           "**verified-complete** meets the task’s stated repository acceptance test.",
           "**offline-verified** passes a bounded fixture or reference check.",
           "**partial** has outstanding implementation or integration work.",
           "**externally-blocked** needs an environment or independent observation.",
           "**human-review** needs an operator decision or sign-off.",
           "**deferred** has an explicit trigger. **superseded** requires replacement evidence.", "",
           "These are separate categories. Passing offline tests does not certify deployment.", "",
           "| Status | Tasks |", "|---|---:|"]
    for status in sorted(STATUSES):
        out.append(f"| {status} | {sum(t['status'] == status for t in tasks)} |")
    for phase, title in enumerate(phases):
        out.extend(["", f"## Phase {phase} — {title}", "",
                    "| Task | Status | Evidence / boundary |", "|---|---|---|"])
        for task in sorted((t for t in tasks if t["phase"] == phase), key=lambda t: int(t["id"][1:])):
            text = task["title"].replace("|", r"\|")
            evidence = task["evidence"].replace("|", r"\|")
            out.append(f"| {task['id']} {text} | {task['status']} | {evidence} |")
    return "\n".join(out) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--ledger", type=Path, default=LEDGER)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args()
    try:
        result = render(args.ledger)
        if args.check:
            if args.output.read_text(encoding="utf-8") != result:
                raise ValueError("Generated tasklist is stale")
        else:
            args.output.write_text(result, encoding="utf-8", newline="\n")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"[FAIL] {exc}")
        return 1
    print("[OK] Roadmap task list", "in sync" if args.check else "generated")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
