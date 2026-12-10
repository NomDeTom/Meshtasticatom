"""The source-prune builder keeps each named source's strongest links only."""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from . import build_source_prune as B


def world(links):
    nodes = [{"index": i, "role": "CLIENT"} for i in range(6)]
    return {"nodes": nodes, "links": links}


class Prune(unittest.TestCase):
    def test_keeps_the_strongest_links_of_a_named_source(self):
        top = world([
            {"a": 0, "b": 1, "snr": 9.0, "avail": 0.9},
            {"a": 0, "b": 2, "snr": 5.0, "avail": 0.2},
            {"a": 0, "b": 3, "snr": 4.0, "avail": 0.1},
            {"a": 1, "b": 2, "snr": 6.0, "avail": 0.5},
        ])
        out = B.prune_sources(top, [0], 2, in_world=5)
        pairs = {(int(l["a"]), int(l["b"])) for l in out["links"]}
        self.assertIn((0, 1), pairs)
        self.assertIn((0, 2), pairs)
        self.assertNotIn((0, 3), pairs)
        self.assertIn((1, 2), pairs)  # not incident to a source: untouched
        self.assertEqual(out["observed"]["source_prune"]["source_links_removed"], 1)

    def test_link_between_two_sources_kept_if_either_keeps_it(self):
        top = world([
            {"a": 0, "b": 1, "snr": 9.0, "avail": 0.9},
            {"a": 0, "b": 2, "snr": 5.0, "avail": 0.2},
            {"a": 0, "b": 3, "snr": 4.0, "avail": 0.1},
            {"a": 1, "b": 2, "snr": 3.0, "avail": 0.05},
            {"a": 1, "b": 3, "snr": 3.0, "avail": 0.04},
            {"a": 1, "b": 4, "snr": 3.0, "avail": 0.03},
        ])
        out = B.prune_sources(top, [0, 1], 1, in_world=5)
        pairs = {(int(l["a"]), int(l["b"])) for l in out["links"]}
        self.assertIn((0, 1), pairs)  # source 0's strongest, so it survives
        self.assertEqual(out["observed"]["source_prune"]["sources"], 2)

    def test_keep_all_is_a_noop(self):
        top = world([{"a": 0, "b": 1, "snr": 1.0, "avail": 0.9},
                     {"a": 0, "b": 2, "snr": 1.0, "avail": 0.2}])
        out = B.prune_sources(top, [0], 2, in_world=5)
        self.assertEqual(len(out["links"]), 2)


if __name__ == "__main__":
    unittest.main()
