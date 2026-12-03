"""The campaign results writer: one deterministic campaign-results.json from a fixed directory."""

import json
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
