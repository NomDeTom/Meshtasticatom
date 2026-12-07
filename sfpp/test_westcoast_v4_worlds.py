"""The v4 worlds load, carry their flags, and pass the guard."""
import json
import unittest
from pathlib import Path

from . import topology_real as TR
from . import world_guard as WG

ROOT = Path(__file__).resolve().parent / "worlds"
WORLDS = ("297_westcoast-v4", "534_westcoast-v4",
          "297_westcoast-v4-sense-off", "297_westcoast-v4-sense-2x",
          "297_westcoast-v4-listing-target",
          "311_westcoast-v4-1", "555_westcoast-v4-1")


class Worlds(unittest.TestCase):
    def test_all_load_with_the_v4_fields(self):
        for name in WORLDS:
            path = ROOT / name / f"{name}-topology.json"
            scenario = TR.load_topology(path)
            self.assertEqual(scenario.schema, "sfpp-topology-v4")
            self.assertTrue(scenario.observers)
            self.assertTrue(scenario.link_availability)
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertTrue(all(link.get("snr_source") != "default"
                                for link in data["links"]))
            for node in data["nodes"]:
                self.assertTrue(node.get("role_source"))
                self.assertTrue(node.get("position_source"))
                self.assertTrue(node.get("height_source"))
                self.assertIn("observer", node)
                self.assertIn("holdout", node)
            for link in data["links"]:
                self.assertTrue(link.get("provenance"))
                if link.get("synthesised") or link.get("imputed"):
                    self.assertTrue(link.get("provenance"))

    def test_the_sense_variants(self):
        base = json.loads((ROOT / "297_westcoast-v4" /
                           "297_westcoast-v4-topology.json").read_text())["sense"]
        off = json.loads((ROOT / "297_westcoast-v4-sense-off" /
                          "297_westcoast-v4-sense-off-topology.json").read_text())["sense"]
        double = json.loads((ROOT / "297_westcoast-v4-sense-2x" /
                             "297_westcoast-v4-sense-2x-topology.json").read_text())["sense"]
        self.assertEqual(off, [])
        self.assertGreater(len(base), 0)
        self.assertGreater(len(double), len(base))

    def test_the_world_guard_passes(self):
        self.assertEqual(WG.problems(ROOT), [])


if __name__ == "__main__":
    unittest.main()
