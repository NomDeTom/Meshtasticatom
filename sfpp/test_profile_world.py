"""The traffic profile must fit the world it is run on, and the ladder must scale one model."""

import json
import tempfile
import types
import unittest
from pathlib import Path

from sfpp import filter_nobit_world as F
from sfpp import profile_ladder as L
from sfpp import traffic as T


def _nodes(count, relay_only=()):
    relay_only = set(relay_only)
    return [
        types.SimpleNamespace(index=i, role="CLIENT", relay_only=i in relay_only)
        for i in range(count)
    ]


def _role_nodes(roles, relay_only=()):
    relay_only = set(relay_only)
    return [
        types.SimpleNamespace(index=i, role=role, relay_only=i in relay_only)
        for i, role in enumerate(roles)
    ]


def _profile(roles, node_rates=None, external_busy=None, name="p"):
    return {
        "schema": "sfpp-traffic-profile-v1",
        "name": name,
        "world": "base-world",
        "node_count": len(roles),
        "node_table": T.node_table_hash(_role_nodes(roles)),
        "classes": [{
            "name": "position",
            "portnum": 3,
            "per_hour": 0.5,
            "mean_bytes": 20,
            "sigma_bytes": 4,
            "node_fraction": 1.0,
            "node_rates": dict(node_rates or {}),
        }],
        "external_busy": dict(external_busy or {}),
    }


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


class ProfileWorldFit(unittest.TestCase):
    def test_a_profile_keyed_to_another_world_is_refused(self):
        profile = _profile(["ROUTER", "CLIENT", "CLIENT"], {"0": 1.0})
        with self.assertRaisesRegex(ValueError, "keyed to world.*neutral"):
            T.fit_profile_to_world(profile, _nodes(2), world=None)

    def test_an_identity_world_keeps_the_keys(self):
        roles = ["ROUTER", "CLIENT", "CLIENT"]
        profile = _profile(roles, {"0": 1.0, "1": 2.0})
        out = T.fit_profile_to_world(profile, _role_nodes(roles), world=None)
        self.assertEqual(out["classes"][0]["node_rates"], {"0": 1.0, "1": 2.0})

    def test_a_filtered_world_translates_node_rates_and_external_busy(self):
        roles = ["ROUTER", "CLIENT", "CLIENT"]
        profile = _profile(roles, {"0": 1.0, "2": 2.0}, {"2": 7.5})
        run = _role_nodes(["CLIENT", "CLIENT"])
        with tempfile.TemporaryDirectory() as tmp:
            mapping = {
                "schema": "sfpp-index-map-v1",
                "old_to_new": {"0": 0, "2": 1},
                "new_to_old": [0, 2],
                "base_node_count": 3,
                "base_node_table": T.node_table_hash(_role_nodes(roles)),
            }
            (Path(tmp) / "index_map.json").write_text(
                json.dumps(mapping), encoding="utf-8"
            )
            world = Path(tmp) / "topology.json"
            out = T.fit_profile_to_world(profile, run, world=world)
            self.assertEqual(out["classes"][0]["node_rates"], {"0": 1.0, "1": 2.0})
            self.assertEqual(out["external_busy"], {"1": 7.5})
            mix = (_class(node_rates=((0, 1.0), (2, 2.0))),)
            fitted = T.apply_profile_to_mix(mix, profile, run, world=world)
            self.assertEqual(fitted[0].node_rates, ((0, 1.0), (1, 2.0)))

    def test_a_key_on_a_removed_node_is_refused(self):
        roles = ["ROUTER", "CLIENT", "CLIENT"]
        profile = _profile(roles, {"1": 1.0})
        run = _role_nodes(["CLIENT", "CLIENT"])
        with tempfile.TemporaryDirectory() as tmp:
            mapping = {
                "schema": "sfpp-index-map-v1",
                "old_to_new": {"0": 0, "2": 1},
                "new_to_old": [0, 2],
                "base_node_count": 3,
                "base_node_table": T.node_table_hash(_role_nodes(roles)),
            }
            (Path(tmp) / "index_map.json").write_text(
                json.dumps(mapping), encoding="utf-8"
            )
            with self.assertRaisesRegex(ValueError, "removed"):
                T.fit_profile_to_world(
                    profile, run, world=Path(tmp) / "topology.json"
                )

    def test_a_world_neutral_profile_fits_any_world(self):
        profile = {
            "schema": "sfpp-traffic-profile-v1",
            "name": "neutral",
            "world": None,
            "classes": [{
                "name": "position",
                "portnum": 3,
                "per_hour": 0.5,
                "mean_bytes": 20,
                "sigma_bytes": 4,
                "node_fraction": 1.0,
                "node_rates": {},
            }],
            "external_busy": {},
        }
        out = T.fit_profile_to_world(profile, _nodes(2), world=None)
        self.assertEqual(out["classes"][0]["node_rates"], {})

    def test_a_key_on_a_relay_only_node_is_allowed(self):
        roles = ["ROUTER", "CLIENT"]
        profile = _profile(roles, {"1": 1.0})
        out = T.fit_profile_to_world(
            profile, _role_nodes(roles, relay_only={1}), world=None
        )
        self.assertEqual(out["classes"][0]["node_rates"], {"1": 1.0})

    def test_role_mean_profile_is_sensitivity_only_with_relay_exclusion(self):
        doc = T.profile_document("westcoast-v4-3-relays-nobit-filtered")
        self.assertEqual(doc.get("profile_role"), "sensitivity")
        self.assertIs(doc.get("headline"), False)
        self.assertEqual(doc.get("exclude_nodes"), list(range(250, 290)))
        root = Path(__file__).resolve().parent
        role_mean = "westcoast-v4-3-relays-nobit-filtered"
        for path in sorted((root / "campaigns").glob("*.json")):
            spec = json.loads(path.read_text(encoding="utf-8"))
            for cell, flags in (spec.get("cells") or {}).items():
                if "--traffic-profile" not in flags:
                    continue
                profile = flags[flags.index("--traffic-profile") + 1]
                if profile == role_mean:
                    self.assertIn(cell, ("v43", "v43-dd"), path.name)
        for family in ("global", "packet", "presence"):
            spec = json.loads(
                (root / "campaigns" / f"v43-cmp-{family}.json").read_text(
                    encoding="utf-8"))
            self.assertIn("role-mean sensitivity", spec["decision"].lower())
            self.assertIn("relays excluded", spec["decision"])

    def test_a_checked_in_filtered_profile_fits_its_world(self):
        root = Path(__file__).resolve().parents[1]
        topology = root / "sfpp" / "worlds" / "290_westcoast-v4-3-relays" / "topology.json"
        nodes = json.loads(topology.read_text(encoding="utf-8"))["nodes"]
        doc = T.profile_document("westcoast-v4-3-relays-nobit-filtered")
        out = T.fit_profile_to_world(doc, nodes, world=topology)
        self.assertEqual(out["node_table"], doc["node_table"])
        self.assertEqual(
            out["classes"][0]["node_rates"], doc["classes"][0]["node_rates"]
        )


if __name__ == "__main__":
    unittest.main()
