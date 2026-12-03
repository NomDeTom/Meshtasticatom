"""The campaign results writer: one deterministic campaign-results.json from a fixed directory."""

import json
import shutil
import tempfile
import unittest
from pathlib import Path

from . import results_view as RV

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "sfpp" / "fixtures" / "results_view"


class Writer(unittest.TestCase):
    def test_write_produces_the_results_file_not_a_page(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out"
            path, figures = RV.write(FIXTURE, out)
            self.assertEqual(path.name, "campaign-results.json")
            self.assertEqual(path, out / "campaign-results.json")
            self.assertEqual(figures, [])
            self.assertFalse((out / "view.html").exists())
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(data["schema"], RV.RESULTS_SCHEMA)

    def test_regenerating_gives_the_same_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            first, _ = RV.write(FIXTURE, Path(tmp) / "one")
            second, _ = RV.write(FIXTURE, Path(tmp) / "two")
            self.assertEqual(first.read_bytes(), second.read_bytes())

    def test_the_command_writes_the_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out"
            self.assertEqual(RV.main([str(FIXTURE), "--out", str(out)]), 0)
            self.assertTrue((out / "campaign-results.json").exists())

    def test_a_no_sfpp_arm_marked_baseline_is_still_a_role(self):
        # The bench marks a --baseline run with "baseline": true, so the no-SF++ arm's own results
        # carry it too. That flag must not turn the arm into a paired off control and drop it.
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "in"
            shutil.copytree(FIXTURE, source)
            for path in (source / "N").glob("*.json"):
                result = json.loads(path.read_text(encoding="utf-8"))
                # The bench shape: `baseline` is a bool and the report's own baseline is beside it.
                result["report_baseline"] = result.get("baseline")
                result["baseline"] = True
                path.write_text(json.dumps(result), encoding="utf-8")
            out = Path(tmp) / "out"
            path, _figures = RV.write(source, out)
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(data["roles"]["no_sfpp"], ["N"])
            self.assertIn("N", data["cells"]["quiet"]["metrics"]["delivery_ratio"]["arms"])
