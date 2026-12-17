import json
import tempfile
import types
import unittest
from pathlib import Path

from sfpp import campaign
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

    def test_index_map_translates_fit_packets_to_the_dense_world(self):
        mesh = self._mesh(count=5)
        path = self._replay([
            {"src": 0, "hop_limit": 7, "proxy": False, "tail": False},
            {"src": 1, "hop_limit": 3, "proxy": False, "tail": False},
            {"src": 2, "hop_limit": 5, "proxy": False, "tail": False},
            {"src": 3, "hop_limit": 4, "proxy": False, "tail": False},
        ])
        mapping = {
            "in_world_old": 4,
            "in_world_new": 3,
            "old_to_new": {"0": 0, "1": 2, "3": 1},
            "removed_nobit_old": [2],
        }
        setup = T.apply_source_fit(mesh, path, hop_map=mapping)
        self.assertEqual(mesh.node_hop_limit, [7, 4, 3, 3, 3])
        self.assertEqual([n.relay_only for n in mesh.nodes],
                         [False, False, False, False, False])
        self.assertEqual(setup["active_sources"], 3)
        self.assertEqual(setup["source_hop_start"], {"0": 7, "1": 4, "2": 3})

    def test_measured_profile_declares_the_capture_active_senders(self):
        measured = T.profile_document("westcoast-v4-3-relays-measured")
        fitpool = T.profile_document("westcoast-v4-3-relays-measured-fitpool")
        active = measured.get("source_fit_active_senders")
        self.assertEqual(active, fitpool["source_fit_active_senders"])
        self.assertEqual(len(set(active)), 262)
        mesh = self._mesh(count=290)
        path = self._replay([
            {"src": 0, "hop_limit": 7, "proxy": False, "tail": False},
            {"src": 2, "hop_limit": 3, "proxy": False, "tail": False},
        ])
        setup = T.apply_source_fit(mesh, path, profile=measured)
        self.assertEqual(setup["active_sources"], 262)
        self.assertTrue(setup.get("active_senders_from_profile"))
        self.assertEqual(
            [i for i, n in enumerate(mesh.nodes) if not n.relay_only],
            sorted(active))
        self.assertFalse(mesh.nodes[36].relay_only)
        self.assertTrue(mesh.nodes[271].relay_only)

    def test_default_in_world_uses_the_world_node_count(self):
        mesh = self._mesh(count=400)
        path = self._replay([
            {"src": 0, "hop_limit": 7, "proxy": False, "tail": False},
        ])
        setup = T.apply_source_fit(mesh, path)
        self.assertEqual(setup["active_sources"], 1)
        self.assertFalse(mesh.nodes[0].relay_only)
        self.assertTrue(all(node.relay_only for node in mesh.nodes[1:]))

    def test_hop_mode_tie_breaks_on_lowest_hop_not_row_order(self):
        mesh = self._mesh(count=4)
        path = self._replay([
            {"src": 1, "hop_limit": 7, "proxy": False, "tail": False},
            {"src": 1, "hop_limit": 5, "proxy": False, "tail": False},
            {"src": 2, "hop_limit": 5, "proxy": False, "tail": False},
            {"src": 2, "hop_limit": 7, "proxy": False, "tail": False},
        ])
        setup = T.apply_source_fit(mesh, path, in_world=4)
        self.assertEqual(setup["source_hop_start"], {"1": 5, "2": 5})

    def test_hop_map_structure_is_validated_and_hashed(self):
        mesh = self._mesh(count=5)
        path = self._replay([
            {"src": 0, "hop_limit": 7, "proxy": False, "tail": False},
            {"src": 1, "hop_limit": 3, "proxy": False, "tail": False},
            {"src": 3, "hop_limit": 4, "proxy": False, "tail": False},
        ])
        good = {
            "schema": "sfpp-index-map-v1",
            "in_world_old": 4,
            "in_world_new": 3,
            "old_to_new": {"0": 0, "1": 2, "3": 1},
            "removed_nobit_old": [2],
        }
        setup = T.apply_source_fit(mesh, path, hop_map=good)
        self.assertEqual(len(setup.get("source_hop_map_sha256", "")), 64)
        self.assertEqual(setup["active_sources"], 3)
        bad_maps = [
            {"in_world_new": 6, "old_to_new": {"0": 0}},
            {"in_world_new": 3, "old_to_new": {"0": 0, "1": 0}},
            {"in_world_new": 3, "old_to_new": {"0": 9}},
            {"in_world_new": 3, "old_to_new": {"x": 0}},
            {"schema": "sfpp-index-map-v2", "in_world_new": 3,
             "old_to_new": {"0": 0}},
            {"in_world_new": 3, "old_to_new": []},
        ]
        for bad in bad_maps:
            with self.assertRaises(ValueError, msg=bad):
                T.apply_source_fit(self._mesh(count=5), path, hop_map=bad)

    def test_source_hop_map_without_source_fit_is_refused(self):
        opts = types.SimpleNamespace(source_hop_map="map.json", source_fit=None)
        with self.assertRaisesRegex(ValueError, "source-fit"):
            campaign.validate_source_fit_options(opts)
        opts.source_fit = "fit-replay.json"
        campaign.validate_source_fit_options(opts)

    def test_a_world_indexed_replay_with_a_matching_hop_map_is_refused(self):
        mesh = self._mesh(count=4)
        path = self._replay([
            {"src": 0, "hop_limit": 7, "proxy": False, "tail": False},
            {"src": 3, "hop_limit": 3, "proxy": False, "tail": False},
        ])
        mapping = {
            "in_world_old": 4,
            "in_world_new": 4,
            "old_to_new": {str(i): i for i in range(4)},
            "removed_nobit_old": [],
        }
        with self.assertRaises(ValueError):
            T.apply_source_fit(mesh, path, hop_map=mapping)


if __name__ == "__main__":
    unittest.main()
