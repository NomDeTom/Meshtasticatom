"""SNR stretch dial about the -12 dB pivot: default off, deterministic, no RNG."""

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
SPEC = ROOT / "campaigns" / "v43m-snr-stretch.json"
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
    "s055": 0.55, "s070": 0.70, "s085": 0.85, "s100": 1.00,
    "s115": 1.15, "s130": 1.30, "s150": 1.50, "s170": 1.70,
}


def _world():
    return {
        "schema": "sfpp-topology-v4",
        "preset": "MEDIUM_FAST",
        "node_count": 2,
        "archive_count": 1,
        "nodes": [
            {"index": 0, "x": 0.0, "y": 0.0, "role": "ROUTER", "archive": True,
             "observer": True, "holdout": False, "height_m": 10.0},
            {"index": 1, "x": 1000.0, "y": 0.0, "role": "CLIENT", "archive": False,
             "observer": True, "holdout": True, "height_m": 1.5},
        ],
        "links": [
            {"a": 0, "b": 1, "snr": 4.0, "avail": 0.75, "avail_kind": "success",
             "avail_source": "table", "avail_base": 0.8, "avail_base_kind": "table",
             "snr_source": "measured", "samples": 4},
            {"a": 1, "b": 0, "snr": -20.0, "avail": 0.25, "avail_kind": "listing",
             "avail_source": "synthesised-forward", "avail_base": 0.4,
             "avail_base_kind": "synthesised-forward",
             "snr_source": "measured", "samples": 4},
        ],
        "sense": [[0, 1, -110.0]],
        "radio_model": {"deterministic": True, "default_noise_dbm": -109.5},
        "observed": {"builder": "raw", "sources": {"anonymised": True},
                     "components": [2]},
    }


def _scenario(world=None):
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "w.json"
        path.write_text(json.dumps(world or _world()), encoding="utf-8")
        return TR.load_topology(path)


