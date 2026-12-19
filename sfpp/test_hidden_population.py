"""Hidden-population overlay dial: frozen hash, nested selection, default identity."""

import hashlib
import json
import random
import unittest
from pathlib import Path
from types import SimpleNamespace

from . import campaign as C
from . import mesh as M
from . import topology_real as TR
from . import traffic as T

ROOT = Path(__file__).resolve().parent
FIXTURE = ROOT / "fixtures" / "hidden-population-v43.json"
FIXTURE_SHA = "35c801ef4cd56a3b8cffdf65995e41d3a9ea1e84225f20377e058ce1f162e21a"
TOPOLOGY = ROOT / "worlds" / "290_westcoast-v4-3-relays" / "topology.json"
SPEC = ROOT / "campaigns" / "v43m-hidden-population.json"
SEEDS = [7, 11, 13, 17, 19]
LEADS = ("presence-m200", "packet-m125", "packet-m150")
TAGS = ("h0", "h050", "h100", "h200", "m050", "m100", "m200")


def _scenario():
    return TR.load_topology(TOPOLOGY)


class HiddenOverlay(unittest.TestCase):
    def test_fixture_is_frozen_and_hashed(self):
        raw = FIXTURE.read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(), FIXTURE_SHA)
        doc = json.loads(raw)
        self.assertEqual(doc["schema"], "sfpp-hidden-population-v1")
        self.assertEqual(doc["base_node_count"], 290)
        self.assertEqual(doc["base_node_table"], "2b743269a88e")
        self.assertEqual(doc["hidden_node_start"], 290)
        self.assertEqual(doc["hidden_node_count"], 758)
        self.assertEqual(doc["hidden_link_count"], 1813)
        self.assertEqual(len(doc["nodes"]), 758)
        self.assertEqual([n["index"] for n in doc["nodes"]], list(range(290, 1048)))
        self.assertEqual(len(doc["links"]), 1813)
        for node in doc["nodes"]:
            self.assertFalse(node["archive"])
            self.assertFalse(node["observer"])
            self.assertFalse(node["holdout"])
        for link in doc["links"]:
            self.assertTrue((link["a"] >= 290) or (link["b"] >= 290))
            if "avail" in link:
                self.assertEqual(link["avail_base"], link["avail"])

    def test_default_off_and_zero_identity_draw_nothing(self):
        scenario = _scenario()
        links = dict(scenario.links)
        rng = random.Random(7)
        before = rng.getstate()
        out, meta = C.apply_hidden_population(scenario, None)
        self.assertIs(out, scenario)
        self.assertIsNone(meta)
        out, meta = C.apply_hidden_population(scenario, 0)
        self.assertIs(out, scenario)
        self.assertIsNone(meta)
        self.assertEqual(scenario.links, links)
        self.assertEqual(len(scenario.points), 290)
        self.assertEqual(rng.getstate(), before)
        parser = C.build_parser(length_defaults="legacy")
        opts = parser.parse_args([])
        self.assertIsNone(opts.hidden_population_scale)
        C.validate_hidden_population_options(opts)
        for value in ("-0.5", "nan", "inf"):
            opts = parser.parse_args(["--hidden-population-scale", value])
            with self.assertRaisesRegex(ValueError, "hidden-population"):
                C.validate_hidden_population_options(opts)
        opts = parser.parse_args(["--hidden-population-scale", "0"])
        C.validate_hidden_population_options(opts)
        self.assertEqual(opts.hidden_population_scale, 0.0)

    def test_active_selection_nested_and_order_invariant(self):
        indices = list(range(290, 1048))
        counts = {0.5: 234, 1.0: 467, 2.0: 758}
        active = {h: set(C.select_hidden_active_nodes(indices, h))
                  for h in counts}
        for h, count in counts.items():
            self.assertEqual(len(active[h]), count)
            ranked = sorted(indices, key=lambda i: (
                hashlib.sha256(f"hidden-population-v1|{i}".encode()).digest(), i))
            self.assertEqual(active[h], set(ranked[:count]))
        self.assertTrue(active[0.5] <= active[1.0] <= active[2.0])
        shuffled = list(indices)
        random.Random(13).shuffle(shuffled)
        for h in counts:
            self.assertEqual(set(C.select_hidden_active_nodes(shuffled, h)),
                             active[h])
        self.assertEqual(C.select_hidden_active_nodes(indices, 4.0),
                         C.select_hidden_active_nodes(indices, 2.0))

    def test_apply_overlay_extends_scenario_and_preserves_base(self):
        base = _scenario()
        before_points = list(base.points)
        before_roles = list(base.roles)
        before_links = dict(base.links)
        before_avail = dict(base.link_availability)
        rng = random.Random(7)
        before_state = rng.getstate()
        out, meta = C.apply_hidden_population(base, 0.5)
        self.assertEqual(rng.getstate(), before_state)
        self.assertIsNot(out, base)
        self.assertEqual(len(base.points), 290)
        self.assertEqual(len(out.points), 1048)
        self.assertEqual(out.points[:290], before_points)
        self.assertEqual(out.roles[:290], before_roles)
        self.assertEqual(len(out.links), 1839 + 1813)
        self.assertEqual(len(out.link_availability), 1839 + 1540)
        self.assertEqual(len(out.link_availability_base), 1839 + 1540)
        for pair, value in before_links.items():
            self.assertEqual(out.links[pair], value)
            self.assertEqual(out.link_availability[pair], before_avail[pair])
        self.assertEqual(out.hidden_node_start, 290)
        self.assertEqual(meta["scale"], 0.5)
        self.assertEqual(meta["active_count"], 234)
        self.assertEqual(meta["overlay_sha256"], FIXTURE_SHA)
        self.assertEqual(meta["hidden_node_count"], 758)
        self.assertEqual(meta["hidden_link_count"], 1813)
        self.assertEqual(len(out.observers), len(base.observers))
        self.assertEqual(out.archives, base.archives)
        self.assertFalse(set(range(290, 1048)) & set(out.observers))
        self.assertFalse(set(range(290, 1048)) & set(out.archives))
        active = set(C.select_hidden_active_nodes(range(290, 1048), 0.5))
        self.assertEqual({i for i in range(290, 1048) if not out.relay_only[i]},
                         active)
        self.assertTrue(all(out.relay_only[i] for i in range(290, 1048)
                            if i not in active))

    def test_hidden_mix_remaps_outside_profile_without_shared_rng(self):
        rng = random.Random(7)
        before = rng.getstate()
        mix = C._hidden_population_mix()
        self.assertEqual(rng.getstate(), before)
        names = {cls.name: cls for cls in mix}
        self.assertIn("position", names)
        self.assertIn("nodeinfo", names)
        self.assertIn("telemetry", names)
        for name in ("position", "nodeinfo", "telemetry"):
            keys = [index for index, _rate in names[name].node_rates]
            self.assertTrue(keys)
            self.assertGreaterEqual(min(keys), 290)
            self.assertLessEqual(max(keys), 1047)
            self.assertEqual(keys, sorted(keys))

    def test_hidden_origin_is_absent_from_visible_reception(self):
        hidden = SimpleNamespace(origin_class="hidden", id=1, kind="position",
                                 invisible=False, proxy=False, tail=False,
                                 synthetic=False, composer=290, portnum=3,
                                 hops_taken=lambda: 0)
        self.assertEqual(C._packet_origin_class(hidden), "hidden")
        fake = SimpleNamespace(warmup_ms=0)
        C.Campaign._note_class_reception(fake, SimpleNamespace(index=14),
                                         hidden, -100.0)
        self.assertFalse(hasattr(fake, "observer_by_class"))
        self.assertFalse(hasattr(fake, "heard_by_class"))
        node = SimpleNamespace(index=14)
        C.Campaign._on_receive(fake, node, hidden, -100.0, 9.0)
        self.assertFalse(hasattr(fake, "class_campaigns"))

    def test_hidden_nodes_are_hidden_origin_and_visible_relay_keeps_in_world(self):
        mesh = SimpleNamespace(hidden_nodes=frozenset({290}), no_bit_nodes=frozenset())
        self.assertEqual(M.Mesh.node_origin_class(mesh, 290), "hidden")
        self.assertEqual(M.Mesh.node_origin_class(mesh, 1), "in_world")
        packet = M.Packet(1, 1, 3, 20, kind="position")
        packet.origin_class = "in_world"
        relay = packet.copy()
        self.assertEqual(relay.origin_class, "in_world")


