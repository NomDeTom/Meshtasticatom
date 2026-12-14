"""The v4-2 world-comparison specs: three one-parameter families, 16 arms, five seeds."""

import json
import unittest
from pathlib import Path

from . import campaign

ROOT = Path(__file__).resolve().parent
SEEDS = [7, 11, 13, 17, 19]
FAMILIES = {
    "v42-cmp-global": 11,
    "v42-cmp-packet": 6,
    "v42-cmp-presence": 7,
}


class WorldComparisonSpecs(unittest.TestCase):
    """Each family is a dial compared at its own best fit, not a grid of unrelated arms."""

    def _spec(self, name):
        path = ROOT / "campaigns" / f"{name}.json"
        return json.loads(path.read_text())

    def _opts(self, name):
        spec = self._spec(name)
        parser = campaign.build_parser()
        return {
            arm: parser.parse_args(spec["base"] + flags)
            for arm, flags in spec["arms"].items()
        }

    def test_each_family_has_its_arm_count_and_names(self):
        for name, count in FAMILIES.items():
            spec = self._spec(name)
            self.assertEqual(spec["schema"], "sfpp-campaign-spec-v1")
            self.assertEqual(spec["tool"], "campaign")
            self.assertEqual(len(spec["arms"]), count, name)
            for arm in spec["arms"]:
                self.assertTrue(arm.startswith("v42-cmp-"), arm)

    def test_every_spec_runs_on_the_v4_2_world_with_five_seeds(self):
        for name in FAMILIES:
            spec = self._spec(name)
            self.assertEqual(spec["seeds"], SEEDS, name)
            base = spec["base"]
            self.assertIn("sfpp/worlds/250_westcoast-v4-2-obs44-nobit-measured/topology.json",
                          base, name)
            self.assertIn("--observer-uptime-mask", base, name)

    def test_the_common_settings_are_measured_traffic(self):
        for name in FAMILIES:
            spec = self._spec(name)
            base = spec["base"]
            self.assertNotIn("--invisible-traffic-scale", base, name)
            self.assertEqual(base[base.index("--replay") + 1],
                             "sfpp/replays/v4-2-pooled-0006.json", name)
            self.assertEqual(base[base.index("--source-fit") + 1],
                             "sfpp/replays/v4-2-pooled-0006.json", name)
            self.assertEqual(base[base.index("--traffic-profile") + 1],
                             "westcoast-v4-2-nobit-filtered", name)
            self.assertTrue(base[base.index("--observer-uptime-mask") + 1].endswith("-mask-6h.json"),
                            name)
            self.assertEqual(base[base.index("--hours") + 1], "6", name)
            self.assertEqual(base[base.index("--preset") + 1], "MEDIUM_FAST", name)
            self.assertIn("measured traffic", spec["decision"], name)
            self.assertIn("not", spec["decision"], name)

    def test_the_global_family_is_the_constant_dial(self):
        opts = self._opts("v42-cmp-global")
        values = sorted(round(o.availability_constant, 2) for o in opts.values())
        self.assertEqual(values, [0.1, 0.15, 0.2, 0.25, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 1.0])
        for arm, o in opts.items():
            self.assertIsNone(o.availability_k, arm)
            self.assertEqual(o.availability_field, "avail", arm)

    def test_the_packet_family_is_the_avail_base_dial(self):
        opts = self._opts("v42-cmp-packet")
        values = sorted(o.availability_scale for o in opts.values())
        self.assertEqual(values, [0.5, 0.75, 1.0, 1.25, 1.5, 2.0])
        for arm, o in opts.items():
            self.assertEqual(o.availability_field, "avail_base", arm)
            self.assertEqual(o.availability_k, 1.0, arm)
            self.assertTrue(o.availability_uniform_sources, arm)

    def test_the_presence_family_is_the_avail_dial(self):
        opts = self._opts("v42-cmp-presence")
        values = sorted(o.availability_scale for o in opts.values())
        self.assertEqual(values, [0.75, 1.0, 1.25, 1.5, 1.75, 2.0, 2.5])
        for arm, o in opts.items():
            self.assertEqual(o.availability_field, "avail", arm)
            self.assertEqual(o.availability_k, 1.0, arm)
            self.assertTrue(o.availability_uniform_sources, arm)