def _line_world(directory):
    nodes = [
        {"index": index, "x": index * 100.0, "y": 0.0,
         "role": "REPEATER" if index == 0 else "CLIENT",
         "archive": index == 0}
        for index in range(5)
    ]
    links = [
        {"a": a, "b": b, "snr": 12.0 if a == b else -20.0,
         "avail": 0.5, "avail_base": 0.6, "avail_source": "table",
         "avail_base_kind": "table"}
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


class SnrStretchDial(unittest.TestCase):
    def test_default_off_returns_links_untouched_and_draws_nothing(self):
        links = {(0, 1): 4.0, (1, 0): -20.0}
        self.assertIs(C._snr_stretch_links(links), links)
        self.assertEqual(C._snr_stretch_links(links), links)
        parser = C.build_parser(length_defaults="legacy")
        opts = parser.parse_args([])
        self.assertIsNone(opts.snr_stretch_s)
        self.assertEqual(opts.snr_stretch_pivot, -12.0)
        C.validate_snr_stretch_options(opts)
        rng = random.Random(7)
        before = rng.getstate()
        C._snr_stretch_links(links, 0.55, -12.0)
        self.assertEqual(rng.getstate(), before)

    def test_transform_pinned_on_a_toy_topology_and_leaves_other_fields_alone(self):
        scenario = _scenario()
        before_links = dict(scenario.links)
        before_sense = list(scenario.sense)
        before_avail = dict(scenario.link_availability)
        before_base = dict(scenario.link_availability_base)
        out = C._snr_stretch_links(scenario.links, 1.3, -12.0)
        self.assertEqual(out, {
            (0, 1): round(-12.0 + 1.3 * (4.0 + 12.0), 3),
            (1, 0): round(-12.0 + 1.3 * (-20.0 + 12.0), 3),
        })
        self.assertEqual(out, C._snr_stretch_links(scenario.links, 1.3, -12.0))
        self.assertEqual(scenario.links, before_links)
        self.assertEqual(scenario.sense, before_sense)
        self.assertEqual(scenario.link_availability, before_avail)
        self.assertEqual(scenario.link_availability_base, before_base)
        for step in (0.55, 0.70, 1.00, 1.70):
            self.assertEqual(
                C._snr_stretch_links(scenario.links, step, -12.0)[(0, 1)],
                round(-12.0 + step * 16.0, 3),
            )
        self.assertEqual(
            C._snr_stretch_links(scenario.links, 1.3, -6.0)[(0, 1)],
            round(-6.0 + 1.3 * (4.0 + 6.0), 3),
        )

    def test_refusals(self):
        parser = C.build_parser(length_defaults="legacy")
        opts = parser.parse_args(["--snr-stretch-pivot", "-6"])
        with self.assertRaisesRegex(ValueError, "snr-stretch-pivot.*snr-stretch"):
            C.validate_snr_stretch_options(opts)
        for value in ("0", "-0.5", "nan", "inf"):
            opts = parser.parse_args(["--snr-stretch", value])
            with self.assertRaisesRegex(ValueError, "snr-stretch"):
                C.validate_snr_stretch_options(opts)
        ok = parser.parse_args([
            "--snr-stretch", "1.3", "--snr-stretch-pivot", "-6"])
        C.validate_snr_stretch_options(ok)
        self.assertEqual(ok.snr_stretch_s, 1.3)
        self.assertEqual(ok.snr_stretch_pivot, -6.0)

    def test_probe_and_run_get_the_same_transform_and_metadata_only_when_active(self):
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
            on_opts = parser.parse_args(base_args + ["--snr-stretch", "1.3"])
            real_build = M.build
            seen = []

            def spy(*args, **kwargs):
                if kwargs.get("scenario") is not None:
                    seen.append(kwargs.get("fixed_links"))
                return real_build(*args, **kwargs)

            with mock.patch.object(M, "build", side_effect=spy):
                off = C.Campaign(off_opts, 1)
                on = C.Campaign(on_opts, 1)
            try:
                self.assertIs(off.mesh.fixed_links, off.scenario.links)
                expected = C._snr_stretch_links(off.scenario.links, 1.3, -12.0)
                self.assertEqual(len(seen), 4)
                for fixed in seen[:2]:
                    self.assertIs(fixed, off.scenario.links)
                for fixed in seen[2:]:
                    self.assertEqual(fixed, expected)
                    self.assertIsNot(fixed, on.scenario.links)
                self.assertEqual(on.scenario.sense, off.scenario.sense)
                self.assertEqual(on.scenario.link_availability,
                                 off.scenario.link_availability)
                self.assertEqual(on.scenario.link_availability_base,
                                 off.scenario.link_availability_base)
                self.assertEqual(on.scenario.links, off.scenario.links)
                self.assertEqual(on.opts.snr_stretch_s, 1.3)
                self.assertEqual(on.opts.snr_stretch_pivot, -12.0)
            finally:
                off.close()
                on.close()

            off_report = C.run_once(parser.parse_args(base_args), seed=1)
            on_report = C.run_once(
                parser.parse_args(base_args + ["--snr-stretch", "1.3"]), seed=1)
            self.assertNotIn("snr_stretch_s", off_report["opts"])
            self.assertNotIn("snr_stretch_pivot", off_report["opts"])
            self.assertEqual(on_report["opts"]["snr_stretch_s"], 1.3)
            self.assertEqual(on_report["opts"]["snr_stretch_pivot"], -12.0)


class SnrStretchSpec(unittest.TestCase):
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
        want = {f"{lead}-{tag}" for lead in LEADS for tag in STEPS}
        self.assertEqual(set(spec["arms"]), want)
        self.assertEqual(len(spec["arms"]) * len(spec["cells"]) * len(spec["seeds"]),
                         240)
        parser = C.build_parser(length_defaults="legacy")
        for cell, cflags in spec["cells"].items():
            dedup = cell == "v43m-dd-r1"
            self.assertEqual(cflags[cflags.index("--traffic-profile") + 1],
                             "westcoast-v4-3-relays-measured", cell)
            self.assertEqual(cflags[cflags.index("--replay") + 1],
                             "sfpp/replays/v4-3-pooled-0006-all44-slot1.json", cell)
            for arm, aflags in spec["arms"].items():
                lead, tag = arm.rsplit("-", 1)
                self.assertEqual(aflags[:len(LEAD_FLAGS[lead])], LEAD_FLAGS[lead], arm)
                opts = parser.parse_args(spec["base"] + cflags + aflags)
                self.assertEqual(opts.snr_stretch_s, STEPS[tag], arm)
                self.assertEqual(opts.snr_stretch_pivot, -12.0, arm)
                self.assertEqual(opts.position_relay_dedup, dedup, (cell, arm))
                self.assertTrue(opts.topology_file.endswith(
                    "topology-dedup.json" if dedup else "topology.json"), (cell, arm))


if __name__ == "__main__":
    unittest.main()
