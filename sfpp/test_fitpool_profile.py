"""Proposal 4: all on-air fit-pool rates for nodes 0-249 and capture-sender active set.

The old measured v4-3 profile carried v4-2b rates for nodes 0-249 and role rates for
every on-air class except position/nodeinfo/telemetry.  The fit-pool profile regenerates
nodes 0-249 node_rates for all on-air classes from the 48 h v4-3 fit pool, keeps the
coverage-corrected measured relay rates at 250-289, and records the capture sender set
(262 nodes: 223 in 0-249 + 39 relays) for apply_source_fit.
"""

import json
import tempfile
import types
import unittest
from pathlib import Path

from sfpp import traffic as T

ROOT = Path(__file__).resolve().parent
PROFILES = ROOT / "profiles"
NEW_NAME = "westcoast-v4-3-relays-measured-fitpool"
OLD_NAME = "westcoast-v4-3-relays-measured"
ON_AIR = ("dm", "mesh_beacon", "node_status", "nodeinfo", "nodeinfo_directed",
          "position", "position_directed", "routing", "store_forward", "telemetry",
          "text", "traceroute")


def load(name):
    return json.loads((PROFILES / f"{name}.json").read_text())


class FitPoolProfile(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.doc = load(NEW_NAME)
        cls.old = load(OLD_NAME)

    def test_profile_is_registered_beside_the_old_profile(self):
        self.assertIn(NEW_NAME, T.PROFILES)
        self.assertIn(OLD_NAME, T.PROFILES)
        mix = T.mix_for_profile(NEW_NAME)
        self.assertEqual(len(mix), len(self.doc["classes"]))
        self.assertEqual(self.doc["world"], "290_westcoast-v4-3-relays")
        self.assertEqual(self.doc["node_count"], 290)

    def test_every_on_air_class_has_zero_filled_rates_for_all_nodes(self):
        classes = {c["name"]: c for c in self.doc["classes"]}
        for name in ON_AIR:
            rates = classes[name]["node_rates"]
            self.assertEqual(sorted(int(k) for k in rates), list(range(290)), name)
            positives = [i for i in range(250) if float(rates[str(i)]) > 0]
            self.assertTrue(positives or name == "dm", name)
        for name in ("neighbourinfo", "neighbourinfo_nolora", "map_report"):
            self.assertFalse(classes[name].get("node_rates"), name)

    def test_fit_pool_rates_and_active_senders_match_the_capture(self):
        active = self.doc["source_fit_active_senders"]
        self.assertEqual(len(active), 262)
        self.assertEqual(len(set(active)), 262)
        self.assertEqual(len([i for i in active if i < 250]), 223)
        self.assertEqual(len([i for i in active if i >= 250]), 39)
        for added in (36, 104, 108, 139, 168):
            self.assertIn(added, active)
        self.assertNotIn(271, active)
        classes = {c["name"]: c for c in self.doc["classes"]}
        self.assertEqual(classes["traceroute"]["node_rates"]["53"], 0.0)
        self.assertEqual(classes["text"]["node_rates"]["53"], 0.0)
        self.assertEqual(classes["nodeinfo_directed"]["node_rates"]["53"], 0.1875)
        self.assertEqual(classes["position"]["node_rates"]["49"], 1.8125)
        # Old measured profile still carries the v4-2b/role-rate values.
        old_classes = {c["name"]: c for c in self.old["classes"]}
        self.assertEqual(old_classes["text"]["node_rates"]["53"], 0.0012)
        self.assertEqual(old_classes["nodeinfo_directed"]["node_rates"]["53"], 0.01945)

    def test_class_rate_uses_zero_fit_rate_not_the_old_role_average(self):
        mix = T.load_profile(NEW_NAME)
        old_mix = T.load_profile(OLD_NAME)
        mesh = types.SimpleNamespace(
            nodes=[types.SimpleNamespace(role="CLIENT", relay_only=False)
                   for _ in range(290)], node_hop_limit=None)
        for candidate_mix in (mix, old_mix):
            gen = object.__new__(T.Generator)
            gen.mix = candidate_mix
            gen.mesh = mesh
            gen.rate_by_node = {}
            gen.role_rate_setup = {}
            gen.density = 1.0
            gen.throttle = {}
            gen.text_scale = 1.0
            if candidate_mix is mix:
                self.assertEqual(gen.class_rate("traceroute", 53), 0.0)
                self.assertEqual(gen.class_rate("text", 53), 0.0)
                self.assertAlmostEqual(gen.class_rate("nodeinfo_directed", 53),
                                       0.1875, places=6)
            else:
                self.assertEqual(gen.class_rate("text", 53), 0.0012)

    def test_apply_source_fit_aligns_active_set_when_profile_declares_it(self):
        replay = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
        path = Path(replay.name)
        try:
            replay.write(json.dumps({
                "window": [1796256000.0, 1796277600.0],
                "packets": [
                    {"src": 0, "hop_limit": 7, "proxy": False, "tail": False},
                    {"src": 2, "hop_limit": 3, "proxy": False, "tail": False},
                ]}))
            replay.close()
            mesh = types.SimpleNamespace(
                nodes=[types.SimpleNamespace(relay_only=False) for _ in range(290)],
                node_hop_limit=None)
            setup = T.apply_source_fit(mesh, path, profile=self.doc)
            active = set(self.doc["source_fit_active_senders"])
            self.assertEqual(setup["active_sources"], 262)
            self.assertTrue(setup.get("active_senders_from_profile"))
            self.assertEqual(
                [i for i, n in enumerate(mesh.nodes) if not n.relay_only],
                sorted(active))
            self.assertTrue(mesh.nodes[271].relay_only)
            self.assertFalse(mesh.nodes[36].relay_only)
            # A profile without a declaration keeps the legacy replay membership.
            undeclared = {k: v for k, v in self.old.items()
                          if k != "source_fit_active_senders"}
            mesh2 = types.SimpleNamespace(
                nodes=[types.SimpleNamespace(relay_only=False) for _ in range(290)],
                node_hop_limit=None)
            setup2 = T.apply_source_fit(mesh2, path, profile=undeclared)
            self.assertEqual(setup2["active_sources"], 2)
            self.assertNotIn("active_senders_from_profile", setup2)
            self.assertEqual([i for i, n in enumerate(mesh2.nodes) if not n.relay_only],
                             [0, 2])
            with self.assertRaisesRegex(ValueError, "outside"):
                T.apply_source_fit(mesh2, path, profile={
                    "source_fit_active_senders": [290]})
        finally:
            path.unlink(missing_ok=True)


if __name__ == "__main__":
    unittest.main()
