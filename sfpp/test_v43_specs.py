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

    def test_five_seeds_and_v43_cell(self):
        for name in FAMILIES:
            spec = self._spec(name)
            self.assertEqual(spec["seeds"], SEEDS, name)
            self.assertEqual(sorted(spec["cells"]), ["v43"], name)

    def test_no_source_hop_map_with_a_world_indexed_replay(self):
        for name in FAMILIES:
            spec = self._spec(name)
            texts = list(spec["base"]) + [x for cell in spec["cells"].values() for x in cell]
            self.assertNotIn("--source-hop-map", texts, name)

    def test_each_cell_names_its_world_all44_inputs(self):
        for name in FAMILIES:
            spec = self._spec(name)
            for cell in spec["cells"]:
                want = CELLS[cell]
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

    def test_one_cell_and_five_seeds(self):
        for name in MEASURED:
            spec = self._spec(name)
            self.assertEqual(spec["seeds"], SEEDS, name)
            self.assertEqual(sorted(spec["cells"]), ["v43m"], name)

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

    def test_no_source_hop_map(self):
        for name in MEASURED:
            spec = self._spec(name)
            texts = list(spec["base"]) + [x for cell in spec["cells"].values() for x in cell]
            self.assertNotIn("--source-hop-map", texts, name)

    def test_the_measured_profile_registers(self):
        self.assertIn("westcoast-v4-3-relays-measured", T.PROFILES)
        self.assertTrue(T.profile_exists("westcoast-v4-3-relays-measured"))

DD = {
    "v43m-dd-cmp-global": 11,
    "v43m-dd-cmp-packet": 6,
    "v43m-dd-cmp-presence": 7,
}
DD_CELLS = {
    "v43m": ("westcoast-v4-3-relays-measured",
             "sfpp/worlds/290_westcoast-v4-3-relays/topology-dedup.json"),
    "v43": ("westcoast-v4-3-relays-nobit-filtered",
            "sfpp/worlds/290_westcoast-v4-3-relays/topology-dedup.json"),
}


class DedupSpecs(unittest.TestCase):
    """Every family runs the same 24 arms on three cells with position relay dedup on."""

    def _spec(self, name):
        return json.loads((ROOT / "campaigns" / f"{name}.json").read_text())

    def test_arm_counts_names_and_seeds(self):
        for name, count in DD.items():
            spec = self._spec(name)
            self.assertEqual(len(spec["arms"]), count, name)
            self.assertEqual(spec["seeds"], SEEDS, name)
            for arm in spec["arms"]:
                self.assertTrue(arm.startswith("v43m-dd-cmp-"), arm)
            self.assertEqual(sorted(spec["cells"]), ["v43", "v43m"], name)

    def test_dedup_is_on_mesh_wide(self):
        for name in DD:
            spec = self._spec(name)
            self.assertIn("--position-relay-dedup", spec["base"], name)
            self.assertNotIn("--no-position-relay-dedup", spec["base"], name)
            self.assertNotIn("--source-hop-map", spec["base"], name)
            self.assertEqual(spec["base"][spec["base"].index("--hours") + 1], "6", name)

    def test_each_cell_uses_its_dedup_topology_and_profile(self):
        for name in DD:
            spec = self._spec(name)
            for cell, (profile, topology) in DD_CELLS.items():
                args = spec["cells"][cell]
                self.assertEqual(args[args.index("--traffic-profile") + 1], profile, cell)
                self.assertEqual(args[args.index("--topology-file") + 1], topology, cell)
                self.assertTrue(topology.endswith("topology-dedup.json"), cell)
                self.assertTrue(args[args.index("--replay") + 1].endswith("-all44.json"), cell)
                self.assertNotIn("--source-hop-map", args, cell)

    def test_the_dedup_topologies_carry_the_measured_share(self):
        for cell in ("v43",):
            topo = json.loads((ROOT.parent / DD_CELLS[cell][1]).read_text())
            self.assertTrue(all("position_change_share" in n for n in topo["nodes"]), cell)
        topo = json.loads((ROOT.parent / DD_CELLS["v43"][1]).read_text())
        shares = {int(n["index"]): n["position_change_share"] for n in topo["nodes"]}
        self.assertEqual(shares[263], 0.0)
        self.assertAlmostEqual(shares[285], 0.272, places=3)
        self.assertAlmostEqual(shares[288], 0.0974, places=3)

    def test_the_dials_are_unchanged(self):
        for cell, (_, _topo) in DD_CELLS.items():
            spec = self._spec("v43m-dd-cmp-global")
            parser = campaign.build_parser()
            glob = {a: parser.parse_args(spec["base"] + spec["cells"][cell] + f)
                    for a, f in spec["arms"].items()}
            self.assertEqual(sorted(round(o.availability_constant, 2) for o in glob.values()),
                             [0.1, 0.15, 0.2, 0.25, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 1.0])

R1 = {
    "v43m-r1-cmp-packet": (6, "v43m-r1", False),
    "v43m-dd-r1-cmp-packet": (6, "v43m-dd-r1", True),
    "v43m-r1-cmp-presence": (7, "v43m-r1", False),
    "v43m-dd-r1-cmp-presence": (7, "v43m-dd-r1", True),
}


class RealRateReplaySpecs(unittest.TestCase):
    """The real-rate replay cells: one slot's outside rate, dedup off and on."""

    def _spec(self, name):
        return json.loads((ROOT / "campaigns" / f"{name}.json").read_text())

    def test_arm_counts_single_cell_and_seeds(self):
        for name, (count, cell, _dedup) in R1.items():
            spec = self._spec(name)
            self.assertEqual(len(spec["arms"]), count, name)
            self.assertEqual(list(spec["cells"]), [cell], name)
            self.assertEqual(spec["seeds"], SEEDS, name)

    def test_slot1_replay_is_the_source_fit_and_the_replay(self):
        slot = "sfpp/replays/v4-3-pooled-0006-all44-slot1.json"
        for name, (_count, cell, _dedup) in R1.items():
            args = self._spec(name)["cells"][cell]
            self.assertEqual(args[args.index("--replay") + 1], slot, name)
            self.assertEqual(args[args.index("--source-fit") + 1], slot, name)
            self.assertEqual(args[args.index("--traffic-profile") + 1],
                             "westcoast-v4-3-relays-measured", name)

    def test_dedup_flag_and_topology_per_cell(self):
        for name, (_count, _cell, dedup) in R1.items():
            spec = self._spec(name)
            self.assertEqual("--position-relay-dedup" in spec["base"], dedup, name)
            self.assertEqual("--no-position-relay-dedup" in spec["base"], not dedup, name)
            args = spec["cells"][next(iter(spec["cells"]))]
            topology = args[args.index("--topology-file") + 1]
            self.assertTrue(topology.endswith("topology-dedup.json" if dedup else "topology.json"), name)
            self.assertNotIn("--source-hop-map", spec["base"] + args, name)



