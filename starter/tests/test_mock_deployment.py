"""Exercise every tenant deployment code cell with isolated synthetic inputs."""
import json
import os
from pathlib import Path
import tempfile
from unittest.mock import patch

STARTER = Path(__file__).resolve().parents[1]


def main():
    notebook = json.loads((STARTER / "deploy/Deploy_TenantExtract.ipynb").read_text(encoding="utf-8"))
    with tempfile.TemporaryDirectory(prefix="gateway_mock_") as tmp, patch.dict(os.environ, {
        "TENANT_EXTRACT_MOCK": "1", "TENANT_DOCTOR_MOCK": "1",
        "CAPACITY_BRIDGE_MODE": "mock", "FORCE_JSON_LANDING": "1",
        "EXTRACT_RESPECT_CONFIG_FLAGS": "",
        "BRONZE_LANDING_PATH": str(Path(tmp) / "bronze"),
        "GOLD_LANDING_PATH": str(Path(tmp) / "gold"),
        "NB_DIR": str(STARTER / "notebooks"),
        "CONFIG_PATH": str(STARTER / "config/config.sample.json"),
    }):
        context = {}
        for index, cell in enumerate(notebook["cells"]):
            if cell["cell_type"] == "code":
                exec(compile("".join(cell["source"]), f"cell{index}", "exec"), context)
        if context["gold_counts"] != {"gold_inventory": 4, "gold_activities": 24, "gold_refreshables": 6}:
            raise AssertionError("Unexpected tenant snapshot row counts")
        if context["cap_rows"] != 60 or context["_verdict"]["verdict"] != "READY":
            raise AssertionError("Tenant preflight or capacity bridge failed")
        if any(row["status"] != "PASS" for row in context["_verdict"]["results"]):
            raise AssertionError("Mock preflight must exercise every enabled feed")
    print("Deploy_TenantExtract mock chain OK")


if __name__ == "__main__":
    main()
