"""Tests for the v4-4 baseline and DM/ACK control campaign specs."""
import json
import unittest
from pathlib import Path
from . import campaign
ROOT = Path(__file__).resolve().parent
SEEDS = [7, 11, 13, 17, 19]
REPLAY = "sfpp/replays/v4-4-pooled-6h-all44-slot1.json"
MASK = "sfpp/worlds/275_westcoast-v4-4/275_westcoast-v4-4-mask-all44.json"
CELLS = {"v44m-r1": "topology.json", "v44m-dd-r1": "topology-dedup.json"}
LEADS = {"packet-m125": ("avail_base", 1.25), "packet-m150": ("avail_base", 1.50),
         "presence-m200": ("avail", 2.0)}
class V44BaselineSpecs(unittest.TestCase):
    def load(self, name):
        return json.loads((ROOT / "campaigns" / f"{name}.json").read_text())

    def test_base_cells_and_six_arms(self):
        spec = self.load("v44m-load-base")
        self.assertEqual(spec["seeds"], SEEDS)
        self.assertEqual(set(spec["cells"]), set(CELLS))
        self.assertNotIn("--invisible-traffic-scale", spec["base"])
        self.assertNotIn("--dm-per-hour", spec["base"])
        self.assertEqual(len(spec["arms"]), 6)
        self.assertLessEqual(len(spec["cells"]) * len(spec["arms"]) * 5, 256)
        parser = campaign.build_parser()
        for cell, flags in spec["cells"].items():
            opts = parser.parse_args(spec["base"] + flags)
            self.assertEqual(opts.rx_busy_mode, "firmware-split")
            self.assertEqual(opts.rx_crc_share, 1.0)
            self.assertEqual(opts.topology_file,
                             f"sfpp/worlds/275_westcoast-v4-4/{CELLS[cell]}")
            self.assertEqual(opts.replay, REPLAY)
            self.assertEqual(opts.source_fit, REPLAY)
            self.assertEqual(opts.traffic_profile, "westcoast-v4-4-relays-measured")
            self.assertEqual(opts.observer_uptime_mask, MASK)
            self.assertEqual(opts.position_relay_dedup, cell == "v44m-dd-r1")
            for lead, (field, scale) in LEADS.items():
                for suffix, invis in (("s0", 0.0), ("s100", 1.0)):
                    arm = f"{lead}-{suffix}"
                    self.assertIn(arm, spec["arms"])
                    ao = parser.parse_args(spec["base"] + flags + spec["arms"][arm])
                    self.assertEqual(ao.availability_field, field)
                    self.assertEqual(ao.availability_scale, scale)
                    self.assertTrue(ao.availability_uniform_sources)
                    self.assertEqual(ao.invisible_traffic_scale, invis)

    def test_dm_ack_control_spec(self):
        spec = self.load("v44m-load-dm-ack-control")
        self.assertEqual(spec["seeds"], SEEDS)
        self.assertEqual(set(spec["cells"]), set(CELLS))
        self.assertIn("--dm-per-hour", spec["base"])
        parser = campaign.build_parser()
        self.assertEqual(parser.parse_args(spec["base"]).dm_per_hour, 0.1)
        self.assertEqual(len(spec["arms"]), 3)
        for lead in LEADS:
            self.assertIn(f"{lead}-s100", spec["arms"])
        self.assertLessEqual(len(spec["cells"]) * len(spec["arms"]) * 5, 256)

    def test_fixbatch_a_paired_spec(self):
        """Each arm differs from its lead's corrected arm only by the legacy values it names."""
        spec = self.load("v44m-fixbatch-a-paired")
        base = self.load("v44m-load-base")
        self.assertEqual(spec["seeds"], SEEDS)
        self.assertEqual(spec["base"], base["base"])
        self.assertEqual(spec["cells"], base["cells"])
        self.assertLessEqual(len(spec["cells"]) * len(spec["arms"]) * 5, 256)
        fixes = ("position_dedup_order", "interval_units", "prune_overlap",
                 "retry_defer_queued", "dupe_reack", "payload_free_texts")
        parser = campaign.build_parser()
        cell = spec["cells"]["v44m-r1"]
        for lead in ("packet-m150", "presence-m200"):
            corrected = parser.parse_args(spec["base"] + cell + spec["arms"][f"{lead}-s100-corrected"])
            self.assertEqual(spec["arms"][f"{lead}-s100-corrected"], base["arms"][f"{lead}-s100"])
            self.assertEqual(corrected.capture_lock, "consistent")
            self.assertEqual(corrected.busy_union, "exact")
            for fix in fixes:
                self.assertNotEqual(getattr(corrected, fix), "legacy", fix)
            every = vars(parser.parse_args(spec["base"] + cell + spec["arms"][f"{lead}-s100-legacy-all"]))
            for fix in fixes:
                arm = f"{lead}-s100-legacy-{fix.replace('_', '-')}"
                one = vars(parser.parse_args(spec["base"] + cell + spec["arms"][arm]))
                changed = {k for k in one if one[k] != vars(corrected)[k]}
                self.assertEqual(changed, {fix}, arm)
                self.assertEqual(one[fix], "legacy")
                self.assertEqual(every[fix], "legacy")
        self.assertEqual(len(spec["arms"]), 16)

    def test_invisible_dial_spec(self):
        spec = self.load("v44m-invisible-dial")
        base = self.load("v44m-load-base")
        self.assertEqual(spec["seeds"], SEEDS)
        self.assertEqual(spec["base"], base["base"])
        self.assertEqual(spec["cells"], base["cells"])
        self.assertLessEqual(len(spec["cells"]) * len(spec["arms"]) * 5, 256)
        parser = campaign.build_parser()
        for lead, (field, scale) in LEADS.items():
            self.assertEqual(spec["arms"][f"{lead}-s100"], base["arms"][f"{lead}-s100"])
            for tag, invis in (("s050", 0.5), ("s100", 1.0), ("s150", 1.5), ("s200", 2.0), ("s300", 3.0)):
                ao = parser.parse_args(spec["base"] + spec["cells"]["v44m-r1"] + spec["arms"][f"{lead}-{tag}"])
                self.assertEqual(ao.availability_field, field)
                self.assertEqual(ao.availability_scale, scale)
                self.assertEqual(ao.invisible_traffic_scale, invis)
        self.assertEqual(len(spec["arms"]), 15)

if __name__ == "__main__":
    unittest.main()