INVISIBLE_REPLAY_STEPS = {
    "s025": 0.25, "s050": 0.5, "s075": 0.75,
    "s100": 1.0, "s125": 1.25, "s150": 1.5,
}


class RouterAirutilInvisibleSpecs(unittest.TestCase):
    """Stage-4 load dial: invisible twins plus cloned replay outside rows."""

    def _spec(self):
        return json.loads((ROOT / "campaigns" / "v43m-load-invisible-replay.json").read_text())

    def test_spec_schema_seeds_base_and_cells(self):
        spec = self._spec()
        self.assertEqual(spec["schema"], "sfpp-campaign-spec-v1")
        self.assertEqual(spec["tool"], "campaign")
        self.assertEqual(spec["seeds"], SEEDS)
        self.assertEqual(sorted(spec["cells"]), ["v43m-dd-r1", "v43m-r1"])
        self.assertEqual(
            spec["base"][-4:],
            ["--rx-busy-mode", "firmware-split", "--rx-crc-share", "1.0"],
        )
        self.assertNotIn("commit", spec)
        self.assertEqual(spec["base"][spec["base"].index("--hours") + 1], "6")

    def test_arm_grid_and_scale_dial(self):
        spec = self._spec()
        want = {f"{lead}-{step}" for lead in LEADS for step in INVISIBLE_REPLAY_STEPS}
        self.assertEqual(set(spec["arms"]), want)
        self.assertEqual(len(spec["arms"]) * len(spec["cells"]) * len(SEEDS), 180)
        parser = campaign.build_parser()
        for cell, cflags in spec["cells"].items():
            self.assertEqual(cflags[cflags.index("--replay") + 1],
                             "sfpp/replays/v4-3-pooled-0006-all44-slot1.json", cell)
            for arm, aflags in spec["arms"].items():
                lead, step = arm.rsplit("-", 1)
                opts = parser.parse_args(spec["base"] + cflags + aflags)
                self.assertIn("--invisible-traffic-scale", aflags)
                self.assertEqual(opts.invisible_traffic_scale,
                                 INVISIBLE_REPLAY_STEPS[step], arm)
                self.assertEqual(opts.availability_field,
                                 "avail" if lead.startswith("presence") else "avail_base",
                                 arm)
                self.assertEqual(aflags[:len(LEAD_FLAGS[lead])],
                                 LEAD_FLAGS[lead], arm)
                self.assertEqual(opts.position_relay_dedup,
                                 cell == "v43m-dd-r1", arm)
                self.assertTrue(opts.topology_file.endswith(
                    "topology-dedup.json" if cell == "v43m-dd-r1" else "topology.json"
                ), arm)
                self.assertEqual(opts.rx_busy_mode, "firmware-split", arm)
                self.assertEqual(opts.rx_crc_share, 1.0, arm)



STAGE4_OUTSIDE_VARIANTS = (
    "v4-3-outside-unheard-low-reach-all44-slot1.json",
    "v4-3-outside-unheard-drop-all44-slot1.json",
    "v4-3-tail-hosts-k004-all44-slot1.json",
    "v4-3-tail-hosts-k016-all44-slot1.json",
    "v4-3-tail-hosts-k064-all44-slot1.json",
    "v4-3-tail-hosts-k128-all44-slot1.json",
    "v4-3-tail-hosts-k256-all44-slot1.json",
)


class Stage4SpecSet(unittest.TestCase):
    """Stage 4 runs the invisible-traffic dial beside the fixed outside-reach sweeps."""

    def test_stage4_specs_include_both_outside_sweeps_and_the_invisible_dial(self):
        names = (
            "v43m-load-invisible-replay",
            "v43m-outside-unheard",
            "v43m-outside-tail-hosts",
        )
        for name in names:
            spec = json.loads((ROOT / "campaigns" / f"{name}.json").read_text())
            self.assertEqual(spec["schema"], "sfpp-campaign-spec-v1", name)
            self.assertEqual(spec["seeds"], SEEDS, name)
            self.assertNotIn("commit", spec, name)
            self.assertEqual(
                spec["base"][-4:],
                ["--rx-busy-mode", "firmware-split", "--rx-crc-share", "1.0"],
                name,
            )
        for name in ("v43m-outside-unheard", "v43m-outside-tail-hosts"):
            spec = json.loads((ROOT / "campaigns" / f"{name}.json").read_text())
            for cell, flags in spec["cells"].items():
                replay = flags[flags.index("--replay") + 1]
                self.assertIn(replay.split("/")[-1], STAGE4_OUTSIDE_VARIANTS, cell)

    def test_stage4_outside_variants_carry_bug7_position_fields(self):
        for name in STAGE4_OUTSIDE_VARIANTS:
            doc = json.loads((ROOT / "replays" / name).read_text())
            outside = [row for row in doc["packets"]
                       if row.get("proxy") or row.get("tail")]
            self.assertTrue(outside, name)
            for row in outside:
                self.assertEqual(row.get("position_key"), row.get("source_id"), name)
                self.assertIn("position_change_share", row, name)
                share = row["position_change_share"]
                self.assertTrue(0.0 <= float(share) <= 1.0, name)



NEXT_FINE_K = (80, 96, 112)
NEXT_COMBINED_K = (64, 96, 128, 256)
NEXT_SPLITS = (2, 4, 8, 16, 32, 64)


