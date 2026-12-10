"""The line-8 world builder's SNR stretch parameter reaches the outside links."""

import json
import tempfile
import unittest
from pathlib import Path

from . import build_line8_world as B


def _frozen():
    return {
        "schema": "sfpp-topology-v4",
        "nodes": [
            {"index": 0, "x": 0.0, "y": 0.0, "observer": True},
            {"index": 1, "x": 100.0, "y": 0.0, "observer": False},
        ],
        "links": [{"a": 0, "b": 1, "snr": 0.0}],
        "observed": {},
    }


def _outside():
    return {
        "schema": "sfpp-topology-v4",
        "nodes": [{"index": 314, "x": 200.0, "y": 0.0, "observer": True}],
        "links": [{"a": 314, "b": 0, "snr": 0.0}],
    }


class StretchParameter(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.frozen = root / "frozen.json"
        self.outside = root / "outside.json"
        self.frozen.write_text(json.dumps(_frozen()))
        self.outside.write_text(json.dumps(_outside()))

    def tearDown(self):
        self.tmp.cleanup()

    def _outside_snr(self, s):
        top = B.build_world(
            str(self.frozen), str(self.outside), "t", stretch_s=s
        )
        return [link["snr"] for link in top["links"] if 314 in (link["a"], link["b"])][0]

    def test_the_outside_link_follows_the_requested_stretch(self):
        self.assertEqual(self._outside_snr(1.0), 0.0)
        self.assertEqual(self._outside_snr(1.3), 3.6)
        self.assertEqual(self._outside_snr(1.15), 1.8)

    def test_the_stretch_is_recorded_in_the_world_metadata(self):
        top = B.build_world(
            str(self.frozen), str(self.outside), "t", stretch_s=1.15
        )
        self.assertEqual(top["observed"]["snr_stretch_s"], 1.15)


if __name__ == "__main__":
    unittest.main()
