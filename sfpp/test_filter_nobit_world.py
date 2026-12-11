import unittest

from sfpp import filter_nobit_world as F
from sfpp import traffic as T


def _world():
    return {
        "schema": "sfpp-topology-v4",
        "node_count": 4,
        "observer_count": 1,
        "archive_count": 0,
        "sense_pairs": 3,
        "observed": {"proxies": 2},
        "nodes": [
            {"index": 0, "observer": True, "archive": False, "role": "CLIENT"},
            {"index": 1, "observer": False, "archive": False, "role": "ROUTER"},
            {"index": 2, "observer": False, "archive": False, "role": "CLIENT"},
            {"index": 3, "observer": False, "archive": False, "role": "CLIENT"},
        ],
        "links": [
            {"a": 0, "b": 1, "snr": -60.0},
            {"a": 1, "b": 2, "snr": -70.0},
            {"a": 1, "b": 3, "snr": -80.0},
        ],
        "sense": [[0, 1, -70.0], [1, 2, -80.0], [2, 3, -90.0]],
        "proxies": [{"proxy": 2, "cosine": 0.9}, {"proxy": 1, "cosine": 0.5}],
    }


class Renumber(unittest.TestCase):
    def test_renumbers_densely_and_remaps_every_index_field(self):
        top, mapping = F.filter_world(_world(), {2}, "test-world", in_world_old=3)
        self.assertEqual([n["index"] for n in top["nodes"]], [0, 1, 2])
        self.assertEqual(mapping["old_to_new"], {"0": 0, "1": 1, "3": 2})
        self.assertEqual(mapping["removed_nobit_old"], [2])
        self.assertEqual(mapping["in_world_new"], 2)
        self.assertEqual(mapping["base_node_count"], 4)
        self.assertEqual(
            mapping["base_node_table"],
            T.node_table_hash([
                {"index": 0, "role": "CLIENT"},
                {"index": 1, "role": "ROUTER"},
                {"index": 2, "role": "CLIENT"},
                {"index": 3, "role": "CLIENT"},
            ]),
        )
        self.assertEqual(top["links"], [
            {"a": 0, "b": 1, "snr": -60.0},
            {"a": 1, "b": 2, "snr": -80.0},
        ])
        self.assertEqual(top["sense"], [[0, 1, -70.0]])
        self.assertEqual(top["proxies"], [{"proxy": 1, "cosine": 0.5}])
        self.assertEqual(top["node_count"], 3)
        self.assertEqual(top["observer_count"], 1)
        self.assertEqual(top["sense_pairs"], 1)
        self.assertEqual(top["observed"]["proxies"], 1)
        self.assertEqual(top["observed"]["removed_nobit_nodes"], [2])

    def test_keeps_a_no_bit_observer_relay_only(self):
        top, mapping = F.filter_world(_world(), {0}, "test-world", in_world_old=3)
        kept = {n["index"]: n for n in top["nodes"]}
        self.assertIn(0, kept)
        self.assertTrue(kept[0].get("relay_only"))
        self.assertEqual(mapping["removed_nobit_old"], [])
        self.assertEqual(mapping["kept_nobit_observers"], [0])


class Recentre(unittest.TestCase):
    def test_retained_world_is_recentred_on_the_origin(self):
        top = {
            "schema": "sfpp-topology-v4", "observed": {"builder": "raw"},
            "nodes": [
                {"index": 0, "x": 10.0, "y": 7.0, "observer": False},
                {"index": 1, "x": 14.0, "y": 9.0, "observer": False},
                {"index": 2, "x": 20.0, "y": 30.0, "observer": False},
            ],
            "links": [], "sense": [],
        }
        out, _ = F.filter_world(top, {2}, "test-world", in_world_old=3)
        cx = sum(n["x"] for n in out["nodes"]) / len(out["nodes"])
        cy = sum(n["y"] for n in out["nodes"]) / len(out["nodes"])
        self.assertAlmostEqual(cx, 0.0)
        self.assertAlmostEqual(cy, 0.0)


class Mask(unittest.TestCase):
    def test_mask_keys_are_remapped_and_removed_keys_dropped(self):
        mapping = {"old_to_new": {"1": 0, "3": 1}, "removed_nobit_old": [2]}
        out = F.remap_mask(
            {"window": [1.0, 2.0], "mask": {"1": [[1, 2]], "2": [[1, 3]], "3": [[4, 5]]}},
            mapping,
        )
        self.assertEqual(out, {"window": [1.0, 2.0], "mask": {"0": [[1, 2]], "1": [[4, 5]]}})


class Profile(unittest.TestCase):
    def test_node_rates_are_remapped_and_removed_entries_dropped(self):
        profile = {
            "schema": "sfpp-traffic-profile-v1",
            "name": "westcoast-capture-line8-a025",
            "classes": [{
                "name": "position",
                "per_hour": 0.5,
                "role_rates": {"CLIENT": 0.2},
                "node_rates": {"0": 1.0, "2": 5.0, "3": 2.0},
                "role_spread": {},
            }],
            "external_busy": {"0": 1.0, "2": 3.0},
        }
        mapping = {"old_to_new": {"0": 0, "1": 1, "3": 2}, "removed_nobit_old": [2]}
        out = F.remap_profile(profile, mapping)
        cls = out["classes"][0]
        self.assertEqual(cls["node_rates"], {"0": 1.0, "2": 2.0})
        self.assertEqual(cls["role_rates"], {"CLIENT": 0.2})
        self.assertEqual(out["external_busy"], {"0": 1.0})
        self.assertEqual(out["name"], "westcoast-capture-line8-a025-nobit-filtered")

    def test_remapped_profile_is_keyed_to_the_dense_world(self):
        profile = {
            "schema": "sfpp-traffic-profile-v1",
            "name": "base",
            "classes": [{
                "name": "position",
                "per_hour": 0.5,
                "node_rates": {"0": 1.0, "2": 5.0},
                "role_spread": {},
            }],
        }
        mapping = {
            "world": "test-world",
            "old_to_new": {"0": 0, "3": 1},
            "removed_nobit_old": [2],
        }
        nodes = [
            {"index": 0, "role": "CLIENT"},
            {"index": 1, "role": "ROUTER"},
        ]
        out = F.remap_profile(profile, mapping, nodes=nodes)
        self.assertEqual(out["world"], "test-world")
        self.assertEqual(out["node_count"], 2)
        self.assertEqual(out["node_table"], T.node_table_hash(nodes))


if __name__ == "__main__":
    unittest.main()


class Replay(unittest.TestCase):
    def test_no_bit_originations_are_dropped_and_indices_remapped(self):
        replay = {
            "window": [1.0, 2.0],
            "packets": [
                {"src": 0, "proxy": False, "tail": False},
                {"src": 2, "proxy": True, "tail": False},
                {"src": 3, "proxy": False, "tail": True},
            ],
            "mask": {"2": [[1, 2]], "3": [[3, 4]]},
            "tail_emitters": [2, 3],
            "proxy_packets": 1,
            "tail_packets": 1,
        }
        mapping = {"in_world_old": 4, "in_world_new": 2,
                   "old_to_new": {"0": 0, "3": 1}, "removed_nobit_old": [2]}
        out = F.filter_replay(replay, mapping)
        self.assertEqual([p["src"] for p in out["packets"]], [0, 1])
        self.assertEqual(out["mask"], {"1": [[3, 4]]})
        self.assertEqual(out["tail_emitters"], [1])
        self.assertEqual(out["proxy_packets"], 0)
        self.assertEqual(out["tail_packets"], 1)