class OutsideReachNextSpecs(unittest.TestCase):
    """Next outside-reach sweep: fine K, combined low-reach+K, dominant-source split."""

    def _spec(self, name):
        return json.loads((ROOT / "campaigns" / f"{name}.json").read_text())

    def test_three_next_specs_schema_seeds_base_and_no_pinned_commit(self):
        for name in ("v43m-outside-tail-hosts-fine",
                     "v43m-outside-low-reach-tail-hosts",
                     "v43m-outside-tail-source-split"):
            spec = self._spec(name)
            self.assertEqual(spec["schema"], "sfpp-campaign-spec-v1", name)
            self.assertEqual(spec["tool"], "campaign", name)
            self.assertEqual(spec["seeds"], SEEDS, name)
            self.assertEqual(set(spec["arms"]), set(LEADS), name)
            for arm, flags in spec["arms"].items():
                self.assertEqual(flags, LEAD_FLAGS[arm], (name, arm))
            self.assertEqual(spec["base"][-4:],
                             ["--rx-busy-mode", "firmware-split", "--rx-crc-share", "1.0"])
            self.assertNotIn("commit", spec, name)

    def _check(self, name, expected, count):
        spec = self._spec(name)
        self.assertEqual(set(spec["cells"]), set(expected))
        self.assertEqual(len(spec["cells"]) * len(spec["arms"]) * len(spec["seeds"]), count)
        parser = campaign.build_parser()
        for cell, cflags in spec["cells"].items():
            dedup = "-dd-r1-" in cell or cell.startswith("v43m-dd-r1-")
            replay = expected[cell]
            self.assertEqual(cflags[cflags.index("--replay") + 1],
                             f"sfpp/replays/{replay}", cell)
            self.assertEqual(cflags[cflags.index("--source-fit") + 1],
                             f"sfpp/replays/{replay}", cell)
            self.assertTrue((ROOT / "replays" / replay).is_file(), replay)
            for arm, aflags in spec["arms"].items():
                opts = parser.parse_args(spec["base"] + cflags + aflags)
                self.assertEqual(opts.traffic_profile,
                                 "westcoast-v4-3-relays-measured", (cell, arm))
                self.assertEqual(opts.position_relay_dedup, dedup, (cell, arm))
                self.assertTrue(opts.topology_file.endswith(
                    "topology-dedup.json" if dedup else "topology.json"))
                self.assertEqual(opts.rx_busy_mode, "firmware-split", (cell, arm))
                self.assertEqual(opts.rx_crc_share, 1.0, (cell, arm))

    def test_fine_k_spec(self):
        expected = {}
        for k in NEXT_FINE_K:
            replay = f"v4-3-tail-hosts-k{k:03d}-all44-slot1.json"
            for prefix in ("v43m-r1", "v43m-dd-r1"):
                expected[f"{prefix}-tail-hosts-k{k:03d}"] = replay
        self._check("v43m-outside-tail-hosts-fine", expected, 90)

    def test_combined_low_reach_k_spec(self):
        expected = {}
        for k in NEXT_COMBINED_K:
            replay = f"v4-3-low-reach-tail-hosts-k{k:03d}-all44-slot1.json"
            for prefix in ("v43m-r1", "v43m-dd-r1"):
                expected[f"{prefix}-low-reach-tail-hosts-k{k:03d}"] = replay
        self._check("v43m-outside-low-reach-tail-hosts", expected, 120)

    def test_split_source_spec(self):
        expected = {}
        for n in NEXT_SPLITS:
            replay = f"v4-3-tail-hosts-k128-split{n:02d}-all44-slot1.json"
            for prefix in ("v43m-r1", "v43m-dd-r1"):
                expected[f"{prefix}-tail-source-split{n:02d}"] = replay
        self._check("v43m-outside-tail-source-split", expected, 180)


if __name__ == "__main__":
    unittest.main()


class DedupShareSpecs(unittest.TestCase):
    """The dedup-share dial: the v43m-dd arms on the measured cell at 25, 50 and 75 % of relays."""

    def test_each_share_cell_is_the_dedup_cell_plus_its_share(self):
        parser = campaign.build_parser()
        for family, count in (("global", 11), ("packet", 6), ("presence", 7)):
            dd = json.loads((ROOT / "campaigns" / f"v43m-dd-cmp-{family}.json").read_text())
            spec = json.loads((ROOT / "campaigns" / f"v43m-dds-cmp-{family}.json").read_text())
            self.assertEqual(spec["base"], dd["base"], family)
            self.assertEqual(spec["seeds"], SEEDS, family)
            self.assertEqual(len(spec["arms"]), count, family)
            self.assertEqual(list(spec["arms"].values()), list(dd["arms"].values()), family)
            self.assertTrue(all(a.startswith("v43m-dds-cmp-") for a in spec["arms"]), family)
            self.assertEqual(sorted(spec["cells"]), ["v43m-ds25", "v43m-ds50", "v43m-ds75"])
            for cell, args in spec["cells"].items():
                self.assertEqual(args[:-2], dd["cells"]["v43m"], cell)
                opts = parser.parse_args(spec["base"] + args)
                self.assertTrue(opts.position_relay_dedup, cell)
                self.assertEqual(opts.position_relay_dedup_share, int(cell[-2:]) / 100, cell)


