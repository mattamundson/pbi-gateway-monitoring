"""[NET-NEW] Offline checks for generated report assets, keys and DAX references."""
import importlib.util
from graphlib import TopologicalSorter, CycleError
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

STARTER = Path(__file__).resolve().parents[1]
REPORT = STARTER / "report"
PROJECT = "Nexus_Gateway_Observatory"


def load(name):
    spec = importlib.util.spec_from_file_location(name, REPORT / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


model = load("build_dataset_tmdl")


class ReportContract(unittest.TestCase):
    def test_reproducible_outputs(self):
        with tempfile.TemporaryDirectory() as root:
            for script in ("build_dataset_tmdl.py", "build_report.py"):
                path = shutil.copy(REPORT / script, root)
                subprocess.run([sys.executable, path], check=True)
            for path in Path(root).rglob("*"):
                if path.is_file() and path.suffix != ".py":
                    target = REPORT / path.relative_to(root)
                    self.assertEqual(target.read_text(encoding="utf-8"), path.read_text(encoding="utf-8"), str(target))

    def test_relationship_grain(self):
        dimensions = {"Date": {"Date"}, "gold_dim_gateway": {"GatewayObjectId"}}
        for one, pk, many, fk in model.RELATIONSHIPS:
            self.assertIn(pk, dimensions[one])
            self.assertIn(fk, dict(model.SCHEMA[many]))
            if one == "Date":
                self.assertEqual(fk, "_partition_date", many)
        self.assertIn("entityName: gold_dim_gateway_current",
                      model.table_tmdl("gold_dim_gateway", model.SCHEMA["gold_dim_gateway"]))

    def test_layout_bounds_and_overlap(self):
        report = load("build_report")
        self.assertEqual(len(set(d for d, _, _ in report.PAGES)), len(report.PAGES))
        for name, job, visuals in report.PAGES:
            page = report.build_page(name, job, visuals)
            previous = []
            for v in page["visualContainers"]:
                x, y = v["x"], v["y"]
                right, bottom = x + v["width"], y + v["height"]
                self.assertTrue(0 <= x < right <= page["width"] and 0 <= y < bottom <= page["height"], name)
                for a,b,c,d in previous:
                    self.assertTrue(right <= a or bottom <= b or x >= c or y >= d, name)
                previous.append((x,y,right,bottom))

    def test_measure_dependencies(self):
        def checked(dax):
            chunks = re.split(r"^\[([^\]]+)\]\s*:=", re.sub(r"//.*", "", dax), flags=re.M)
            graph = {}
            for name, expr in zip(chunks[1::2], chunks[2::2]):
                self.assertNotIn(name, graph)
                graph[name] = set(re.findall(r"(?<![\w'])\[([^\]]+)\]",expr))
            for name, refs in graph.items():
                self.assertFalse(refs - graph.keys(), (name, refs - graph.keys()))
            return tuple(TopologicalSorter(graph).static_order())
        self.assertTrue(checked((STARTER / "semantic-model/measures.dax").read_text(encoding="utf-8")))
        with self.assertRaises(CycleError):
            checked("[A] := [B]\n[B] := [A]")
        with self.assertRaises(AssertionError):
            checked("[A] := [Missing]")

    def test_measure_references(self):
        dax = (STARTER / "semantic-model/measures.dax").read_text(encoding="utf-8")
        dax = re.sub(r"//.*", "", dax)
        names = set(re.findall(r"^\[([^\]]+)\]\s*:=", dax, re.M))
        for table, col in re.findall(r"\b((?:gold|silver)_\w+)\[([^\]]+)\]", dax):
            self.assertIn(col, dict(model.SCHEMA[table]), table)
        for page, _, visuals in load("build_report").PAGES:
            for visual, _, hint in visuals:
                if visual != "textbox":
                    for table, col in re.findall(r"\b((?:gold|silver)_\w+)\[([^\]]+)\]", hint):
                        self.assertIn(col, dict(model.SCHEMA[table]), page)
                    for name in re.findall(r"(?<!\w)\[([^\]]+)\]", hint):
                        self.assertIn(name, names, page)


if __name__ == "__main__":
    unittest.main()
