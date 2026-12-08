"""Relay-only nodes: they relay and receive, and the traffic generator never sources from them."""

import json
import random
import tempfile
import unittest
from pathlib import Path

from . import mesh as M
from . import topology_real as TR
from . import traffic as T
from .terrain import Scenario


class RelayOnlyTopology(unittest.TestCase):
    def test_load_topology_reads_the_flag(self):
        payload = {
            "schema": "sfpp-topology-v4",
            "preset": "MEDIUM_FAST",
            "node_count": 2,
            "nodes": [
                {"index": 0, "x": 0.0, "y": 0.0, "role": "CLIENT", "relay_only": False},
                {"index": 1, "x": 100.0, "y": 0.0, "role": "CLIENT", "relay_only": True},
            ],
            "links": [{"a": 0, "b": 1, "snr": 5.0}],
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "topology.json"
            path.write_text(json.dumps(payload))
            scenario = TR.load_topology(str(path))
        self.assertEqual(scenario.relay_only, [False, True])

    def test_build_applies_the_flag(self):
        scenario = Scenario(
            name="relay-only",
            points=[(0.0, 0.0), (200.0, 0.0)],
            antenna_height=[],
            roles=["CLIENT", "CLIENT"],
            relay_only=[False, True],
        )
        mesh = M.build(
            M.make_config(), 2, 1000.0, random.Random(1), hop_limit=3,
            profile="2.8", scenario=scenario,
        )
        self.assertEqual([node.relay_only for node in mesh.nodes], [False, True])

    def test_class_rate_is_zero_for_relay_only(self):
        mesh = M.build(M.make_config(), 4, 1000.0, random.Random(1), hop_limit=3, profile="2.8")
        mesh.nodes[1].relay_only = True
        gen = T.Generator(
            mesh, random.Random(1), bytes(range(16)), mix=T.mix_for_profile("westcoast")
        )
        self.assertGreater(gen.class_rate("text", 0), 0.0)
        self.assertEqual(gen.class_rate("text", 1), 0.0)


if __name__ == "__main__":
    unittest.main()
