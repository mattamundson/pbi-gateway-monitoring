"""Declared direct package inventory, excluding platform, runtime and binary transitives."""
import json
from pathlib import Path
import re
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[2]


def python_pins(text):
    """Keep all wheel and source hashes associated with each pinned release."""
    for raw in text.replace(chr(92) + "\n", " ").splitlines():
        parts = raw.split()
        if not parts or parts[0].startswith("#"):
            continue
        match = re.fullmatch(r"([\w.-]+)==(\d+(?:\.\d+)*)", parts[0])
        if not match or len(parts) < 2:
            raise ValueError("unlocked Python package")
        hashes = set()
        for token in parts[1:]:
            if not re.fullmatch(r"--hash=sha256:[0-9a-f]{64}", token):
                raise ValueError("invalid artifact hash")
            hashes.add(token.split(":")[1])
        yield match[1], match[2], sorted(hashes)


def inventory():
    items = []

    def component(kind, name, version, digests=None):
        data = dict(type="library", name=name, version=version, purl=f"pkg:{kind}/{name}@{version}")
        if digests:
            data["hashes"] = [{"alg": "SHA-256", "content": digest} for digest in digests]
        items.append(data)

    for name, version, digests in python_pins((ROOT / "requirements-dev.txt").read_text()):
        component("pypi", name, version, digests)
    lock = json.loads((ROOT / "starter/config/collector-modules.json").read_text())
    for row in lock["Gateway"] + lock["PowerBI"]:
        component("generic", row["Name"], row["Version"])
    component("generic", "Pester", lock["Pester"])
    lint = (ROOT / "scripts/lint.ps1").read_text(encoding="utf-8-sig")
    component("generic", "PSScriptAnalyzer", re.search(r"\$version = \[version\]'([\d.]+)'", lint)[1])
    for pkg in ET.parse(ROOT / "starter/tests/KqlCheck/KqlCheck.csproj").iter("PackageReference"):
        component("nuget", pkg.attrib["Include"], pkg.attrib["Version"])
    return dict(bomFormat="CycloneDX", specVersion="1.5", version=1, components=items)


if __name__ == "__main__":
    print(json.dumps(inventory(), indent=2))
