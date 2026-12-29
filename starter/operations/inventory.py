"""Declared direct package inventory, excluding platform, runtime and binary transitives."""
import json
from pathlib import Path
import re
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[2]


def inventory():
    items = []

    def component(kind, name, version, digest=None):
        data = dict(type="library", name=name, version=version, purl=f"pkg:{kind}/{name}@{version}")
        if digest:
            data["hashes"] = [{"alg": "SHA-256", "content": digest}]
        items.append(data)

    for line in (ROOT / "requirements-dev.txt").read_text().splitlines():
        if not line or line.startswith("#"):
            continue
        match = re.fullmatch(r"([\w.-]+)==([\d.]+) --hash=sha256:([0-9a-f]{64})", line)
        if not match:
            raise ValueError("unlocked Python package")
        component("pypi", *match.groups())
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
