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


if __name__ == "__main__":
    unittest.main()
