"""IgnoreRelayNodes: a listed relay byte is dropped at receive, before the policy and dedup."""

import json
import random
import tempfile
import unittest
from pathlib import Path

from . import mesh as M
from . import topology_real as T


def _mesh(ignore_relays):
    rng = random.Random(7)
    conf = M.make_config()
    return M.build(
        conf,
        4,
        4000.0,
        rng,
        hop_limit=3,
        ignore_relays=ignore_relays,
    )


class Loader(unittest.TestCase):
    def test_a_v4_node_carries_its_ignore_indices(self):
        payload = {
            "schema": "sfpp-topology-v4",
            "nodes": [
                {"index": 0, "x": 0.0, "y": 0.0, "ignore_relays": [2]},
                {"index": 2, "x": 100.0, "y": 0.0},
            ],
            "links": [{"a": 0, "b": 2, "snr": 10.0, "samples": 10}],
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "v4.json"
            path.write_text(json.dumps(payload), encoding="utf-8")
            scenario = T.load_topology(path)
        self.assertEqual(scenario.ignore_relays, [[2], []])


class Receive(unittest.TestCase):
    def test_a_listed_relay_byte_is_dropped_before_history(self):
        mesh = _mesh([[1], [], [], []])
        byte = mesh.nodes[1].relay_byte
        self.assertEqual(mesh.ignore_relays[0], {byte})
        packet = M.Packet(11, 2, 1, 40, hop_limit=3)
        packet.hop_start = 3
        packet.relay_node = byte
        self.assertEqual(mesh._receive(0, packet, -50.0), "ignored_relay")
        self.assertNotIn(11, mesh.nodes[0].history)
        self.assertEqual(mesh.stats["dropped_ignored_relay"], 1)

    def test_a_shared_relay_byte_collides_as_the_firmware_does(self):
        mesh = _mesh([[1], [], [], []])
        byte = mesh.nodes[1].relay_byte
        mesh.nodes[2].node_num = (mesh.nodes[2].node_num & ~0xFF) | byte
        packet = M.Packet(12, 3, 1, 40, hop_limit=3)
        packet.hop_start = 3
        packet.relay_node = mesh.nodes[2].relay_byte
        mesh._receive(0, packet, -50.0)
        self.assertEqual(mesh.stats["dropped_ignored_relay"], 1)

    def test_the_drop_is_before_the_opaque_branch(self):
        mesh = _mesh([[1], [], [], []])
        packet = M.Packet(13, 2, 1, 40, hop_limit=3, opaque=True)
        packet.hop_start = 3
        packet.relay_node = mesh.nodes[1].relay_byte
        mesh._receive(0, packet, -50.0)
        self.assertEqual(mesh.stats["dropped_ignored_relay"], 1)
        self.assertEqual(mesh.nodes[0].queue, [])


if __name__ == "__main__":
    unittest.main()