class FirmwareSplitRerunSpecs(unittest.TestCase):
    """The 17 v4-3 re-run specs use firmware-split accounting with full CRC share."""

    def test_the_void_rx_crc_share_sweep_is_retired(self):
        self.assertFalse((ROOT / "campaigns" / "v43m-rx-busy-split.json").exists())

    NAMES = (
        "v43m-r1-cmp-packet", "v43m-r1-cmp-presence",
        "v43m-dd-r1-cmp-packet", "v43m-dd-r1-cmp-presence",
        "v43m-cmp-global", "v43m-cmp-packet", "v43m-cmp-presence",
        "v43m-dd-cmp-global", "v43m-dd-cmp-packet", "v43m-dd-cmp-presence",
        "v43m-dds-cmp-global", "v43m-dds-cmp-packet", "v43m-dds-cmp-presence",
        "v43-cmp-global", "v43-cmp-packet", "v43-cmp-presence",
        "v43-hidden-hosts-r1",
    )

    def test_every_rerun_spec_parses_to_firmware_split_with_share_one(self):
        parser = campaign.build_parser()
        self.assertEqual(len(self.NAMES), 17)
        for name in self.NAMES:
            spec = json.loads((ROOT / "campaigns" / f"{name}.json").read_text())
            base = spec["base"]
            self.assertEqual(
                base[-4:],
                ["--rx-busy-mode", "firmware-split", "--rx-crc-share", "1.0"],
                name,
            )
            for cell, cflags in spec["cells"].items():
                for arm, aflags in spec["arms"].items():
                    opts = parser.parse_args(base + cflags + aflags)
                    self.assertEqual(opts.rx_busy_mode, "firmware-split", (name, cell, arm))
                    self.assertEqual(opts.rx_crc_share, 1.0, (name, cell, arm))


LEADS = ("presence-m200", "packet-m125", "packet-m150")
LOAD_CELLS = ("v43m-dd-r1", "v43m-r1")
LEAD_FLAGS = {
    "presence-m200": ["--availability-field", "avail", "--availability-k", "1",
                      "--availability-uniform-sources", "--availability-scale", "2.00"],
    "packet-m125": ["--availability-field", "avail_base", "--availability-k", "1",
                    "--availability-uniform-sources", "--availability-scale", "1.25"],
    "packet-m150": ["--availability-field", "avail_base", "--availability-k", "1",
                    "--availability-uniform-sources", "--availability-scale", "1.50"],
}
UNSEEN_STEPS = {"u000": 0.0, "u025": 0.25, "u050": 0.5, "u075": 0.75, "u100": 1.0}
UNMEASURED_STEPS = {"f02": 2.0, "f04": 4.0, "f06": 6.0, "f08": 8.0}


class LoadDialSpecs(unittest.TestCase):
    """The load-first A/B on the six fixed lead arms: unseen scale and unmeasured fade."""

    def _spec(self, name):
        return json.loads((ROOT / "campaigns" / f"{name}.json").read_text())

    def test_both_specs_have_the_six_lead_cells_and_five_seeds(self):
        for name in ("v43m-load-unseen-scale", "v43m-load-unmeasured-links"):
            spec = self._spec(name)
            self.assertEqual(spec["schema"], "sfpp-campaign-spec-v1")
            self.assertEqual(spec["tool"], "campaign")
            self.assertEqual(spec["seeds"], SEEDS, name)
            self.assertEqual(sorted(spec["cells"]), list(LOAD_CELLS), name)
            self.assertEqual(
                spec["base"][-4:],
                ["--rx-busy-mode", "firmware-split", "--rx-crc-share", "1.0"],
                name,
            )
            self.assertNotIn("commit", spec, name)
            self.assertEqual(spec["base"][spec["base"].index("--hours") + 1], "6", name)

    def test_unseen_scale_arm_grid_and_dial(self):
        spec = self._spec("v43m-load-unseen-scale")
        want = {f"{lead}-{step}" for lead in LEADS for step in UNSEEN_STEPS}
        self.assertEqual(set(spec["arms"]), want)
        self.assertEqual(len(spec["arms"]) * len(spec["cells"]) * len(SEEDS), 150)
        parser = campaign.build_parser()
        target = "sfpp/targets/unseen-traffic-v43.json"
        for cell, cflags in spec["cells"].items():
            for arm, aflags in spec["arms"].items():
                lead, step = arm.rsplit("-", 1)
                opts = parser.parse_args(spec["base"] + cflags + aflags)
                self.assertIn("--unseen-traffic-scale", aflags)
                self.assertEqual(opts.unseen_traffic_scale, UNSEEN_STEPS[step], arm)
                if UNSEEN_STEPS[step] > 0:
                    self.assertEqual(aflags[aflags.index("--unseen-traffic-target-file") + 1],
                                     target, arm)
                    self.assertEqual(opts.unseen_traffic_target_file, target, arm)
                else:
                    self.assertNotIn("--unseen-traffic-target-file", aflags, arm)
                self.assertEqual(
                    opts.availability_field,
                    "avail" if lead.startswith("presence") else "avail_base",
                    arm,
                )
                self.assertEqual(opts.availability_k, 1, arm)
                self.assertTrue(opts.availability_uniform_sources, arm)
                self.assertEqual(opts.position_relay_dedup, cell == "v43m-dd-r1", arm)
                self.assertTrue(opts.topology_file.endswith(
                    "topology-dedup.json" if cell == "v43m-dd-r1" else "topology.json"
                ), arm)
                self.assertEqual(opts.rx_busy_mode, "firmware-split", arm)
                self.assertEqual(opts.rx_crc_share, 1.0, arm)

    def test_unmeasured_links_arm_grid_and_dial(self):
        spec = self._spec("v43m-load-unmeasured-links")
        want = {f"{lead}-{step}" for lead in LEADS for step in UNMEASURED_STEPS}
        self.assertEqual(set(spec["arms"]), want)
        self.assertEqual(len(spec["arms"]) * len(spec["cells"]) * len(SEEDS), 120)
        parser = campaign.build_parser()
        for cell, cflags in spec["cells"].items():
            for arm, aflags in spec["arms"].items():
                lead, step = arm.rsplit("-", 1)
                opts = parser.parse_args(spec["base"] + cflags + aflags)
                self.assertIn("--unmeasured-links", aflags)
                self.assertTrue(opts.unmeasured_links, arm)
                self.assertEqual(opts.unmeasured_density, 1.0, arm)
                self.assertEqual(opts.unmeasured_fade_db, UNMEASURED_STEPS[step], arm)
                self.assertEqual(opts.unmeasured_shadow_db, 18.728, arm)
                self.assertEqual(
                    aflags[:len(LEAD_FLAGS[lead])], LEAD_FLAGS[lead], arm
                )
                self.assertEqual(opts.position_relay_dedup, cell == "v43m-dd-r1", arm)
                self.assertEqual(opts.rx_busy_mode, "firmware-split", arm)
                self.assertEqual(opts.rx_crc_share, 1.0, arm)

    def test_the_unseen_target_file_is_present_and_named(self):
        d = json.loads((ROOT / "targets" / "unseen-traffic-v43.json").read_text())
        self.assertEqual(set(d["targets"]), {"14", "17", "73", "138", "150"})
        self.assertAlmostEqual(sum(d["targets"].values()), 18.10, places=2)


