"""The SNR-stretch builder: same topology, every link's SNR moved about a pivot."""

import json
import tempfile
import unittest
from pathlib import Path

from . import build_snr_stretch as B


class Stretch(unittest.TestCase):
    def test_links_stretch_about_the_pivot(self):
        topo = {
            "schema": "x",
            "nodes": [{"index": 0}, {"index": 1}],
            "links": [
                {"a": 0, "b": 1, "snr": -20.0, "avail": 0.5, "snr_source": "measured"},
                {"a": 1, "b": 0, "snr": -4.0, "avail": 0.2, "snr_source": "model"},
            ],
        }
        out = B.stretch_topology(topo, pivot=-12.0, s=1.3)
        self.assertEqual([link["snr"] for link in out["links"]], [-22.4, -1.6])
        self.assertEqual(out["links"][0]["avail"], 0.5)
        self.assertEqual(out["links"][0]["snr_source"], "measured")
        self.assertEqual(topo["links"][0]["snr"], -20.0)

    def test_the_cli_writes_the_topology(self):
        topo = {
            "schema": "x",
            "nodes": [{"index": 0}],
            "links": [{"a": 0, "b": 0, "snr": 0.0}],
        }
        with tempfile.TemporaryDirectory() as d:
            src = Path(d) / "in.json"
            out = Path(d) / "world"
            src.write_text(json.dumps(topo))
            rc = B.main(["--input", str(src), "--output-dir", str(out)])
            self.assertEqual(rc, 0)
            got = json.loads((out / "topology.json").read_text())
            self.assertAlmostEqual(got["links"][0]["snr"], 3.6, places=3)


if __name__ == "__main__":
    unittest.main()
