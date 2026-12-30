"""Drain closed collector files into an immutable local landing directory."""
import argparse
import csv
from datetime import datetime, timedelta
import io
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "notebooks"))
from gateway_bronze_lib import ENVELOPES, validate_envelope


def validate(name, data):
    kind = next((k for k in ENVELOPES if name.startswith(k + "_")), None)
    if not kind or not name.endswith(".json"):
        raise ValueError("unknown collector output")
    raw = data.decode("utf-8-sig")
    if kind == "MashupProcesses":
        rows = [json.loads(line) for line in raw.splitlines() if line.strip()]
    else:
        payload = json.loads(raw)
        rows = payload if kind == "gateway_logs" and isinstance(payload, list) else [payload]
        if not rows:
            raise ValueError("missing envelope")
    for row in rows:
        validate_envelope(kind, row)
        timestamp = datetime.fromisoformat(row["CollectedAtUtc"].replace("Z", "+00:00")
                                           if isinstance(row["CollectedAtUtc"], str) else "")
        if timestamp.utcoffset() != timedelta(0):
            raise ValueError("expected UTC collection time")
        for field in ("NicMetrics", "Events", "RefreshRecords"):
            if field in ENVELOPES[kind] and any(not isinstance(item, dict) for item in row[field]):
                raise ValueError("expected an array of records")
        if kind == "gateway_logs":
            reader = csv.reader(io.StringIO(row["RawCsvContent"].lstrip("\ufeff"), newline=""), strict=True)
            width = len(next(reader))
            if any(fields and len(fields) != width for fields in reader):
                raise ValueError("inconsistent CSV width")


def identity(data):
    return {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}


def atomic_write(path, data, replace=False):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        temp = Path(f.name)
        try:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            f.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        if replace:
            os.replace(temp, path)
        else:
            os.link(temp, path)  # Atomic create, including concurrent publishers.
    finally:
        temp.unlink(missing_ok=True)


class LocalSink:
    def __init__(self, root):
        root.mkdir(parents=True, exist_ok=True)
        self.root = root

    def inspect(self, name):
        path = self.root / name
        if path.is_symlink():
            raise ValueError("linked target")
        return identity(path.read_bytes()) if path.exists() else None

    def publish(self, name, data):
        atomic_write(self.root / name, data)


class BlobSink:
    """Injected Azure Blob container for an approved workspace, never used by the local CLI."""

    def __init__(self, container, lakehouse_id):
        from uuid import UUID
        self.container = container
        self.prefix = f"{UUID(lakehouse_id)}/Files/bronze_landing/"

    def inspect(self, name):
        try:
            download = self.container.get_blob_client(self.prefix + name).download_blob()
            digest = hashlib.sha256()
            size = 0
            for chunk in download.chunks():
                digest.update(chunk)
                size += len(chunk)
            return {"bytes": size, "sha256": digest.hexdigest()}
        except Exception as exc:
            if getattr(exc, "status_code", None) == 404:
                return None
            raise

    def publish(self, name, data):
        self.container.get_blob_client(self.prefix + name).upload_blob(data, overwrite=False)


def transfer(sink, name, data, expected, sleep):
    for attempt in range(4):
        try:
            seen = sink.inspect(name)
            if seen is None:
                sink.publish(name, data)
                seen_after = sink.inspect(name)
            else:
                seen_after = seen
            if expected != seen_after:
                raise ValueError("immutable destination mismatch")
            return "skipped" if seen else "published"
        except ValueError:
            raise
        except (TimeoutError, ConnectionError, FileExistsError):
            if attempt == 3:
                raise
        except Exception as exc:
            if getattr(exc, "status_code", None) not in (409, 412, 429, 503) or attempt == 3:
                raise OSError("remote operation failed") from exc
        sleep(2 ** attempt)


def drain(source, sink, node, *, now=time.time, sleep=time.sleep):
    import re
    if not re.fullmatch(r"[A-Za-z0-9-]{1,63}", node):
        raise ValueError("invalid stable node alias")
    state = source / "upload-state.json"
    if state.is_symlink():
        raise ValueError("linked state")
    if not source.is_dir():
        raise ValueError("missing source")
    manifest = json.loads(state.read_text()) if state.exists() else {}
    counts = dict(published=0, skipped=0, held=0, rejected=0)
    for path in sorted(source.glob("*.json")):
        if not any(path.name.startswith(k + "_") for k in ENVELOPES):
            continue  # Private collector state, config and unrelated files never leave.
        try:
            if path.is_symlink():
                raise ValueError("linked source")
            before = path.stat()
            if now() - before.st_mtime < 60:
                counts["held"] += 1
                continue
            data = path.read_bytes()
            after = path.stat()
            if before.st_mtime_ns != after.st_mtime_ns or len(data) != before.st_size:
                counts["held"] += 1
                continue
            validate(path.name, data)
            key = node.lower() + "/" + path.name
            fingerprint = identity(data)
            if manifest.get(key, fingerprint) != fingerprint:
                raise ValueError("mutated source")
            kind = next(k for k in ENVELOPES if path.name.startswith(k + "_"))
            name = kind + "_" + hashlib.sha256(key.encode()).hexdigest() + ".json"
            result = transfer(sink, name, data, fingerprint, sleep)
            if key not in manifest:
                manifest[key] = fingerprint
                atomic_write(state, json.dumps(manifest, sort_keys=True).encode(), replace=True)
            counts[result] += 1
        except (OSError, ValueError, TypeError, csv.Error) as exc:
            print(f"Rejected {path.name} ({type(exc).__name__})", file=sys.stderr)
            counts["rejected"] += 1
    return counts


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--node", required=True)
    args = parser.parse_args()
    if not args.source.is_dir() or args.source.resolve() == args.destination.resolve():
        parser.error("use a collector directory and a separate landing directory")
    result = drain(args.source, LocalSink(args.destination), args.node)
    print(json.dumps(result))
    sys.exit(1 if result["rejected"] else 0)
