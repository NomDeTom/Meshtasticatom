"""The v4-3 world-comparison specs: three one-parameter families, 24 arms, two cells, five seeds."""

import json
import unittest
from pathlib import Path

from . import campaign
from . import traffic as T

ROOT = Path(__file__).resolve().parent
SEEDS = [7, 11, 13, 17, 19]
FAMILIES = {
    "v43-cmp-global": 11,
    "v43-cmp-packet": 6,
    "v43-cmp-presence": 7,
}
CELLS = {
    "v43": {
        "topology": "sfpp/worlds/290_westcoast-v4-3-relays/topology.json",
        "profile": "westcoast-v4-3-relays-nobit-filtered",
        "replay": "sfpp/replays/v4-3-pooled-0006-all44.json",
        "mask": "sfpp/worlds/290_westcoast-v4-3-relays/290_westcoast-v4-3-relays-mask-all44.json",
    },
    "v42b": {
        "topology": "sfpp/worlds/250_westcoast-v4-2b-gatewayfix/topology.json",
        "profile": "westcoast-v4-2-nobit-filtered",
        "replay": "sfpp/replays/v4-2b-pooled-0006-all44.json",
        "mask": "sfpp/worlds/250_westcoast-v4-2b-gatewayfix/250_westcoast-v4-2b-gatewayfix-mask-all44.json",
    },
}


class WorldComparisonSpecs(unittest.TestCase):
    def _spec(self, name):
        return json.loads((ROOT / "campaigns" / f"{name}.json").read_text())

    def _opts(self, name, cell):
        spec = self._spec(name)
        parser = campaign.build_parser()
        return {
            arm: parser.parse_args(spec["base"] + spec["cells"][cell] + flags)
            for arm, flags in spec["arms"].items()
        }

    def test_each_family_has_its_arm_count_and_names(self):
        for name, count in FAMILIES.items():
            spec = self._spec(name)
            self.assertEqual(spec["schema"], "sfpp-campaign-spec-v1")
            self.assertEqual(spec["tool"], "campaign")
            self.assertEqual(len(spec["arms"]), count, name)
            for arm in spec["arms"]:
                self.assertTrue(arm.startswith("v43-cmp-"), arm)

    def test_five_seeds_and_both_world_cells(self):
        for name in FAMILIES:
            spec = self._spec(name)
            self.assertEqual(spec["seeds"], SEEDS, name)
            self.assertEqual(sorted(spec["cells"]), ["v42b", "v43"], name)

    def test_no_source_hop_map_with_a_world_indexed_replay(self):
        for name in FAMILIES:
            spec = self._spec(name)
            texts = list(spec["base"]) + [x for cell in spec["cells"].values() for x in cell]
            self.assertNotIn("--source-hop-map", texts, name)

    def test_each_cell_names_its_world_all44_inputs(self):
        for name in FAMILIES:
            spec = self._spec(name)
            for cell, want in CELLS.items():
                args = spec["cells"][cell]
                self.assertEqual(args[args.index("--topology-file") + 1], want["topology"], cell)
                self.assertEqual(args[args.index("--traffic-profile") + 1], want["profile"], cell)
                self.assertEqual(args[args.index("--observer-uptime-mask") + 1], want["mask"], cell)
                self.assertTrue(want["mask"].endswith("-mask-all44.json"), cell)
                self.assertEqual(args[args.index("--replay") + 1], want["replay"], cell)
                self.assertEqual(args[args.index("--source-fit") + 1], want["replay"], cell)

    def test_the_common_settings_are_measured_traffic(self):
        for name in FAMILIES:
            spec = self._spec(name)
            base = spec["base"]
            self.assertNotIn("--invisible-traffic-scale", base, name)
            self.assertEqual(base[base.index("--hours") + 1], "6", name)
            self.assertEqual(base[base.index("--preset") + 1], "MEDIUM_FAST", name)
            self.assertIn("measured traffic", spec["decision"], name)

    def test_the_dials(self):
        for cell in CELLS:
            glob = self._opts("v43-cmp-global", cell)
            self.assertEqual(
                sorted(round(o.availability_constant, 2) for o in glob.values()),
                [0.1, 0.15, 0.2, 0.25, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 1.0])
            self.assertEqual({o.availability_field for o in glob.values()}, {"avail"})
            packet = self._opts("v43-cmp-packet", cell)
            self.assertEqual(sorted(o.availability_scale for o in packet.values()),
                             [0.5, 0.75, 1.0, 1.25, 1.5, 2.0])
            self.assertEqual({o.availability_field for o in packet.values()}, {"avail_base"})
            presence = self._opts("v43-cmp-presence", cell)
            self.assertEqual(sorted(o.availability_scale for o in presence.values()),
                             [0.75, 1.0, 1.25, 1.5, 1.75, 2.0, 2.5])
            self.assertEqual({o.availability_field for o in presence.values()}, {"avail"})

MEASURED = {
    "v43m-cmp-global": 11,
    "v43m-cmp-packet": 6,
    "v43m-cmp-presence": 7,
}


class MeasuredRelayCellSpecs(unittest.TestCase):
    """The measured-rate cell: same world and arms, each relay's corrected captured rates."""

    def _spec(self, name):
        return json.loads((ROOT / "campaigns" / f"{name}.json").read_text())

    def test_each_family_has_its_arm_count_and_names(self):
        for name, count in MEASURED.items():
            spec = self._spec(name)
            self.assertEqual(len(spec["arms"]), count, name)
            for arm in spec["arms"]:
                self.assertTrue(arm.startswith("v43m-cmp-"), arm)

    def test_two_cells_and_five_seeds(self):
        for name in MEASURED:
            spec = self._spec(name)
            self.assertEqual(spec["seeds"], SEEDS, name)
            self.assertEqual(sorted(spec["cells"]), ["v42b", "v43m"], name)

    def test_the_measured_cell_uses_the_measured_profile_and_all44_inputs(self):
        for name in MEASURED:
            spec = self._spec(name)
            args = spec["cells"]["v43m"]
            self.assertEqual(args[args.index("--topology-file") + 1], CELLS["v43"]["topology"])
            self.assertEqual(args[args.index("--traffic-profile") + 1],
                             "westcoast-v4-3-relays-measured")
            self.assertEqual(args[args.index("--replay") + 1], CELLS["v43"]["replay"])
            self.assertEqual(args[args.index("--source-fit") + 1], CELLS["v43"]["replay"])
            self.assertEqual(args[args.index("--observer-uptime-mask") + 1],
                             CELLS["v43"]["mask"])
            self.assertEqual(spec["cells"]["v42b"], CELLS.get("v42b") and
                             json.loads((ROOT / "campaigns" / "v43-cmp-global.json").read_text())["cells"]["v42b"])

    def test_no_source_hop_map(self):
        for name in MEASURED:
            spec = self._spec(name)
            texts = list(spec["base"]) + [x for cell in spec["cells"].values() for x in cell]
            self.assertNotIn("--source-hop-map", texts, name)

    def test_the_measured_profile_registers(self):
        self.assertIn("westcoast-v4-3-relays-measured", T.PROFILES)
        self.assertTrue(T.profile_exists("westcoast-v4-3-relays-measured"))


if __name__ == "__main__":
    unittest.main()
