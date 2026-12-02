"""Foreign load is carried into the result as a named gap, not silently applied."""

import json
import tempfile
import unittest
from pathlib import Path

from . import topology_real as T


def _scenario(foreign):
    payload = {
        "schema": "sfpp-topology-v4",
        "nodes": [
            {"index": 0, "x": 0.0, "y": 0.0, "foreign": foreign},
            {"index": 1, "x": 100.0, "y": 0.0},
        ],
        "links": [{"a": 0, "b": 1, "snr": 10.0, "samples": 10}],
    }
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "world.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        return T.load_topology(path)


class Foreign(unittest.TestCase):
    def test_foreign_figures_are_recorded_as_a_gap(self):
        scenario = _scenario(
            {"frames_per_hour": 12.5, "airtime_share": 0.03, "median_rssi": -101.0}
        )
        summary = scenario.summary()
        self.assertEqual(summary["foreign_load"][0]["frames_per_hour"], 12.5)
        self.assertIn(
            "foreign occupancy is recorded but not applied to busy or utilisation",
            summary["gaps"],
        )

    def test_no_foreign_block_adds_no_gap(self):
        scenario = _scenario({})
        self.assertEqual(scenario.foreign, [{}, {}])
        self.assertNotIn("gaps", scenario.summary())


if __name__ == "__main__":
    unittest.main()
