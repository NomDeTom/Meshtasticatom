"""The traffic profile must fit the world it is run on, and the ladder must scale one model."""

import types
import unittest

from sfpp import filter_nobit_world as F
from sfpp import profile_ladder as L
from sfpp import traffic as T


def _nodes(count, relay_only=()):
    relay_only = set(relay_only)
    return [
        types.SimpleNamespace(index=i, relay_only=i in relay_only)
        for i in range(count)
    ]


def _class(name="position", node_rates=(), role_spread=(), per_hour=1.0, role_rates=()):
    return T.Class(
        name=name,
        portnum=3,
        per_hour=per_hour,
        mean_bytes=20,
        sigma_bytes=4,
        node_fraction=1.0,
        node_rates=node_rates,
        role_spread=role_spread,
        role_rates=role_rates,
    )


class ProfileWorldGuard(unittest.TestCase):
    def test_an_out_of_range_node_rate_is_refused(self):
        mix = (_class(node_rates=((0, 1.0), (5, 2.0))),)
        with self.assertRaisesRegex(ValueError, "outside"):
            T.check_profile_world(mix, _nodes(3), world="test-world")

    def test_a_spread_shadows_bad_node_rates_so_the_guard_allows_them(self):
        spread = (("CLIENT", (0.5, 0.1, 0.2, 0.3, 0.1)),)
        mix = (_class(node_rates=((0, 1.0), (5, 2.0)), role_spread=spread),)
        T.check_profile_world(mix, _nodes(3), world="test-world")

    def test_node_rates_on_relay_only_nodes_are_allowed(self):
        mix = (_class(node_rates=((0, 1.0), (1, 2.0))),)
        T.check_profile_world(mix, _nodes(3, relay_only={1}), world="test-world")

    def test_a_translated_profile_fits_and_the_original_does_not(self):
        mapping = {
            "old_to_new": {"0": 0, "2": 1, "3": 2},
            "removed_nobit_old": [1],
        }
        profile = {
            "schema": "sfpp-traffic-profile-v1",
            "name": "westcoast-capture-noexternal-line3",
            "classes": [{
                "name": "position",
                "portnum": 3,
                "per_hour": 0.5,
                "node_rates": {"0": 1.0, "1": 5.0, "3": 2.0},
                "role_spread": {"CLIENT": [0.5, 0.1, 0.2, 0.3, 0.1]},
            }],
        }
        out = F.remap_profile(profile, mapping, clear_role_spread=True)
        cls = out["classes"][0]
        self.assertEqual(cls["node_rates"], {"0": 1.0, "2": 2.0})
        self.assertEqual(cls["role_spread"], {})
        mix = (T.Class(name="position", portnum=3, per_hour=0.5, mean_bytes=20,
                       sigma_bytes=4, node_fraction=1.0, node_rates=tuple(
                           (int(k), v) for k, v in cls["node_rates"].items())),)
        T.check_profile_world(mix, _nodes(3), world="test-world")


class ProfileLadder(unittest.TestCase):
    def test_every_effective_rate_is_scaled_by_the_same_factor(self):
        profile = {
            "schema": "sfpp-traffic-profile-v1",
            "name": "westcoast-capture-noexternal-line3-nobit-filtered",
            "classes": [
                {
                    "name": "position",
                    "per_hour": 0.5,
                    "node_rates": {"0": 1.0, "2": 3.0},
                    "role_rates": {"CLIENT": 0.4},
                    "role_spread": {"CLIENT": [0.5, 0.1, 0.2, 0.3, 0.1]},
                },
                {
                    "name": "text",
                    "per_hour": 0.01,
                    "node_rates": {},
                    "role_rates": {"CLIENT": 0.002},
                    "role_spread": {},
                },
            ],
        }
        out = L.scale_profile(profile, 1.5)
        position, text = out["classes"]
        self.assertEqual(position["node_rates"], {"0": 1.5, "2": 4.5})
        self.assertEqual(position["role_spread"], {})
        self.assertAlmostEqual(position["per_hour"], 0.75)
        self.assertAlmostEqual(text["role_rates"]["CLIENT"], 0.003)
        self.assertAlmostEqual(text["per_hour"], 0.015)
        self.assertEqual(
            out["name"],
            "westcoast-capture-noexternal-line3-nobit-filtered-line8-c15",
        )

    def test_a_role_spread_without_node_rates_is_scaled(self):
        profile = {
            "schema": "sfpp-traffic-profile-v1",
            "name": "p",
            "classes": [{
                "name": "position",
                "per_hour": 0.5,
                "node_rates": {},
                "role_spread": {"CLIENT": [0.5, 0.1, 0.2, 0.3, 0.1]},
            }],
        }
        out = L.scale_profile(profile, 2.0)
        self.assertEqual(
            out["classes"][0]["role_spread"]["CLIENT"], [0.5, 0.2, 0.4, 0.6, 0.2]
        )


if __name__ == "__main__":
    unittest.main()
