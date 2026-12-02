"""snr_sd is used when present; range/4 is only the fallback for an older file."""

import json
import tempfile
import unittest
from pathlib import Path

from . import topology_real as T


def _scenario(link):
    payload = {
        "schema": "sfpp-topology-v4",
        "nodes": [
            {"index": 0, "x": 0.0, "y": 0.0},
            {"index": 1, "x": 100.0, "y": 0.0},
        ],
        "links": [dict({"a": 0, "b": 1, "snr": 10.0}, **link)],
    }
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "world.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        return T.load_topology(path)


class Spread(unittest.TestCase):
    def test_a_measured_sd_wins_over_the_range(self):
        scenario = _scenario(
            {"samples": 30, "min_snr": 0.0, "max_snr": 40.0, "snr_sd": 1.25}
        )
        self.assertEqual(scenario.link_spread[(0, 1)], 1.25)

    def test_range_over_four_is_the_fallback(self):
        scenario = _scenario({"samples": 30, "min_snr": 0.0, "max_snr": 40.0})
        self.assertEqual(scenario.link_spread[(0, 1)], 10.0)

    def test_a_single_sample_still_uses_a_measured_sd(self):
        scenario = _scenario({"samples": 1, "snr_sd": 2.0})
        self.assertEqual(scenario.link_spread[(0, 1)], 2.0)

    def test_samples_ignored_travels_with_the_link(self):
        scenario = _scenario({"samples": 30, "snr_sd": 2.0, "samples_ignored": 4})
        self.assertEqual(scenario.link_samples_ignored[(0, 1)], 4)

    def test_an_old_file_still_uses_range_over_four(self):
        payload = {
            "schema": "sfpp-topology-v3",
            "nodes": [
                {"index": 0, "x": 0.0, "y": 0.0},
                {"index": 1, "x": 100.0, "y": 0.0},
            ],
            "links": [
                {"a": 0, "b": 1, "snr": 10.0, "samples": 30, "min_snr": 0.0, "max_snr": 40.0}
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "v3.json"
            path.write_text(json.dumps(payload), encoding="utf-8")
            scenario = T.load_topology(path)
        self.assertEqual(scenario.link_spread[(0, 1)], 10.0)


if __name__ == "__main__":
    unittest.main()
