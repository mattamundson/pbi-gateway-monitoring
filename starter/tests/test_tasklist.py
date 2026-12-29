"""Fail-closed tests for the repository-contained roadmap generator."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
GENERATOR = ROOT / "scripts" / "render_tasklist.py"
LEDGER = ROOT / "docs" / "roadmap_tasks.json"


class RoadmapGeneratorTests(unittest.TestCase):
    def run_check(self, ledger, output, check=True):
        cmd = [sys.executable, str(GENERATOR), "--ledger", str(ledger), "--output", str(output)]
        if check:
            cmd.append("--check")
        return subprocess.run(cmd, capture_output=True, text=True).returncode

    def test_reproducible_and_stale_output_fails(self):
        with tempfile.TemporaryDirectory() as root:
            target = Path(root) / "tasklist.md"
            self.assertEqual(self.run_check(LEDGER, target, check=False), 0)
            self.assertEqual(target.read_text(), (ROOT / "docs" / "TASKLIST.md").read_text())
            self.assertEqual(self.run_check(LEDGER, target), 0)
            target.write_text("stale")
            self.assertNotEqual(self.run_check(LEDGER, target), 0)

    def test_missing_ledger_and_duplicate_task_fail(self):
        with tempfile.TemporaryDirectory() as root:
            target = Path(root) / "tasklist.md"
            ledger = Path(root) / "ledger.json"
            self.assertNotEqual(self.run_check(ledger, target, check=False), 0)
            data = json.loads(LEDGER.read_text())
            data["tasks"][-1]["id"] = data["tasks"][0]["id"]
            ledger.write_text(json.dumps(data))
            self.assertNotEqual(self.run_check(ledger, target, check=False), 0)


if __name__ == "__main__":
    unittest.main()
