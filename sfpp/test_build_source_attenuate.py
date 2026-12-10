"""The source-attenuate builder weakens a named source's links and follows the presence model."""

import json
import unittest

from . import build_source_attenuate as B


def world(links):
    return {"nodes": [{"index": i, "role": "CLIENT"} for i in range(6)], "links": links}


class Attenuate(unittest.TestCase):
    def test_source_links_drop_snr_and_follow_presence(self):
        top = world([
            {"a": 0, "b": 1, "snr": 0.0, "avail": 0.5},
            {"a": 1, "b": 2, "snr": 0.0, "avail": 0.5},
        ])
        out = B.attenuate_sources(top, [0], 6.0, in_world=5)
        links = {(l["a"], l["b"]): l for l in out["links"]}
        self.assertAlmostEqual(links[(0, 1)]["snr"], -6.0)
        expected = round(0.5 * B._f(-6.0) / B._f(0.0), 4)
        self.assertAlmostEqual(links[(0, 1)]["avail"], expected)
        self.assertEqual(links[(1, 2)]["snr"], 0.0)
        self.assertEqual(links[(1, 2)]["avail"], 0.5)

    def test_source_link_without_avail_keeps_only_snr(self):
        top = world([{"a": 0, "b": 1, "snr": 3.0}])
        out = B.attenuate_sources(top, [0], 12.0, in_world=5)
        self.assertEqual(out["links"][0]["snr"], -9.0)
        self.assertNotIn("avail", out["links"][0])

    def test_non_source_link_untouched(self):
        top = world([{"a": 2, "b": 3, "snr": 3.0, "avail": 0.5}])
        out = B.attenuate_sources(top, [0], 18.0, in_world=5)
        self.assertEqual(out["links"][0]["snr"], 3.0)
        self.assertEqual(out["links"][0]["avail"], 0.5)


if __name__ == "__main__":
    unittest.main()