UNHEARD_VARIANTS = {
    "unheard-low-reach": "v4-3-outside-unheard-low-reach-all44-slot1.json",
    "unheard-drop": "v4-3-outside-unheard-drop-all44-slot1.json",
}
TAIL_HOST_STEPS = (4, 16, 64, 128, 256)


class OutsideReachDialSpecs(unittest.TestCase):
    """Outside-reach proposals 2 and 4 dial sweeps on the six fixed lead arms."""

    def _spec(self, name):
        return json.loads((ROOT / "campaigns" / f"{name}.json").read_text())

    def test_both_specs_schema_seeds_base_and_no_pinned_commit(self):
        for name in ("v43m-outside-unheard", "v43m-outside-tail-hosts"):
            spec = self._spec(name)
            self.assertEqual(spec["schema"], "sfpp-campaign-spec-v1")
            self.assertEqual(spec["tool"], "campaign")
            self.assertEqual(spec["seeds"], SEEDS, name)
            self.assertEqual(spec["seeds"], [7, 11, 13, 17, 19], name)
            self.assertEqual(set(spec["arms"]), set(LEADS), name)
            for arm, flags in spec["arms"].items():
                self.assertEqual(flags, LEAD_FLAGS[arm], (name, arm))
            self.assertEqual(
                spec["base"][-4:],
                ["--rx-busy-mode", "firmware-split", "--rx-crc-share", "1.0"],
                name,
            )
            self.assertNotIn("commit", spec, name)
            self.assertEqual(spec["base"][spec["base"].index("--hours") + 1], "6", name)

    def _check_cells(self, spec, variants, expected_cells):
        parser = campaign.build_parser()
        self.assertEqual(set(spec["cells"]), expected_cells)
        self.assertEqual(
            len(spec["cells"]) * len(spec["arms"]) * len(spec["seeds"]),
            len(expected_cells) * 3 * 5,
        )
        for cell, cflags in spec["cells"].items():
            dedup = cell.startswith("v43m-dd-r1-")
            prefix = "v43m-dd-r1-" if dedup else "v43m-r1-"
            variant = cell[len(prefix):]
            replay = "sfpp/replays/" + variants[variant]
            self.assertEqual(cflags[cflags.index("--replay") + 1], replay, cell)
            self.assertEqual(cflags[cflags.index("--source-fit") + 1], replay, cell)
            for arm, aflags in spec["arms"].items():
                opts = parser.parse_args(spec["base"] + cflags + aflags)
                self.assertEqual(opts.replay, replay, (cell, arm))
                self.assertEqual(opts.source_fit, replay, (cell, arm))
                self.assertEqual(opts.traffic_profile,
                                 "westcoast-v4-3-relays-measured", (cell, arm))
                self.assertEqual(opts.position_relay_dedup, dedup, (cell, arm))
                self.assertTrue(opts.topology_file.endswith(
                    "topology-dedup.json" if dedup else "topology.json"
                ), (cell, arm))
                self.assertEqual(opts.rx_busy_mode, "firmware-split", (cell, arm))
                self.assertEqual(opts.rx_crc_share, 1.0, (cell, arm))

    def test_outside_unheard_spec_covers_both_new_modes_on_six_lead_arms(self):
        spec = self._spec("v43m-outside-unheard")
        expected = {
            f"{prefix}-{variant}"
            for variant in UNHEARD_VARIANTS
            for prefix in ("v43m-r1", "v43m-dd-r1")
        }
        self._check_cells(spec, UNHEARD_VARIANTS, expected)

    def test_outside_tail_hosts_spec_covers_all_k_on_six_lead_arms(self):
        spec = self._spec("v43m-outside-tail-hosts")
        variants = {
            f"tail-hosts-k{k:03d}": f"v4-3-tail-hosts-k{k:03d}-all44-slot1.json"
            for k in TAIL_HOST_STEPS
        }
        expected = {
            f"{prefix}-{variant}"
            for variant in variants
            for prefix in ("v43m-r1", "v43m-dd-r1")
        }
        self._check_cells(spec, variants, expected)

    def test_the_seven_new_variant_files_are_present_and_distinct(self):
        variants = list(UNHEARD_VARIANTS.values()) + [
            f"v4-3-tail-hosts-k{k:03d}-all44-slot1.json" for k in TAIL_HOST_STEPS
        ]
        self.assertEqual(len(variants), 7)
        self.assertEqual(len(set(variants)), 7)
        for name in variants:
            self.assertTrue((ROOT / "replays" / name).is_file(), name)


COMBINED_OFF = {
    "presence-m200-s075-f2d100-u019": (0.75, 0.19, 1.0),
    "presence-m200-s100-f2d039": (1.0, 0.0, 0.39),
    "presence-m200-s125": (1.25, 0.0, 0.0),
    "presence-m200-s275": (2.75, 0.0, 0.0),
    "packet-m125-s075-f2d100-u003": (0.75, 0.03, 1.0),
    "packet-m125-s085-f2d083": (0.85, 0.0, 0.83),
    "packet-m125-s095-f2d060": (0.95, 0.0, 0.60),
    "packet-m150-s050-f2d046": (0.50, 0.0, 0.46),
    "packet-m150-s060-f2d021": (0.60, 0.0, 0.21),
    "packet-m150-s070": (0.70, 0.0, 0.0),
}
COMBINED_ON = {
    "presence-m200-s150-f2d100-u018": (1.50, 0.18, 1.0),
    "presence-m200-s175-f2d067": (1.75, 0.0, 0.67),
    "presence-m200-s200": (2.0, 0.0, 0.0),
    "presence-m200-s300": (3.0, 0.0, 0.0),
    "packet-m125-s140-f2d100-u017": (1.40, 0.17, 1.0),
    "packet-m125-s155-f2d100-u003": (1.55, 0.03, 1.0),
    "packet-m125-s170-f2d078": (1.70, 0.0, 0.78),
    "packet-m150-s115-f2d058": (1.15, 0.0, 0.58),
    "packet-m150-s129-f2d020": (1.29, 0.0, 0.20),
    "packet-m150-s143": (1.43, 0.0, 0.0),
}
COMBINED_SPECS = {
    "v43m-load-combined-fit-off": ("v43m-r1", COMBINED_OFF),
    "v43m-load-combined-fit-on": ("v43m-dd-r1", COMBINED_ON),
}


