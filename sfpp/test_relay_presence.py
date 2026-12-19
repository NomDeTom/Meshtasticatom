"""Relay-role presence and evidence-class availability dials: default off, deterministic."""

import json
import random
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from . import campaign as C
from . import mesh as M
from . import topology_real as TR

ROOT = Path(__file__).resolve().parent
SPEC = ROOT / "campaigns" / "v43m-relay-presence.json"
LEADS = ("presence-m200", "packet-m125", "packet-m150")
LEAD_FLAGS = {
    "presence-m200": ["--availability-field", "avail", "--availability-k", "1",
                      "--availability-uniform-sources", "--availability-scale", "2.00"],
    "packet-m125": ["--availability-field", "avail_base", "--availability-k", "1",
                    "--availability-uniform-sources", "--availability-scale", "1.25"],
    "packet-m150": ["--availability-field", "avail_base", "--availability-k", "1",
                    "--availability-uniform-sources", "--availability-scale", "1.50"],
}
STEPS = {
    "b080": 0.80, "b090": 0.90, "b100": 1.00, "b110": 1.10,
    "b120": 1.20, "b130": 1.30, "b145": 1.45,
}


def _world():
    return {
        "schema": "sfpp-topology-v4",
        "preset": "MEDIUM_FAST",
        "node_count": 3,
        "archive_count": 1,
        "nodes": [
            {"index": 0, "x": 0.0, "y": 0.0, "role": "ROUTER", "archive": True,
             "observer": True, "holdout": False, "height_m": 10.0},
            {"index": 1, "x": 1000.0, "y": 0.0, "role": "CLIENT", "archive": False,
             "observer": True, "holdout": False, "height_m": 1.5},
            {"index": 2, "x": 2000.0, "y": 0.0, "role": "ROUTER_LATE", "archive": False,
             "observer": True, "holdout": True, "height_m": 1.5},
        ],
        "links": [
            {"a": 0, "b": 1, "snr": 4.0, "avail": 0.30, "avail_kind": "success",
             "avail_source": "table", "avail_base": 0.40, "avail_base_kind": "table",
             "snr_source": "measured", "samples": 4, "evidence_class": "traceroute"},
            {"a": 1, "b": 0, "snr": -20.0, "avail": 0.25, "avail_kind": "listing",
             "avail_source": "table", "avail_base": 0.20, "avail_base_kind": "table",
             "snr_source": "measured", "samples": 4, "evidence_class": "direct"},
            {"a": 1, "b": 2, "snr": -6.0, "avail": 0.20, "avail_kind": "success",
             "avail_source": "table", "avail_base": 0.30, "avail_base_kind": "table",
             "snr_source": "measured", "samples": 4, "evidence_class": "neighborinfo"},
            {"a": 0, "b": 2, "snr": -9.0, "avail": 0.90, "avail_kind": "success",
             "avail_source": "table", "avail_base": 0.96, "avail_base_kind": "table",
             "snr_source": "measured", "samples": 4, "evidence_class": "traceroute"}
        ],
        "sense": [[0, 1, -110.0]],
        "radio_model": {"deterministic": True, "default_noise_dbm": -109.5},
        "observed": {"builder": "raw", "sources": {"anonymised": True},
                     "components": [3]},
    }


def _scenario(world=None):
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "w.json"
        path.write_text(json.dumps(world or _world()), encoding="utf-8")
        return TR.load_topology(path)


def _line_world(directory):
    nodes = [
        {"index": index, "x": index * 100.0, "y": 0.0,
         "role": "ROUTER" if index == 0 else "CLIENT",
         "archive": index == 0}
        for index in range(5)
    ]
    links = [
        {"a": a, "b": b, "snr": 12.0 if a == b else -20.0,
         "avail": 0.5, "avail_base": 0.6, "avail_source": "table",
         "avail_base_kind": "table", "evidence_class": "traceroute"}
        for a, b in ((0, 1), (1, 0), (1, 2), (2, 1), (2, 3), (3, 2), (3, 4), (4, 3))
    ]
    path = Path(directory) / "topology.json"
    path.write_text(json.dumps({
        "schema": "sfpp-topology-v4",
        "nodes": nodes,
        "links": links,
        "sense": [[0, 1, -110.0]],
        "radio_model": {"deterministic": True, "default_noise_dbm": -109.5},
    }), encoding="utf-8")
    return str(path)


