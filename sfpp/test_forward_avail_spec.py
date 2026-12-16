"""Spec test for the directional forward-link availability dial spec."""

import json
import unittest
from pathlib import Path

from . import campaign

ROOT = Path(__file__).resolve().parent
SPEC = ROOT / "campaigns" / "v43m-inworld-forward-avail.json"
LEADS = ("presence-m200", "packet-m125", "packet-m150")
STEPS = {"fa000": 0.0, "fa025": 0.25, "fa050": 0.5, "fa075": 0.75, "fa100": 1.0}
LEAD_FLAGS = {
    "presence-m200": ["--availability-field", "avail", "--availability-k", "1",
                      "--availability-uniform-sources", "--availability-scale", "2.00"],
    "packet-m125": ["--availability-field", "avail_base", "--availability-k", "1",
                    "--availability-uniform-sources", "--availability-scale", "1.25"],
    "packet-m150": ["--availability-field", "avail_base", "--availability-k", "1",
                    "--availability-uniform-sources", "--availability-scale", "1.50"],
}


class ForwardAvailSpec(unittest.TestCase):
    def setUp(self):
        self.spec = json.loads(SPEC.read_text())

    def test_schema_seeds_cells_and_no_pinned_commit(self):
        self.assertEqual(self.spec["schema"], "sfpp-campaign-spec-v1")
        self.assertEqual(self.spec["tool"], "campaign")
        self.assertEqual(self.spec["seeds"], [7, 11, 13, 17, 19])
        self.assertEqual(set(self.spec["cells"]), {"v43m-r1", "v43m-dd-r1"})
        self.assertNotIn("commit", self.spec)
        self.assertEqual(self.spec["base"][-4:],
                         ["--rx-busy-mode", "firmware-split", "--rx-crc-share", "1.0"])

    def test_steps_on_every_lead_arm_and_both_dedup_cells(self):
        want = {f"{lead}-{tag}" for lead in LEADS for tag in STEPS}
        self.assertEqual(set(self.spec["arms"]), want)
        self.assertEqual(len(self.spec["arms"]) * len(self.spec["cells"])
                         * len(self.spec["seeds"]), 150)
        parser = campaign.build_parser()
        for cell, cflags in self.spec["cells"].items():
            dedup = cell == "v43m-dd-r1"
            self.assertEqual(cflags[cflags.index("--traffic-profile") + 1],
                             "westcoast-v4-3-relays-measured", cell)
            self.assertEqual(cflags[cflags.index("--replay") + 1],
                             "sfpp/replays/v4-3-pooled-0006-all44-slot1.json", cell)
            self.assertEqual(cflags[cflags.index("--source-fit") + 1],
                             "sfpp/replays/v4-3-pooled-0006-all44-slot1.json", cell)
            for arm, aflags in self.spec["arms"].items():
                lead, tag = arm.rsplit("-", 1)
                self.assertEqual(aflags[:len(LEAD_FLAGS[lead])], LEAD_FLAGS[lead], arm)
                opts = parser.parse_args(self.spec["base"] + cflags + aflags)
                self.assertEqual(opts.forward_avail_factor, STEPS[tag], arm)
                self.assertEqual(opts.position_relay_dedup, dedup, (cell, arm))
                self.assertTrue(opts.topology_file.endswith(
                    "topology-dedup.json" if dedup else "topology.json"), (cell, arm))
                self.assertEqual(opts.rx_busy_mode, "firmware-split", (cell, arm))
                self.assertEqual(opts.rx_crc_share, 1.0, (cell, arm))


if __name__ == "__main__":
    unittest.main()
