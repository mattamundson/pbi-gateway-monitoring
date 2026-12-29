#!/usr/bin/env python3
"""CI checks must fail, not report success, when their prerequisites are missing."""
import os
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = (
    "starter/tests/test_parser_spark.py",
    "starter/deploy/run_local_smoke.py",
    "starter/tests/test_tenant_spark.py",
    "starter/tests/test_medallion_spark.py",
    "starter/tests/validate_pipeline_sim.py",
)


class RequiredChecks(unittest.TestCase):
    def test_unavailable_runtime_cannot_pass_a_required_check(self):
        # -S excludes third-party packages even on a Spark-ready machine.
        # The synthetic fixtures are created by the preceding CI step.
        self.assertTrue(list((ROOT / "starter/tests/synthetic_out").glob("*.csv")),
                        "Generate the synthetic fixtures first so the parser reaches its runtime check")
        env = dict(os.environ)
        env.pop("JAVA_HOME", None)
        env.pop("PYTHONPATH", None)
        env["CI"] = "true"
        for script in SCRIPTS:
            with self.subTest(script=script):
                proc = subprocess.run([sys.executable, "-S", script], cwd=ROOT,
                                      env=env, text=True, capture_output=True, timeout=30)
                self.assertNotEqual(proc.returncode, 0,
                                    f"Missing test prerequisites were reported as success:\n{proc.stdout}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
