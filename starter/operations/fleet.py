"""Render an offline collector deployment manifest and migration comparison."""
import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path, PureWindowsPath
import re

STARTER = Path(__file__).resolve().parents[1]


def alias(value):
    if not isinstance(value, str) or not re.fullmatch("[a-z0-9-]{1,63}", value):
        raise ValueError("require lowercase host, workspace and cluster aliases")
    return value


def hosts(config):
    if config["schemaVersion"] != 1 or not config["clusters"]:
        raise ValueError("empty or incompatible fleet")
    result, seen = {}, set()
    for group in config["clusters"]:
        cluster = alias(group["id"])
        workspace = alias(group["workspace"])
        if cluster in seen or not group["hosts"]:
            raise ValueError("duplicate or empty cluster")
        seen.add(cluster)
        for item in group["hosts"]:
            host = alias(item["id"])
            if host in result:
                raise ValueError("host belongs to multiple groups")
            settings = config["defaults"] | item.get("overrides", {})
            if not settings.get("outputPath") or set(settings) - {"outputPath","spoolPath","logPath"}:
                raise ValueError("unexpected config")
            for path in settings.values():
                location = PureWindowsPath(path)
                if not location.is_absolute() or ".." in location.parts or not re.fullmatch("[A-Za-z]:", location.drive):
                    raise ValueError("expected absolute local drive path")
            result[host] = dict(cluster=cluster, workspace=workspace, gateway=settings)
    return result


def manifest(config):
    files = sorted((STARTER/"collectors").glob("*.ps1")) + [STARTER/"config/collector-modules.json"]
    if sum(f.name.startswith(("Collect-", "Get-GatewayInventory")) for f in files) != 7:
        raise ValueError("collector bundle incomplete")
    return dict(version=(STARTER.parent/"VERSION").read_text().strip(), hosts=hosts(config),
                files={f.relative_to(STARTER).as_posix(): hashlib.sha256(f.read_bytes()).hexdigest()
                       for f in files})


def visible(principal, grants, workspace, cluster):
    """Reference authorization decision for test fixtures only."""
    return bool(principal and workspace and cluster and (principal,workspace,cluster) in grants)


def reconcile(before, after, columns):
    """Compare the prior projection, including duplicate multiplicity."""
    if not columns:
        raise ValueError("empty migration projection")
    def bag(rows):
        return Counter(json.dumps([r[k] for k in columns], sort_keys=True, allow_nan=False) for r in rows)
    a, b = bag(before), bag(after)
    return {"missing": (a-b).total(), "extra": (b-a).total()}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inventory", type=Path, nargs="?", default=STARTER/"config/fleet.sample.json")
    args = parser.parse_args()
    print(json.dumps(manifest(json.loads(args.inventory.read_text())), sort_keys=True, indent=2))