class RelayPresenceDial(unittest.TestCase):
    def test_default_off_returns_maps_untouched_and_draws_nothing(self):
        scenario = _scenario()
        base = scenario.link_availability
        base_base = scenario.link_availability_base
        vals, _ = C._availability_field_pair(scenario, "avail")
        self.assertIs(vals, base)
        vals, _ = C._availability_field_pair(scenario, "avail_base")
        self.assertIs(vals, base_base)
        parser = C.build_parser(length_defaults="legacy")
        opts = parser.parse_args([])
        self.assertIsNone(opts.relay_presence_base)
        self.assertIsNone(opts.availability_evidence_scale)
        C.validate_availability_options(opts)
        rng = random.Random(7)
        before = rng.getstate()
        C._availability_field_pair(scenario, "avail", relay_presence_base=1.2)
        self.assertEqual(rng.getstate(), before)

    def test_relay_base_scales_router_touching_links_only_and_clamps(self):
        scenario = _scenario()
        before_links = dict(scenario.links)
        before_avail = dict(scenario.link_availability)
        before_base = dict(scenario.link_availability_base)
        before_sense = list(scenario.sense)
        self.assertEqual(scenario.link_evidence_class[(0, 1)], "traceroute")
        for field in ("avail", "avail_base"):
            stored = dict(scenario.link_availability if field == "avail"
                           else scenario.link_availability_base)
            one, sources = C._availability_field_pair(
                scenario, field, relay_presence_base=1.0)
            self.assertEqual(one, stored)
            self.assertEqual(sources, scenario.link_availability_source)
            hi, _ = C._availability_field_pair(
                scenario, field, relay_presence_base=1.2)
            # Router/touching links scale: (0,1), (1,0), (1,2), (0,2) all touch a router.
            self.assertAlmostEqual(hi[(0, 1)], min(0.98, stored[(0, 1)] * 1.2), places=12)
            self.assertAlmostEqual(hi[(1, 0)], min(0.98, stored[(1, 0)] * 1.2), places=12)
            self.assertAlmostEqual(hi[(1, 2)], min(0.98, stored[(1, 2)] * 1.2), places=12)
            self.assertAlmostEqual(hi[(0, 2)], 0.98, places=12)
        # Client-client link is untouched by construction; add one to prove the rule.
        world = _world()
        world["links"].append({
            "a": 1, "b": 1, "snr": -3.0, "avail": 0.20, "avail_base": 0.30,
            "avail_source": "table", "avail_base_kind": "table",
            "evidence_class": "direct"})
        world["nodes"][1]["role"] = "CLIENT"
        w2 = _world()
        w2["links"].append({
            "a": 3, "b": 4, "snr": -3.0, "avail": 0.20, "avail_base": 0.30,
            "avail_source": "table", "avail_base_kind": "table",
            "evidence_class": "direct"})
        w2["nodes"].extend([
            {"index": 3, "x": 10.0, "y": 0.0, "role": "CLIENT", "height_m": 1.5},
            {"index": 4, "x": 20.0, "y": 0.0, "role": "CLIENT_MUTE", "height_m": 1.5}])
        w2["node_count"] = 5
        sc2 = _scenario(w2)
        vals, _ = C._availability_field_pair(sc2, "avail", relay_presence_base=0.8)
        self.assertEqual(vals[(3, 4)], 0.20)
        self.assertEqual(scenario.links, before_links)
        self.assertEqual(scenario.link_availability, before_avail)
        self.assertEqual(scenario.link_availability_base, before_base)
        self.assertEqual(scenario.sense, before_sense)

    def test_evidence_scale_targets_evidence_class_with_same_clamp(self):
        scenario = _scenario()
        for field in ("avail", "avail_base"):
            stored = dict(scenario.link_availability if field == "avail"
                          else scenario.link_availability_base)
            vals, _ = C._availability_field_pair(
                scenario, field, evidence_scale={"traceroute": 1.2})
            self.assertAlmostEqual(vals[(0, 1)], stored[(0, 1)] * 1.2, places=12)
            self.assertEqual(vals[(1, 0)], stored[(1, 0)])
            self.assertEqual(vals[(1, 2)], stored[(1, 2)])
            self.assertAlmostEqual(vals[(0, 2)], 0.98, places=12)
            # Unknown label changes nothing but still returns a copy when active.
            same, _ = C._availability_field_pair(
                scenario, field, evidence_scale={"listing": 1.2})
            self.assertEqual(same, stored)
            self.assertIsNot(same, stored)

    def test_clamp_keeps_out_of_range_stored_values_and_exact_identity(self):
        world = _world()
        world["links"][0]["avail_base"] = 0.0013
        world["links"][2]["avail_base"] = 1.0
        scenario = _scenario(world)
        one, _ = C._availability_field_pair(
            scenario, "avail_base", relay_presence_base=1.0)
        self.assertEqual(one, scenario.link_availability_base)
        low, _ = C._availability_field_pair(
            scenario, "avail_base", relay_presence_base=0.8)
        self.assertAlmostEqual(low[(0, 1)], 0.0013 * 0.8, places=12)
        hi, _ = C._availability_field_pair(
            scenario, "avail_base", relay_presence_base=1.2)
        self.assertAlmostEqual(hi[(0, 1)], 0.0013 * 1.2, places=12)
        self.assertEqual(hi[(1, 2)], 1.0)
        self.assertEqual(hi[(0, 2)], 0.98)
        self.assertAlmostEqual(hi[(1, 0)], 0.20 * 1.2, places=12)

    def test_refusals(self):
        parser = C.build_parser(length_defaults="legacy")
        for value in ("0", "-0.5", "nan", "inf"):
            opts = parser.parse_args(["--relay-presence-base", value])
            with self.assertRaisesRegex(ValueError, "relay-presence-base"):
                C.validate_availability_options(opts)
        ok = parser.parse_args([
            "--relay-presence-base", "1.2",
            "--availability-evidence-scale", "traceroute=1.2"])
        C.validate_availability_options(ok)
        self.assertEqual(ok.relay_presence_base, 1.2)
        self.assertEqual(ok.availability_evidence_scale, ["traceroute=1.2"])
        for bad in ("traceroute", "=1.2", "traceroute=1.2=3"):
            opts = parser.parse_args(["--availability-evidence-scale", bad])
            with self.assertRaisesRegex(ValueError, "availability-evidence-scale"):
                C.validate_availability_options(opts)
        for bad in ("traceroute=0", "traceroute=-1", "traceroute=nan",
                    "traceroute=x", "traceroute=inf"):
            opts = parser.parse_args(["--availability-evidence-scale", bad])
            with self.assertRaisesRegex(ValueError, "availability-evidence-scale"):
                C.validate_availability_options(opts)

    def test_probe_and_run_use_transform_and_metadata_only_when_active(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = _line_world(tmp)
            base_args = [
                "--topology-file", path,
                "--topology-inclusion", "all",
                "--protocol", "none",
                "--preset", "SHORT_FAST",
                "--hours", "0.05",
                "--no-charts",
                "--traffic-profile", "neutral",
                "--allow-dirty",
            ]
            parser = C.build_parser(length_defaults="legacy")
            off_opts = parser.parse_args(base_args)
            on_opts = parser.parse_args(
                base_args + ["--relay-presence-base", "1.2"])
            ev_opts = parser.parse_args(
                base_args + ["--availability-evidence-scale", "traceroute=1.2"])
            real_build = M.build
            seen = []

            def spy(*args, **kwargs):
                if kwargs.get("scenario") is not None:
                    seen.append((kwargs.get("fixed_links"),
                                 kwargs.get("link_availability")))
                return real_build(*args, **kwargs)

            with mock.patch.object(M, "build", side_effect=spy):
                off = C.Campaign(off_opts, 1)
                on = C.Campaign(on_opts, 1)
                ev = C.Campaign(ev_opts, 1)
            try:
                off_avail = off.scenario.link_availability
                expected = {
                    pair: (min(0.98, max(0.02, value * 1.2))
                           if pair[0] in (0,) or pair[1] in (0,) else value)
                    for pair, value in off_avail.items()
                }
                self.assertEqual(on.mesh.link_availability, expected)
                self.assertIsNot(on.mesh.link_availability, on.scenario.link_availability)
                ev_expected = {
                    pair: min(0.98, max(0.02, value * 1.2))
                    for pair, value in off_avail.items()
                }
                self.assertEqual(ev.mesh.link_availability, ev_expected)
                self.assertEqual(on.scenario.link_availability, off_avail)
                self.assertEqual(off.mesh.link_availability, off_avail)
                self.assertEqual(len(seen), 6)
                self.assertIsNone(seen[0][1])
                self.assertIs(seen[1][1], off.scenario.link_availability)
                self.assertEqual(seen[3][1], expected)
                self.assertIsNot(seen[3][1], on.scenario.link_availability)
                self.assertEqual(seen[5][1], ev_expected)
                self.assertEqual(on.scenario.link_availability_base,
                                 off.scenario.link_availability_base)
                self.assertEqual(on.scenario.sense, off.scenario.sense)
            finally:
                off.close()
                on.close()
                ev.close()

            off_report = C.run_once(parser.parse_args(base_args), seed=1)
            on_report = C.run_once(parser.parse_args(base_args + [
                "--relay-presence-base", "1.2"]), seed=1)
            self.assertNotIn("relay_presence_base", off_report["opts"])
            self.assertNotIn("availability_evidence_scale", off_report["opts"])
            self.assertEqual(on_report["opts"]["relay_presence_base"], 1.2)


class RelayPresenceSpec(unittest.TestCase):
    def test_spec_has_eight_steps_on_six_lead_arms_and_five_seeds(self):
        spec = json.loads(SPEC.read_text())
        self.assertEqual(spec["schema"], "sfpp-campaign-spec-v1")
        self.assertEqual(spec["tool"], "campaign")
        self.assertEqual(spec["world"], "none")
        self.assertFalse(spec["schedule"])
        self.assertEqual(spec["seeds"], [7, 11, 13, 17, 19])
        self.assertEqual(set(spec["cells"]), {"v43m-r1", "v43m-dd-r1"})
        self.assertEqual(spec["base"][-4:],
                         ["--rx-busy-mode", "firmware-split", "--rx-crc-share", "1.0"])
        self.assertNotIn("commit", spec)
        tags = set(STEPS) | {"t06"}
        want = {f"{lead}-{tag}" for lead in LEADS for tag in tags}
        self.assertEqual(set(spec["arms"]), want)
        self.assertEqual(len(spec["arms"]) * len(spec["cells"]) * len(spec["seeds"]),
                         240)
        parser = C.build_parser(length_defaults="legacy")
        for cell, cflags in spec["cells"].items():
            dedup = cell == "v43m-dd-r1"
            for arm, aflags in spec["arms"].items():
                lead, tag = arm.rsplit("-", 1)
                self.assertEqual(aflags[:len(LEAD_FLAGS[lead])], LEAD_FLAGS[lead], arm)
                opts = parser.parse_args(spec["base"] + cflags + aflags)
                C.validate_availability_options(opts)
                if tag == "t06":
                    self.assertEqual(opts.relay_presence_base, None)
                    self.assertEqual(opts.availability_evidence_scale,
                                     ["traceroute=1.2"])
                else:
                    self.assertEqual(opts.relay_presence_base, STEPS[tag], arm)
                    self.assertIsNone(opts.availability_evidence_scale)
                self.assertEqual(opts.position_relay_dedup, dedup, (cell, arm))
                self.assertTrue(opts.topology_file.endswith(
                    "topology-dedup.json" if dedup else "topology.json"), (cell, arm))


if __name__ == "__main__":
    unittest.main()
