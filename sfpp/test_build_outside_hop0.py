"""The outside hop-0 builder keeps a fallback link only with a hop-0 hearing at that gateway."""

import json
import os
import tempfile
import unittest
from pathlib import Path

from . import build_outside_hop0 as B


def write(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj) + "\n")


class Hop0(unittest.TestCase):
    def test_only_a_hop0_supported_fallback_link_survives(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cap = root / "cap"
            for folder, day in B.FIT:
                (cap / folder).mkdir(parents=True, exist_ok=True)
                (cap / folder / f"packets-{day}.ndjson").write_text("")
                (cap / folder / f"hearings-{day}.ndjson").write_text("")
            write(cap / "validation" / "packets-2026-12-03.ndjson", {"packet_id": 1})
            write(cap / "validation" / "hearings-2026-12-03.ndjson", {
                "packet_id": 1,
                "seen": [{"node_id": 100, "channel": "MediumFast", "rx_snr": 5.0,
                          "hop_start": 7, "hop_limit": 7}],
            })
            # second perception at the same gateway is relayed (hop_taken 1)
            with open(cap / "validation" / "hearings-2026-12-03.ndjson", "a") as handle:
                handle.write(json.dumps({
                    "packet_id": 2,
                    "seen": [{"node_id": 100, "channel": "MediumFast", "rx_snr": 6.0,
                              "hop_start": 7, "hop_limit": 6}],
                }) + "\n")
            with open(cap / "validation" / "packets-2026-12-03.ndjson", "a") as handle:
                handle.write(json.dumps({"packet_id": 2}) + "\n")

            index = root / "index.json"
            index.write_text(json.dumps({"0": 100}))
            base = root / "base.json"
            world = {
                "nodes": [
                    {"index": 0, "role": "ROUTER", "observer": True},
                    {"index": 1, "role": "CLIENT", "observer": False},
                    {"index": 2, "role": "CLIENT", "observer": False, "relay_only": False},
                    {"index": 3, "role": "CLIENT", "observer": False, "relay_only": False},
                ],
                "links": [
                    {"a": 1, "b": 0, "snr": 9.0, "provenance": "measured"},
                    {"a": 2, "b": 0, "snr": 5.0, "provenance": "fallback-hearing"},
                    {"a": 3, "b": 0, "snr": 6.0, "provenance": "fallback-hearing"},
                ],
            }
            write(base, world)
            out = root / "out"
            B.main(["--base", str(base), "--index", str(index), "--capture", str(cap),
                    "--out", str(out), "--name", "t", "--in-world", "2"])
            path = out / "4_t-topology.json"
            self.assertTrue(path.exists())
            top = json.loads(path.read_text())
            prov = [l.get("provenance") for l in top["links"]]
            self.assertEqual(prov.count("fallback-hearing-hop0"), 1)
            self.assertIn("measured", prov)
            nodes = {n["index"]: n for n in top["nodes"]}
            self.assertFalse(nodes[2]["relay_only"])
            self.assertTrue(nodes[3]["relay_only"])


if __name__ == "__main__":
    unittest.main()
