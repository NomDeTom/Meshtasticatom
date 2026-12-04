"""The anonymised observed US MediumFast world loads as a topology and carries no private evidence."""

import json
import math
import unittest
from pathlib import Path

from . import topology_real as TR
from . import world_guard as WG

WORLD = Path(__file__).resolve().parent / "worlds" / "westcoast-mesh-observed-anon"
PROVENANCE = "anonymised observed world, US MediumFast mesh, keyed rigid transform"


class ObservedUsMediumFastWorld(unittest.TestCase):
    def setUp(self):
        self.path = WORLD / "westcoast-mesh-observed-anon-topology.json"
        self.data = json.loads(self.path.read_text(encoding="utf-8"))

    def test_it_loads_as_a_topology(self):
        scenario = TR.load_topology(self.path)
        self.assertEqual(len(scenario.points), self.data["node_count"])
        self.assertEqual(len(scenario.links), len(self.data["links"]))
        self.assertGreater(len(scenario.links), 0)
        self.assertEqual(scenario.link_reference_preset, "MEDIUM_FAST")

    def test_it_is_recentred_on_the_centroid(self):
        xs = [node["x"] for node in self.data["nodes"]]
        ys = [node["y"] for node in self.data["nodes"]]
        self.assertLess(math.hypot(sum(xs) / len(xs), sum(ys) / len(ys)), 1.0)

    def test_every_link_names_two_nodes(self):
        count = self.data["node_count"]
        for link in self.data["links"]:
            self.assertTrue(0 <= link["a"] < count)
            self.assertTrue(0 <= link["b"] < count)
            self.assertNotEqual(link["a"], link["b"])

    def test_every_link_is_listed_both_ways(self):
        # The sim fills rssi[i][j] only for the directed entries listed and follows those
        # neighbours, so a one-way list fragments the mesh; the uk-mesh-region lists both directions.
        directed = {(link["a"], link["b"]) for link in self.data["links"]}
        self.assertEqual(len(directed), len(self.data["links"]))
        for a, b in directed:
            self.assertIn((b, a), directed)

    def test_it_carries_no_ids_or_names(self):
        forbidden = {"id", "node_id", "name", "long_name", "short_name", "hw_model"}
        for node in self.data["nodes"]:
            self.assertFalse(forbidden & set(node), sorted(forbidden & set(node)))

    def test_the_world_guard_passes(self):
        self.assertEqual(WG.problems(WORLD), [])

    def test_the_provenance_line_is_the_neutral_one(self):
        text = (WORLD / "README.md").read_text(encoding="utf-8").strip()
        self.assertEqual(text, PROVENANCE)


if __name__ == "__main__":
    unittest.main()
