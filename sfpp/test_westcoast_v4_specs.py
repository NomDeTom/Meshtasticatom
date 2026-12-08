"""The v4 campaign specs parse and name existing topology files."""
import json
import unittest
from pathlib import Path

from . import campaign

ROOT = Path(__file__).resolve().parent
SPECS = ("westcoast-v4-fit.json", "westcoast-v4-bracket.json",
         "westcoast-v4-checks.json", "westcoast-v4-sense.json",
         "westcoast-v4-7xx.json")


class Specs(unittest.TestCase):
    def test_the_fit_spec_has_the_position_and_cell_flags(self):
        fit = json.loads((ROOT / "campaigns" / "westcoast-v4-fit.json").read_text())
        base = fit["base"]
        for flag in ("--no-position-floor", "--no-position-relay-dedup",
                     "--topology-inclusion"):
            self.assertIn(flag, base)
        for cell in ("k-1", "k-2", "k-3", "k-4", "sense-off-k2", "sense-2x-k2"):
            self.assertIn(cell, fit["cells"])

    def test_each_v4_spec_parses(self):
        parser = campaign.build_parser()
        for name in SPECS:
            spec = json.loads((ROOT / "campaigns" / name).read_text(encoding="utf-8"))
            for cell_args in spec["cells"].values():
                parsed = parser.parse_args(spec["base"] + cell_args)
                self.assertEqual(parsed.hours, 6.0)
                self.assertEqual(parsed.warmup_hours, 1.0)
                self.assertEqual(parsed.preset, "MEDIUM_FAST")
                self.assertTrue((ROOT.parent / parsed.topology_file).is_file(),
                                parsed.topology_file)


class SimValiditySpec(unittest.TestCase):
    def test_v5_and_relay_control_arms_parse(self):
        name = "westcoast-sim-validity.json"
        spec = json.loads((ROOT / "campaigns" / name).read_text(encoding="utf-8"))
        self.assertEqual(set(spec["arms"]), {"v5-k05", "relayrole-k05"})
        self.assertEqual(spec["seeds"], [7, 11, 13])
        parser = campaign.build_parser()
        for cell_args in spec["arms"].values():
            parsed = parser.parse_args(spec["base"] + cell_args)
            self.assertTrue((ROOT.parent / parsed.topology_file).is_file(),
                            parsed.topology_file)


if __name__ == "__main__":
    unittest.main()
