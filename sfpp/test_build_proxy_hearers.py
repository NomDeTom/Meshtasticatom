"""The C1 builder links missing senders to the observers that heard them."""

import json
import unittest

from sfpp import build_proxy_hearers as B


def _world():
    return {
        "schema": "sfpp-topology-v4",
        "node_count": 2,
        "observer_count": 2,
        "archive_count": 0,
        "sense_pairs": 0,
        "nodes": [
            {"index": 0, "x": 0.0, "y": 0.0, "role": "ROUTER",
             "observer": True, "archive": False, "height_m": 10.0,
             "gain_db": 3.0, "noise_dbm": -109.5},
            {"index": 1, "x": 10.0, "y": 0.0, "role": "CLIENT",
             "observer": True, "archive": False, "height_m": 1.5,
             "gain_db": 3.0, "noise_dbm": -109.5},
        ],
        "links": [{"a": 0, "b": 1, "snr": -70.0}],
        "sense": [],
    }


def _packets():
    return {
        1: {"ts": 1.0, "from": 999, "portnum": 3},
        2: {"ts": 2.0, "from": 999, "portnum": 3},
        3: {"ts": 3.0, "from": 999, "portnum": 3},
        4: {"ts": 4.0, "from": 100, "portnum": 3},
    }


def _hearings():
    return {
        1: [{"node_id": 100, "rx_snr": -80.0, "rx_rssi": -100},
            {"node_id": 101, "rx_snr": -90.0, "rx_rssi": -110}],
        2: [{"node_id": 100, "rx_snr": -81.0, "rx_rssi": -101}],
        3: [{"node_id": 101, "rx_snr": -89.0, "rx_rssi": -109}],
        4: [{"node_id": 100, "rx_snr": -70.0, "rx_rssi": -90}],
    }


class ProxyHearers(unittest.TestCase):
    def test_adds_one_node_per_heard_missing_sender_and_links_its_observers(self):
        world, new_index, rates, classes, stats = B.build_world(
            _world(),
            {"old_to_new": {"0": 0, "1": 1}, "in_world_new": 2},
            {0: 100, 1: 101},
            _packets(),
            _hearings(),
            {999: "CLIENT"},
            {0: 800.0, 1: 800.0},
            airtime_ms=80.0,
        )
        self.assertEqual(stats["missing_senders"], 1)
        self.assertEqual(stats["links"], 2)
        self.assertEqual(new_index[999], 2)
        self.assertEqual(len(world["nodes"]), 3)
        self.assertEqual(world["node_count"], 3)
        self.assertAlmostEqual(sum(n["x"] for n in world["nodes"]), 0.0)
        self.assertAlmostEqual(sum(n["y"] for n in world["nodes"]), 0.0)
        self.assertEqual(
            sorted(link["b"] for link in world["links"] if link["a"] == 2), [0, 1]
        )
        self.assertAlmostEqual(rates[999], 10.0)
        self.assertEqual(dict(classes[999]), {"position": 3})

    def test_the_profile_carries_the_target_and_no_raw_id(self):
        world, new_index, rates, classes, stats = B.build_world(
            _world(),
            {"old_to_new": {"0": 0, "1": 1}, "in_world_new": 2},
            {0: 100, 1: 101},
            _packets(),
            _hearings(),
            {999: "CLIENT"},
            {0: 800.0, 1: 800.0},
            airtime_ms=80.0,
        )
        base = {
            "schema": "sfpp-traffic-profile-v1",
            "name": "base",
            "classes": [{
                "name": "position", "portnum": 3, "per_hour": 0.5,
                "node_rates": {"0": 0.1}, "role_rates": {}, "role_spread": {},
            }],
        }
        profile = B.build_profile(base, new_index, rates, classes)
        self.assertIn("2", profile["classes"][0]["node_rates"])
        for observer in (0, 1):
            heard = sum(
                rate for sender, rate in rates.items()
                if any(link["a"] == new_index[sender] and link["b"] == observer
                       for link in world["links"])
            ) * 80.0
            self.assertGreaterEqual(heard, 800.0)
        self.assertNotIn("999", json.dumps(world))
        self.assertNotIn("999", json.dumps(profile))

    def test_a_sender_with_no_observer_link_is_not_added(self):
        packets = {1: {"ts": 1.0, "from": 999, "portnum": 3}}
        world, new_index, rates, _classes, stats = B.build_world(
            _world(),
            {"old_to_new": {"0": 0, "1": 1}, "in_world_new": 2},
            {0: 100, 1: 101},
            packets,
            {1: [{"node_id": 100, "rx_snr": 0.0, "rx_rssi": 0}]},
            {999: "CLIENT"},
            {0: 800.0},
            airtime_ms=80.0,
        )
        self.assertEqual(stats["missing_senders"], 0)
        self.assertEqual(len(world["nodes"]), 2)
        self.assertEqual(rates, {})


if __name__ == "__main__":
    unittest.main()


class PlacementAndRoles(unittest.TestCase):
    def test_role_sequence_repeats_the_census_mix(self):
        self.assertEqual(
            B.role_sequence(6, {"CLIENT": 2, "ROUTER": 1}),
            ["CLIENT", "CLIENT", "CLIENT", "CLIENT", "ROUTER", "ROUTER"],
        )

    def test_role_sequence_is_proportional_for_a_non_multiple_count(self):
        self.assertEqual(B.role_sequence(5, {"CLIENT": 2, "ROUTER": 1}), ["CLIENT", "CLIENT", "CLIENT", "ROUTER", "ROUTER"])

    def test_placement_center_observer_global_and_role(self):
        world = {"nodes": [
            {"index": 0, "x": 0.0, "y": 0.0, "role": "ROUTER", "observer": True},
            {"index": 1, "x": 10.0, "y": 0.0, "role": "ROUTER", "observer": True},
            {"index": 2, "x": 100.0, "y": 0.0, "role": "CLIENT", "observer": False},
        ]}
        self.assertEqual(B.placement_center("observer", [0, 1], world), (5.0, 0.0))
        self.assertEqual(B.placement_center("global", [0, 1], world), (5.0, 0.0))
        self.assertEqual(B.placement_center("role", [0, 1], world, role="CLIENT"), (100.0, 0.0))

    def test_cli_accepts_placement_and_role_mix(self):
        args = B._arg([
            "--world", "w.json", "--index-map", "m.json", "--index", "i.json",
            "--capture-dir", "c", "--census", "n.json", "--window", "0,1",
            "--hidden-airtime", "h.json", "--world-key", "314-obs44",
            "--base-profile", "p.json", "--out-world", "o", "--out-profile-dir", "p",
            "--name", "x", "--placement", "global", "--role-mix", '{"ROUTER": 1}',
        ])
        self.assertEqual(args.placement, "global")
        self.assertEqual(args.role_mix, '{"ROUTER": 1}')

    def test_placement_metadata_and_role_mix_are_written(self):
        world, new_index, rates, classes, stats = B.build_world(
            _world(),
            {"old_to_new": {"0": 0, "1": 1}, "in_world_new": 2},
            {0: 100, 1: 101},
            _packets(),
            _hearings(),
            {999: "CLIENT"},
            {0: 800.0, 1: 800.0},
            airtime_ms=80.0,
            placement="global",
            role_mix={"ROUTER": 1},
        )
        node = next(n for n in world["nodes"] if n["index"] == new_index[999])
        self.assertEqual(node["role"], "ROUTER")
        self.assertEqual(node["position_source"], "observer-global")
