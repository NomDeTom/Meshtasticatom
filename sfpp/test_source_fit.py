import json
import tempfile
import types
import unittest
from pathlib import Path

from sfpp import traffic as T


class SourceFit(unittest.TestCase):
    def _mesh(self, count=4):
        nodes = [types.SimpleNamespace(relay_only=False) for _ in range(count)]
        return types.SimpleNamespace(nodes=nodes, node_hop_limit=None)

    def _replay(self, packets, name="fit-replay.json"):
        directory = tempfile.mkdtemp()
        path = Path(directory) / name
        path.write_text(json.dumps({
            "window": [1796256000.0, 1796277600.0],
            "packets": packets,
        }))
        return path

    def test_measured_hop_start_and_active_sources_replace_the_role_assignment(self):
        mesh = self._mesh()
        path = self._replay([
            {"src": 0, "hop_limit": 7, "proxy": False, "tail": False},
            {"src": 2, "hop_limit": 3, "proxy": False, "tail": False},
            {"src": 2, "hop_limit": 3, "proxy": False, "tail": False},
            {"src": 3, "hop_limit": 5, "proxy": True, "tail": False},
        ])
        setup = T.apply_source_fit(mesh, path, in_world=4)
        self.assertEqual(mesh.node_hop_limit[0], 7)
        self.assertEqual(mesh.node_hop_limit[2], 3)
        self.assertFalse(mesh.nodes[0].relay_only)
        self.assertTrue(mesh.nodes[1].relay_only)
        self.assertFalse(mesh.nodes[2].relay_only)
        self.assertTrue(mesh.nodes[3].relay_only)
        self.assertEqual(setup["active_sources"], 2)
        self.assertEqual(setup["source_hop_start"], {"0": 7, "2": 3})

    def test_a_held_out_replay_is_refused(self):
        mesh = self._mesh()
        path = self._replay([], name="314_westcoast-v4-1-heldout-replay.json")
        with self.assertRaises(ValueError):
            T.apply_source_fit(mesh, path, in_world=4)


if __name__ == "__main__":
    unittest.main()