class CombinedLoadFitSpecs(unittest.TestCase):
    """The combined load-fit grid on the six fixed lead arms at the fixed sampler tag."""

    def _spec(self, name):
        return json.loads((ROOT / "campaigns" / f"{name}.json").read_text())

    def test_both_specs_schema_seeds_base_and_single_dedup_cell(self):
        for name, (cell, grid) in COMBINED_SPECS.items():
            spec = self._spec(name)
            self.assertEqual(spec["schema"], "sfpp-campaign-spec-v1")
            self.assertEqual(spec["tool"], "campaign")
            self.assertEqual(spec["seeds"], SEEDS, name)
            self.assertEqual(list(spec["cells"]), [cell], name)
            self.assertEqual(set(spec["arms"]), set(grid), name)
            self.assertNotIn("commit", spec, name)
            self.assertEqual(spec["base"][-4:],
                             ["--rx-busy-mode", "firmware-split", "--rx-crc-share", "1.0"], name)
            self.assertEqual(spec["base"][spec["base"].index("--hours") + 1], "6", name)

    def test_the_three_dials_and_lead_flags(self):
        parser = campaign.build_parser()
        target = "sfpp/targets/unseen-traffic-v43.json"
        for name, (cell, grid) in COMBINED_SPECS.items():
            spec = self._spec(name)
            dedup = cell == "v43m-dd-r1"
            cflags = spec["cells"][cell]
            self.assertTrue(cflags[cflags.index("--topology-file") + 1].endswith(
                "topology-dedup.json" if dedup else "topology.json"), name)
            replay = "sfpp/replays/v4-3-pooled-0006-all44-slot1.json"
            self.assertEqual(cflags[cflags.index("--replay") + 1], replay, name)
            self.assertEqual(cflags[cflags.index("--source-fit") + 1], replay, name)
            self.assertEqual(cflags[cflags.index("--traffic-profile") + 1],
                             "westcoast-v4-3-relays-measured", name)
            for arm, (scale, unseen, density) in grid.items():
                lead = arm.split("-s", 1)[0]
                aflags = spec["arms"][arm]
                opts = parser.parse_args(spec["base"] + cflags + aflags)
                self.assertEqual(aflags[:len(LEAD_FLAGS[lead])], LEAD_FLAGS[lead], arm)
                self.assertEqual(opts.invisible_traffic_scale, scale, arm)
                self.assertEqual(opts.availability_field,
                                 "avail" if lead.startswith("presence") else "avail_base", arm)
                self.assertEqual(opts.position_relay_dedup, dedup, arm)
                self.assertEqual(opts.rx_busy_mode, "firmware-split", arm)
                self.assertEqual(opts.rx_crc_share, 1.0, arm)
                if unseen > 0:
                    self.assertEqual(opts.unseen_traffic_scale, unseen, arm)
                    self.assertEqual(aflags[aflags.index("--unseen-traffic-target-file") + 1],
                                     target, arm)
                    self.assertEqual(opts.unseen_traffic_target_file, target, arm)
                else:
                    self.assertNotIn("--unseen-traffic-scale", aflags, arm)
                    self.assertNotIn("--unseen-traffic-target-file", aflags, arm)
                if density > 0:
                    self.assertTrue(opts.unmeasured_links, arm)
                    self.assertEqual(opts.unmeasured_density, density, arm)
                    self.assertEqual(opts.unmeasured_fade_db, 2.0, arm)
                    self.assertEqual(opts.unmeasured_shadow_db, 18.728, arm)
                else:
                    self.assertNotIn("--unmeasured-links", aflags, arm)
                    self.assertNotIn("--unmeasured-density", aflags, arm)

    def test_grid_size_is_ten_arms_per_spec(self):
        for name in COMBINED_SPECS:
            spec = self._spec(name)
            self.assertEqual(len(spec["arms"]) * len(spec["cells"]) * len(spec["seeds"]), 50, name)


INWORLD_AVAIL_SCALES = {"b075": 0.75, "b100": 1.0, "b125": 1.25}
INWORLD_SHARES = {"sh10": 0.10, "sh25": 0.25, "sh50": 0.5, "sh75": 0.75}


