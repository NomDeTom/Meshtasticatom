"""The anonymised calibrated uk-mesh-region world sits beside the flat observed world.

The calibrated world keeps the flat world's nodes, roles, positions and link set and replaces only
the recorded fill's SNR with the selected distance-band fill, so it is a second world rather than a
replacement. This checks that the pair stays a pair and that the calibrated file passes the guard.
"""

import json
import unittest
from pathlib import Path

from . import topology_real as TR
from . import world_guard as WG

WORLDS = Path(__file__).resolve().parent / "worlds"
FLAT = WORLDS / "uk-mesh-region-observed-anon"
CAL = WORLDS / "uk-mesh-region-calibrated-anon"
NAME = "uk-mesh-region-calibrated-anon"


class CalibratedUkMeshRegionWorld(unittest.TestCase):
    def setUp(self):
        self.path = CAL / f"{NAME}-topology.json"
        self.data = json.loads(self.path.read_text(encoding="utf-8"))
        self.flat = json.loads(
            (FLAT / "uk-mesh-region-observed-anon-topology.json").read_text(encoding="utf-8")
        )
        self.flat_links = {(link["a"], link["b"]): link for link in self.flat["links"]}
        self.cal_links = {(link["a"], link["b"]): link for link in self.data["links"]}

    def test_it_loads_as_a_topology(self):
        scenario = TR.load_topology(self.path)
        self.assertEqual(len(scenario.points), self.data["node_count"])
        self.assertEqual(len(scenario.links), len(self.data["links"]))
        self.assertEqual(scenario.link_reference_preset, "NARROW_SLOW")

    def test_it_sits_beside_the_flat_world_with_the_same_nodes(self):
        self.assertEqual(self.data["nodes"], self.flat["nodes"])
        self.assertEqual(self.data["node_count"], self.flat["node_count"])
        self.assertEqual(self.data["preset"], self.flat["preset"])
        self.assertEqual(self.data["region"], self.flat["region"])

    def test_only_the_recorded_fill_and_the_maintainer_measurements_change(self):
        self.assertEqual(set(self.cal_links), set(self.flat_links))
        changed = [
            key
            for key in self.flat_links
            if self.flat_links[key]["snr"] != self.cal_links[key]["snr"]
        ]
        # The 1118 recorded fill directions, less the 4 that the maintainer measured, plus
        # the other 4 maintainer directions that were already measured: 1122 changed.
        self.assertEqual(len(changed), 1122)
        fill = [key for key in changed if self.cal_links[key]["snr_source"] == "fill-distance_band"]
        self.assertEqual(len(fill), 1114)
        maintainer = [
            key for key in changed if self.cal_links[key]["snr_source"] == "maintainer-2026-12-04"
        ]
        self.assertEqual(len(maintainer), 8)
        measured = [key for key, link in self.flat_links.items() if link["snr_source"] == "raw"]
        self.assertEqual(len(measured), 94)
        kept = [key for key in measured if self.cal_links[key]["snr"] == self.flat_links[key]["snr"]]
        self.assertEqual(len(kept), 90)

    def test_the_maintainer_measured_links(self):
        expected = {
            (23, 88): (7.5, 33),
            (88, 23): (-5.6, 9),
            (55, 26): (2.9, 19924),
            (26, 55): (7.3, 20),
            (26, 5): (-5.3, 185),
            (5, 26): (-4.4, 19144),
            (33, 89): (12.0, 26),
            (89, 33): (11.6, 7),
        }
        for key, (snr, samples) in expected.items():
            link = self.cal_links[key]
            self.assertEqual(link["kind"], "measured")
            self.assertEqual(link["snr_source"], "maintainer-2026-12-04")
            self.assertAlmostEqual(link["snr"], snr, places=3)
            self.assertEqual(link["samples"], samples)

    def test_the_unmapped_maintainer_links_are_not_added(self):
        for key in ((126, 128), (128, 126), (128, 23), (23, 128)):
            self.assertNotIn(key, self.cal_links)

    def test_the_maintainer_metadata_is_indices_only(self):
        meta = self.data["observed"]["maintainer_snr_2026_12_04"]
        self.assertEqual(meta["excluded_from_fit"], [126, 128])
        self.assertEqual(len(meta["measured"]), 4)
        self.assertEqual(len(meta["not_in_world"]), 2)
        for row in meta["measured"] + meta["not_in_world"]:
            self.assertIsInstance(row["a"], int)
            self.assertIsInstance(row["b"], int)
            self.assertNotIn("label", row)

    def test_the_schedule_meta_matches_the_topology(self):
        import hashlib

        meta = json.loads(
            (CAL / f"{NAME}-schedule.meta.json").read_text(encoding="utf-8")
        )
        digest = hashlib.sha256(self.path.read_bytes()).hexdigest()
        self.assertEqual(meta["topology"]["sha256"], digest)
        self.assertEqual(meta["topology"]["path"], f"sfpp/worlds/{NAME}/{NAME}-topology.json")

    def test_every_link_is_listed_both_ways(self):
        directed = {(link["a"], link["b"]) for link in self.data["links"]}
        self.assertEqual(len(directed), len(self.data["links"]))
        for a, b in directed:
            self.assertIn((b, a), directed)

    def test_the_schedule_matches_the_flat_world(self):
        flat_schedule = (FLAT / "uk-mesh-region-observed-anon-schedule.csv").read_bytes()
        cal_schedule = (CAL / f"{NAME}-schedule.csv").read_bytes()
        self.assertEqual(flat_schedule, cal_schedule)
        meta = json.loads((CAL / f"{NAME}-schedule.meta.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["topology"]["path"], f"sfpp/worlds/{NAME}/{NAME}-topology.json")
        self.assertEqual(meta["rows"], 551)
        self.assertEqual(meta["world"]["node_count"], self.data["node_count"])

    def test_the_world_guard_passes(self):
        self.assertEqual(WG.problems(CAL), [])

    def test_it_carries_no_ids_or_names(self):
        forbidden = {"id", "node_id", "name", "long_name", "short_name", "hw_model"}
        for node in self.data["nodes"]:
            self.assertFalse(forbidden & set(node), sorted(forbidden & set(node)))


if __name__ == "__main__":
    unittest.main()
