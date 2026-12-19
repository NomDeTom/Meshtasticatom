"""The long primed dedup campaign: a share dial and the floor, nothing else, on one primed warm-up."""

import json
import unittest
from pathlib import Path

from . import campaign as C
from .test_replay_coverage import _tiled, _value, _window

ROOT = Path(__file__).resolve().parent.parent
SPEC = ROOT / "sfpp" / "campaigns" / "v44m-dedup-long-primed.json"
SHARES = (0.0, 0.25, 0.5, 0.75, 1.0)


class DedupLongSpec(unittest.TestCase):
    def setUp(self):
        self.spec = json.loads(SPEC.read_text())
        self.parser = C.build_parser()

    def _opts(self, cell, arm):
        args = self.spec["base"] + self.spec["cells"][cell] + self.spec["arms"][arm]
        return vars(self.parser.parse_args(args)), args

    def test_size_is_the_plan_size(self):
        self.assertEqual(len(self.spec["cells"]) * len(self.spec["arms"]) * len(self.spec["seeds"]), 100)

    def test_every_arm_is_primed_common_truth_and_measures_freshness_on_a_covered_run(self):
        for cell in self.spec["cells"]:
            for arm in self.spec["arms"]:
                with self.subTest(arm=arm):
                    opts, args = self._opts(cell, arm)
                    self.assertEqual((opts["hours"], opts["warmup_hours"]), (36.0, 6.0))
                    self.assertEqual(opts["position_truth"], "common")
                    self.assertTrue(opts["position_priming"] and opts["position_freshness"])
                    self.assertEqual(opts["replay_tile"], "auto")
                    self.assertTrue(opts["position_relay_dedup"], "the off-cell switch would override the share")
                    C.check_run_coverage(36, 6, _tiled(_window(ROOT, _value(args, "--replay")), "auto", 36),
                                         _tiled(_window(ROOT, _value(args, "--observer-uptime-mask")), "auto", 36))

    def test_arms_differ_only_in_the_share_the_floor_and_the_lead(self):
        for cell in self.spec["cells"]:
            by_lead = {}
            for arm in self.spec["arms"]:
                opts, _ = self._opts(cell, arm)
                lead = arm.split("-floor-")[0]
                by_lead.setdefault(lead, []).append(opts)
            self.assertEqual(len(by_lead), 2)
            for lead, group in by_lead.items():
                differing = {k for k in group[0] if any(o[k] != group[0][k] for o in group)}
                self.assertEqual(differing, {"position_floor", "position_relay_dedup_share"}, lead)
                self.assertEqual({o["position_relay_dedup_share"] for o in group}, set(SHARES))
                self.assertEqual({o["position_floor"] for o in group}, {True, False})
                self.assertEqual(len(group), 10)

    def test_the_cell_carries_position_change_shares(self):
        topology = json.loads((ROOT / "sfpp" / "worlds/275_westcoast-v4-4/topology-dedup.json").read_text())
        self.assertGreater(sum(1 for n in topology["nodes"] if n.get("position_change_share")), 0)


if __name__ == "__main__":
    unittest.main()
