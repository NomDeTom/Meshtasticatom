"""The observed-world anonymiser keeps geometry and schedule distributions; the guard catches leaks."""

import json
import math
import tempfile
import unittest
from pathlib import Path

from . import anonymise_world as A
from . import world_guard as G

ROOT = Path(__file__).resolve().parents[1]


def _world():
    return {
        "schema": "sfpp-topology-v3",
        "node_count": 4,
        "nodes": [
            {"index": 0, "x": 100.0, "y": 200.0, "role": "ROUTER", "archive": True},
            {"index": 1, "x": 140.0, "y": 200.0, "role": "CLIENT"},
            {"index": 2, "x": 100.0, "y": 260.0, "role": "CLIENT"},
            {"index": 3, "x": 160.0, "y": 290.0, "role": "CLIENT"},
        ],
        "links": [{"a": 0, "b": 1, "snr": 4.0}, {"a": 1, "b": 2, "snr": 2.0}],
        "observed": {"sources": {"network_links": {"path": "/home/x", "sha256": "abc"}}},
    }


def _rows():
    return [
        {"t_s": "10.0", "src_index": 5, "dst_index": -1, "payload_len": 30},
        {"t_s": "20.0", "src_index": 5, "dst_index": -1, "payload_len": 40},
        {"t_s": "3700.0", "src_index": 9, "dst_index": -1, "payload_len": 30},
        {"t_s": "7500.0", "src_index": 9, "dst_index": -1, "payload_len": 50},
    ]


class Transform(unittest.TestCase):
    def _key(self):
        return {"angle_rad": 0.7, "mirror": -1, "schedule_seed": 7}

    def test_every_pairwise_distance_is_preserved(self):
        world = _world()
        moved = A.transform_topology(world, self._key())
        for i, left in enumerate(world["nodes"]):
            for right in moved["nodes"][i + 1:]:
                j = right["index"]
                before = math.hypot(
                    world["nodes"][j]["x"] - left["x"], world["nodes"][j]["y"] - left["y"]
                )
                after = math.hypot(
                    right["x"] - moved["nodes"][i]["x"],
                    right["y"] - moved["nodes"][i]["y"],
                )
                self.assertAlmostEqual(before, after, places=9)

    def test_the_centroid_moves_to_the_origin(self):
        moved = A.transform_topology(_world(), self._key())
        cx = sum(node["x"] for node in moved["nodes"]) / len(moved["nodes"])
        cy = sum(node["y"] for node in moved["nodes"]) / len(moved["nodes"])
        self.assertAlmostEqual(cx, 0.0, places=9)
        self.assertAlmostEqual(cy, 0.0, places=9)

    def test_the_private_sources_are_replaced(self):
        moved = A.transform_topology(_world(), self._key())
        self.assertEqual(moved["observed"]["sources"]["anonymised"], True)
        self.assertNotIn("path", moved["observed"]["sources"])

    def test_the_schedule_keeps_its_row_hour_sender_and_length_distributions(self):
        rows = A.synthetic_schedule(_rows(), self._key())
        self.assertEqual(len(rows), len(_rows()))
        self.assertEqual(A._hourly(rows), A._hourly(_rows()))
        self.assertEqual(
            sorted(A._sender_weights(rows).values()),
            sorted(A._sender_weights(_rows()).values()),
        )
        self.assertEqual(
            sorted(row["payload_len"] for row in rows),
            sorted(row["payload_len"] for row in _rows()),
        )


class Guard(unittest.TestCase):
    def _tree(self, world):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "world.json"
            path.write_text(json.dumps(world), encoding="utf-8")
            return G.problems(tmp)

    def test_a_private_source_and_an_uncentred_world_are_both_reported(self):
        problems = self._tree(_world())
        text = "\n".join(problems)
        self.assertIn("observed.sources", text)
        self.assertIn("centroid", text)

    def test_an_anonymised_world_is_clean(self):
        moved = A.transform_topology(_world(), {"angle_rad": 0.7, "mirror": 1})
        self.assertEqual(self._tree(moved), [])

    def test_the_committed_worlds_are_clean(self):
        self.assertEqual(G.problems(ROOT / "sfpp" / "worlds"), [])