class HiddenPopulationSpec(unittest.TestCase):
    def _spec(self):
        return json.loads(SPEC.read_text())

    def test_spec_has_h_ladder_and_matched_load_arms(self):
        spec = self._spec()
        self.assertEqual(spec["name"], "v43m-hidden-population")
        self.assertEqual(spec["schema"], "sfpp-campaign-spec-v1")
        self.assertEqual(spec["tool"], "campaign")
        self.assertEqual(spec["seeds"], SEEDS)
        self.assertEqual(sorted(spec["cells"]), ["v43m-dd-r1", "v43m-r1"])
        arms = spec["arms"]
        self.assertEqual(set(arms), {
            f"{lead}-{tag}" for lead in LEADS for tag in TAGS})
        self.assertEqual(len(arms) * len(spec["cells"]) * len(SEEDS), 210)
        parser = C.build_parser(length_defaults="legacy")
        for cell, cflags in spec["cells"].items():
            for lead in LEADS:
                for tag in TAGS:
                    arm = f"{lead}-{tag}"
                    opts = parser.parse_args(
                        spec["base"] + cflags + arms[arm])
                    if tag == "h0":
                        self.assertEqual(opts.hidden_population_scale, 0.0, arm)
                        self.assertEqual(opts.invisible_traffic_scale, 1.0, arm)
                    elif tag.startswith("h"):
                        self.assertAlmostEqual(
                            opts.hidden_population_scale,
                            {"h050": 0.5, "h100": 1.0, "h200": 2.0}[tag], 6)
                        self.assertEqual(opts.invisible_traffic_scale, 1.0, arm)
                    else:
                        self.assertAlmostEqual(
                            opts.hidden_population_scale,
                            {"m050": 0.5, "m100": 1.0, "m200": 2.0}[tag], 6)
                        self.assertAlmostEqual(
                            opts.invisible_traffic_scale,
                            {"m050": 0.70, "m100": 0.35, "m200": 0.0}[tag], 6)


