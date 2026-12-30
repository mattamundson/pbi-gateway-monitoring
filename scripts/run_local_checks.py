#!/usr/bin/env python3
"""Run synthetic repository checks locally. No service sign-in or deployment."""
import argparse
import os
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
QUICK = (
    "starter/tests/test_operations.py",
    "starter/tests/test_reference_ingest.py",
    "scripts/render_tasklist.py --check",
    "starter/tests/test_tasklist.py",
    "starter/tests/test_report_contract.py",
    "starter/tests/generate_synthetic_logs.py",
    "starter/tests/test_required_checks.py",
    "starter/tests/test_parser.py",
    "starter/tests/test_tenant_extract.py",
    "starter/tests/test_tenant_api_contracts.py",
    "starter/tests/test_tenant_doctor.py",
    "starter/tests/test_cast_and_bridge.py",
    "starter/tests/test_medallion_integrity.py",
    "starter/tests/validate_alert_rules.py",
    "starter/tests/test_health_alert_contract.py",
    "starter/tests/test_alert_rule_validator.py",
    "starter/alerting/generate_rules_md.py --check",
    "starter/notebooks/tenant_doctor.py",
    "starter/notebooks/00_tenant_extract.py",
    "starter/notebooks/01a_tenant_silver_gold.py",
    "starter/notebooks/04_capacity_bridge.py",
    "starter/tests/test_mock_deployment.py",
)
SPARK = (
    "starter/tests/test_parser_spark.py",
    "starter/deploy/run_local_smoke.py",
    "starter/tests/test_tenant_spark.py",
    "starter/tests/test_medallion_spark.py",
    "starter/tests/test_gateway_regressions.py",
    "starter/tests/test_tenant_delta_chain.py",
    "starter/tests/validate_pipeline_sim.py",
)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--spark", action="store_true", help="Also run JDK 17, Spark and Delta checks")
    parser.add_argument("--portable", action="store_true", help="Also run Linux mock collectors and lint")
    args = parser.parse_args()
    if args.portable and not sys.platform.startswith("linux"):
        parser.error("--portable requires Linux. For Windows use Run-WindowsCollectorValidation.ps1")
    if sys.flags.optimize or os.getenv("PYTHONOPTIMIZE"):
        parser.error("Enable Python assertions before running checks")

    env = {**os.environ, "TENANT_EXTRACT_MOCK": "1", "TENANT_DOCTOR_MOCK": "1",
           "CAPACITY_BRIDGE_MODE": "mock", "GATEWAYMON_AUTORUN": "0", "TZ": "UTC"}
    for name in ("CONFIG_PATH", "FORCE_JSON_LANDING", "GATEWAYMON_LANDING_ROOT",
                 "GATEWAYMON_LAKEHOUSE_ROOT", "GATEWAYMON_TABLE_FORMAT", "PYTHONPATH"):
        env.pop(name, None)
    count = 0

    def run(argv, **overrides):
        nonlocal count
        print(f"\nRunning {' '.join(argv)}", overrides.get("GATEWAYMON_REGRESSION_FORMAT", ""), flush=True)
        subprocess.run(argv, cwd=ROOT, env={**env, **overrides}, check=True)
        count += 1

    with tempfile.TemporaryDirectory(prefix="gateway_checks_") as tmp:
        env.update(BRONZE_LANDING_PATH=str(Path(tmp) / "bronze"), GOLD_LANDING_PATH=str(Path(tmp) / "gold"))
        for command in QUICK:
            run([sys.executable, "-S", *command.split()], FORCE_JSON_LANDING="1")
        if args.portable:
            run(["pwsh", "-NoProfile", "-File", "scripts/lint.ps1", "-FailOnWarning"])
            for lane in ("CoreCollectors", "MockedDiskSpool", "MockedWindowsCommands"):
                run(["pwsh", "-NoProfile", "-File", f"starter/tests/portable/Run-{lane}.ps1"])
        if args.spark:
            for command in SPARK:
                if command.endswith("test_gateway_regressions.py"):
                    for fmt in ("delta", "parquet"):
                        run([sys.executable, command], GATEWAYMON_REGRESSION_FORMAT=fmt)
                else:
                    run([sys.executable, command])
    print(f"Passed {count} local commands. Hosted CI and native Windows are separate.")


if __name__ == "__main__":
    main()