class InworldFixSpecs(unittest.TestCase):
    """In-world proposals 1 (presence avail_base scale) and 2 (dedup share) specs."""

    def _spec(self, name):
        return json.loads((ROOT / "campaigns" / f"{name}.json").read_text())

    def test_both_specs_schema_seeds_base_and_no_pinned_commit(self):
        for name in ("v43m-inworld-avail-base", "v43m-inworld-dedup-share"):
            spec = self._spec(name)
            self.assertEqual(spec["schema"], "sfpp-campaign-spec-v1")
            self.assertEqual(spec["tool"], "campaign")
            self.assertEqual(spec["seeds"], SEEDS, name)
            self.assertNotIn("commit", spec, name)
            self.assertEqual(spec["base"][-4:],
                             ["--rx-busy-mode", "firmware-split", "--rx-crc-share", "1.0"], name)
            self.assertEqual(spec["base"][spec["base"].index("--hours") + 1], "6", name)

    def test_presence_avail_base_scales_on_both_dedup_cells(self):
        spec = self._spec("v43m-inworld-avail-base")
        self.assertEqual(set(spec["arms"]),
                         {"presence-m200-" + tag for tag in INWORLD_AVAIL_SCALES})
        self.assertEqual(set(spec["cells"]), {"v43m-r1", "v43m-dd-r1"})
        self.assertEqual(len(spec["arms"]) * len(spec["cells"]) * len(spec["seeds"]), 30)
        parser = campaign.build_parser()
        for cell, cflags in spec["cells"].items():
            dedup = cell == "v43m-dd-r1"
            self.assertEqual(cflags[cflags.index("--traffic-profile") + 1],
                             "westcoast-v4-3-relays-measured", cell)
            self.assertEqual(cflags[cflags.index("--replay") + 1],
                             "sfpp/replays/v4-3-pooled-0006-all44-slot1.json", cell)
            for arm, aflags in spec["arms"].items():
                tag = arm.rsplit("-", 1)[-1]
                opts = parser.parse_args(spec["base"] + cflags + aflags)
                self.assertEqual(opts.availability_field, "avail_base", arm)
                self.assertEqual(opts.availability_k, 1, arm)
                self.assertTrue(opts.availability_uniform_sources, arm)
                self.assertEqual(opts.availability_scale, INWORLD_AVAIL_SCALES[tag], arm)
                self.assertEqual(opts.position_relay_dedup, dedup, (cell, arm))
                self.assertTrue(opts.topology_file.endswith(
                    "topology-dedup.json" if dedup else "topology.json"), (cell, arm))
                self.assertEqual(opts.rx_busy_mode, "firmware-split", (cell, arm))
                self.assertEqual(opts.rx_crc_share, 1.0, (cell, arm))

    def test_dedup_shares_and_presence_combinations_on_the_clean_baseline(self):
        spec = self._spec("v43m-inworld-dedup-share")
        want = {
            "packet-m125-sh10", "packet-m125-sh25", "packet-m125-sh50",
            "packet-m150-sh25", "packet-m150-sh50", "packet-m150-sh75",
            "presence-m200-b125-sh25", "presence-m200-b150-sh25",
        }
        self.assertEqual(set(spec["arms"]), want)
        self.assertEqual(list(spec["cells"]), ["v43m-dd-r1"])
        self.assertEqual(len(spec["arms"]) * len(spec["cells"]) * len(spec["seeds"]), 40)
        parser = campaign.build_parser()
        cflags = spec["cells"]["v43m-dd-r1"]
        self.assertIn("--position-relay-dedup", cflags)
        self.assertNotIn("--position-relay-dedup-share", cflags)
        for arm, aflags in spec["arms"].items():
            self.assertEqual(aflags[-2:], ["--position-relay-dedup-share",
                                           str(INWORLD_SHARES[arm.rsplit("-", 1)[-1]])],
                             arm)
            opts = parser.parse_args(spec["base"] + cflags + aflags)
            self.assertTrue(opts.position_relay_dedup, arm)
            self.assertEqual(opts.position_relay_dedup_share,
                             INWORLD_SHARES[arm.rsplit("-", 1)[-1]], arm)
            self.assertTrue(opts.topology_file.endswith("topology-dedup.json"), arm)
            self.assertEqual(opts.traffic_profile, "westcoast-v4-3-relays-measured", arm)
            self.assertEqual(opts.rx_busy_mode, "firmware-split", arm)
            self.assertEqual(opts.rx_crc_share, 1.0, arm)
            if arm.startswith("presence-m200-b"):
                scale = float(arm.split("-")[2][1:]) / 100.0
                self.assertEqual(opts.availability_field, "avail_base", arm)
                self.assertEqual(opts.availability_scale, scale, arm)
                self.assertTrue(opts.availability_uniform_sources, arm)
            else:
                lead = arm.rsplit("-", 1)[0]
                self.assertEqual(aflags[:len(LEAD_FLAGS[lead])], LEAD_FLAGS[lead], arm)


NESTED_TAIL_HOST_K = (4, 16, 64, 80, 96, 112, 128, 256)


class NestedTailHostSpec(unittest.TestCase):
    """Nested reach-budget tail-host sweep: all eight K dials on the six lead arms."""

    def _spec(self):
        return json.loads(
            (ROOT / "campaigns" / "v43m-outside-tail-hosts-nested.json").read_text()
        )

    def test_schema_seeds_base_and_no_pinned_commit(self):
        spec = self._spec()
        self.assertEqual(spec["schema"], "sfpp-campaign-spec-v1")
        self.assertEqual(spec["tool"], "campaign")
        self.assertEqual(spec["seeds"], SEEDS)
        self.assertEqual(set(spec["arms"]), set(LEADS))
        for arm, flags in spec["arms"].items():
            self.assertEqual(flags, LEAD_FLAGS[arm], arm)
        self.assertEqual(spec["base"][-4:],
                         ["--rx-busy-mode", "firmware-split", "--rx-crc-share", "1.0"])
        self.assertNotIn("commit", spec)
        self.assertEqual(spec["base"][spec["base"].index("--hours") + 1], "6")

    def test_cells_cover_every_nested_k_on_both_dedup_cells(self):
        spec = self._spec()
        expected = {
            f"{prefix}-tail-hosts-nested-k{k:03d}": (
                f"v4-3-tail-hosts-nested-k{k:03d}-all44-slot1.json", dedup
            )
            for k in NESTED_TAIL_HOST_K
            for prefix, dedup in (("v43m-r1", False), ("v43m-dd-r1", True))
        }
        self.assertEqual(set(spec["cells"]), set(expected))
        self.assertEqual(len(spec["cells"]) * len(spec["arms"]) * len(spec["seeds"]), 240)
        parser = campaign.build_parser()
        for cell, (replay, dedup) in expected.items():
            cflags = spec["cells"][cell]
            self.assertEqual(cflags[cflags.index("--replay") + 1],
                             f"sfpp/replays/{replay}", cell)
            self.assertEqual(cflags[cflags.index("--source-fit") + 1],
                             f"sfpp/replays/{replay}", cell)
            self.assertTrue((ROOT / "replays" / replay).is_file(), replay)
            for arm, aflags in spec["arms"].items():
                opts = parser.parse_args(spec["base"] + cflags + aflags)
                self.assertEqual(opts.traffic_profile,
                                 "westcoast-v4-3-relays-measured", (cell, arm))
                self.assertEqual(opts.position_relay_dedup, dedup, (cell, arm))
                self.assertTrue(opts.topology_file.endswith(
                    "topology-dedup.json" if dedup else "topology.json"), (cell, arm))
                self.assertEqual(opts.rx_busy_mode, "firmware-split", (cell, arm))
                self.assertEqual(opts.rx_crc_share, 1.0, (cell, arm))


