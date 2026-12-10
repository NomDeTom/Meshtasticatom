"""The observer-prune builder keeps each observer's strongest in-world links only."""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from . import build_observer_prune as B


def world(links, observers=(0,), nodes=None):
    if nodes is None:
        nodes = [{"index": i, "role": "CLIENT", "observer": i in observers} for i in range(6)]
    return {"nodes": nodes, "links": links, "observer_count": len(observers)}


class Prune(unittest.TestCase):
    def test_keeps_the_strongest_share_and_leaves_outside_links(self):
        top = world([
            {"a": 0, "b": 1, "snr": 9.0, "avail": 0.9},
            {"a": 0, "b": 2, "snr": 5.0, "avail": 0.2},
            {"a": 0, "b": 3, "snr": 4.0, "avail": 0.1},
            {"a": 0, "b": 5, "snr": 6.0, "avail": 0.05},
        ])
        out = B.prune_observers(top, 0.5, in_world=5)
        pairs = {(int(l["a"]), int(l["b"])) for l in out["links"]}
        self.assertIn((0, 1), pairs)
        self.assertIn((0, 2), pairs)
        self.assertNotIn((0, 3), pairs)
        self.assertIn((0, 5), pairs)
        self.assertEqual(out["observed"]["observer_prune"]["observer_links_removed"], 1)

    def test_full_fraction_keeps_every_link(self):
        top = world([
            {"a": 0, "b": 1, "snr": 1.0, "avail": 0.9},
            {"a": 0, "b": 2, "snr": 1.0, "avail": 0.2},
            {"a": 0, "b": 3, "snr": 1.0, "avail": 0.1},
        ])
        out = B.prune_observers(top, 1.0, in_world=5)
        self.assertEqual(len(out["links"]), 3)

    def test_observer_observer_link_kept_if_either_keeps_it(self):
        top = world([
            {"a": 0, "b": 1, "snr": 9.0, "avail": 0.9},
            {"a": 0, "b": 2, "snr": 5.0, "avail": 0.2},
            {"a": 0, "b": 3, "snr": 4.0, "avail": 0.1},
            {"a": 1, "b": 2, "snr": 3.0, "avail": 0.05},
            {"a": 1, "b": 3, "snr": 3.0, "avail": 0.04},
            {"a": 1, "b": 4, "snr": 3.0, "avail": 0.03},
        ], observers=(0, 1))
        out = B.prune_observers(top, 0.5, in_world=5)
        pairs = {(int(l["a"]), int(l["b"])) for l in out["links"]}
        # observer 0 keeps 0-1 (strongest); observer 1 ranks 0-1 fourth, so 0-1 survives.
        self.assertIn((0, 1), pairs)
        self.assertEqual(out["observer_count"], 2)


if __name__ == "__main__":
    unittest.main()