class GoalseekConfirmSpec(unittest.TestCase):
    """Confirmation campaign for the proposed invisible-traffic load setting."""

    def _spec(self):
        return json.loads(
            (ROOT / "campaigns" / "v43m-load-goalseek-confirm.json").read_text()
        )

    def test_schema_seeds_base_and_six_lead_arms(self):
        spec = self._spec()
        self.assertEqual(spec["schema"], "sfpp-campaign-spec-v1")
        self.assertEqual(spec["tool"], "campaign")
        self.assertEqual(spec["seeds"], SEEDS)
        self.assertEqual(set(spec["arms"]), {f"{lead}-s100" for lead in LEADS})
        self.assertEqual(sorted(spec["cells"]), list(LOAD_CELLS))
        self.assertEqual(len(spec["arms"]) * len(spec["cells"]) * len(SEEDS), 30)
        self.assertEqual(spec["base"][-4:],
                         ["--rx-busy-mode", "firmware-split", "--rx-crc-share", "1.0"])
        self.assertEqual(spec["base"][spec["base"].index("--hours") + 1], "6")
        self.assertNotIn("commit", spec)

    def test_arms_carry_the_proposed_invisible_scale_and_cell_inputs(self):
        spec = self._spec()
        parser = campaign.build_parser()
        replay = "sfpp/replays/v4-3-pooled-0006-all44-slot1.json"
        for cell, cflags in spec["cells"].items():
            dedup = cell == "v43m-dd-r1"
            self.assertEqual(cflags[cflags.index("--replay") + 1], replay, cell)
            self.assertEqual(cflags[cflags.index("--source-fit") + 1], replay, cell)
            self.assertTrue(cflags[cflags.index("--topology-file") + 1].endswith(
                "topology-dedup.json" if dedup else "topology.json"), cell)
            for arm, aflags in spec["arms"].items():
                lead = arm.rsplit("-", 1)[0]
                opts = parser.parse_args(spec["base"] + cflags + aflags)
                self.assertEqual(aflags[:len(LEAD_FLAGS[lead])], LEAD_FLAGS[lead], arm)
                self.assertIn("--invisible-traffic-scale", aflags, arm)
                self.assertEqual(opts.invisible_traffic_scale, 1.0, arm)
                self.assertEqual(opts.availability_field,
                                 "avail" if lead.startswith("presence") else "avail_base", arm)
                self.assertEqual(opts.position_relay_dedup, dedup, (cell, arm))
                self.assertEqual(opts.traffic_profile, "westcoast-v4-3-relays-measured", arm)
                self.assertEqual(opts.rx_busy_mode, "firmware-split", arm)
                self.assertEqual(opts.rx_crc_share, 1.0, arm)


class LoadBaseSpec(unittest.TestCase):
    """Validation campaign for the selected uniform invisible-traffic base load."""

    def _spec(self):
        return json.loads((ROOT / "campaigns" / "v43m-load-base.json").read_text())

    def test_base_is_uniform_invisible_one_without_rx_only_terms(self):
        spec = self._spec()
        self.assertEqual(spec["name"], "v43m-load-base")
        self.assertEqual(spec["schema"], "sfpp-campaign-spec-v1")
        self.assertEqual(spec["tool"], "campaign")
        self.assertEqual(spec["seeds"], SEEDS)
        self.assertEqual(set(spec["arms"]), {f"{lead}-s100" for lead in LEADS})
        self.assertEqual(sorted(spec["cells"]), list(LOAD_CELLS))
        self.assertEqual(len(spec["arms"]) * len(spec["cells"]) * len(SEEDS), 30)
        self.assertEqual(spec["base"][-4:],
                         ["--rx-busy-mode", "firmware-split", "--rx-crc-share", "1.0"])
        self.assertEqual(spec["base"][spec["base"].index("--hours") + 1], "6")
        self.assertNotIn("--unseen-traffic-scale", spec["base"])
        self.assertNotIn("--unmeasured-links", spec["base"])
        self.assertNotIn("commit", spec)

    def test_arms_and_cells_carry_the_selected_base_inputs(self):
        spec = self._spec()
        parser = campaign.build_parser()
        replay = "sfpp/replays/v4-3-pooled-0006-all44-slot1.json"
        for cell, cflags in spec["cells"].items():
            dedup = cell == "v43m-dd-r1"
            self.assertEqual(cflags[cflags.index("--replay") + 1], replay, cell)
            self.assertEqual(cflags[cflags.index("--source-fit") + 1], replay, cell)
            self.assertTrue(cflags[cflags.index("--topology-file") + 1].endswith(
                "topology-dedup.json" if dedup else "topology.json"), cell)
            for arm, aflags in spec["arms"].items():
                lead = arm.rsplit("-", 1)[0]
                opts = parser.parse_args(spec["base"] + cflags + aflags)
                self.assertEqual(aflags[:len(LEAD_FLAGS[lead])], LEAD_FLAGS[lead], arm)
                self.assertEqual(opts.invisible_traffic_scale, 1.0, arm)
                self.assertEqual(opts.unseen_traffic_scale, 0.0, arm)
                self.assertFalse(opts.unmeasured_links, arm)
                self.assertEqual(opts.availability_field,
                                 "avail" if lead.startswith("presence") else "avail_base", arm)
                self.assertEqual(opts.position_relay_dedup, dedup, (cell, arm))
                self.assertEqual(opts.traffic_profile, "westcoast-v4-3-relays-measured", arm)
                self.assertEqual(opts.rx_busy_mode, "firmware-split", arm)
                self.assertEqual(opts.rx_crc_share, 1.0, arm)
