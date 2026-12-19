"""The sketch-windowing capacity arms: write-driven, window-aware and per-peer."""

import subprocess
import sys
import unittest
from pathlib import Path

from . import campaign as C
from . import campaign_runner as CR


class Capacity(unittest.TestCase):
    def test_window_aware_is_the_larger_of_writes_and_the_window(self):
        self.assertEqual(C.whole_window_capacity("window-aware", 3, 100, 0), 48)
        self.assertEqual(C.whole_window_capacity("window-aware", 3, 10, 0), 10)
        self.assertEqual(C.whole_window_capacity("window-aware", 20, 10, 0), 20)

    def test_write_driven_follows_writes_at_one_and_a_half(self):
        self.assertEqual(C.whole_window_capacity("write-driven", 3, 100, 0), 5)
        self.assertEqual(C.whole_window_capacity("write-driven", 0, 100, 0), 4)
        self.assertEqual(C.whole_window_capacity("write-driven", 40, 100, 0), 48)

    def test_per_peer_follows_the_last_observed_difference(self):
        self.assertEqual(C.whole_window_capacity("per-peer", 2, 100, 0), 4)
        self.assertEqual(C.whole_window_capacity("per-peer", 2, 100, 10), 15)
        self.assertEqual(C.whole_window_capacity("per-peer", 2, 100, 20), 30)
        self.assertEqual(C.whole_window_capacity("per-peer", 2, 100, 100), 48)

    def test_a_fixed_capacity_is_a_fixed_capacity(self):
        self.assertEqual(C.whole_window_capacity("48", 3, 100, 10), 48)
        self.assertEqual(C.whole_window_capacity("8", 30, 100, 10), 8)


class Spec(unittest.TestCase):
    def test_the_campaign_names_the_new_capacity_arms(self):
        spec = CR.normalize(CR.load_spec("sfpp/campaigns/sketch-windowing.json"))
        self.assertEqual(spec["arms"]["today"], [])
        self.assertIn("--no-window-aware-capacity", spec["arms"]["write-driven"])
        self.assertIn("per-peer", spec["arms"]["per-peer"])
        for arm in ("range-split", "staged", "extension", "interval"):
            self.assertIn(arm, spec["arms"])
            self.assertIn("--fallback", spec["arms"][arm])
        self.assertIn("--capture-collision", spec["base"])
        self.assertEqual(spec["seeds"], list(range(1, 11)))
        self.assertEqual(
            list(spec["cells"]), ["wiring", "damaged", "standard", "mixed"]
        )
        self.assertIn("--hours", spec["cells"]["wiring"])
        self.assertEqual(spec["rule"]["baseline"], "today")


class CampaignCapacity(unittest.TestCase):
    def _campaign(self, *args):
        opts = C.build_parser(length_defaults="legacy").parse_args(
            ["--hours", "0.01", "--nodes", "8", "--area", "1000", "--min-dist", "20",
             "--no-charts", "--traffic-profile", "neutral", *args]
        )
        return C.Campaign(opts, 1)

    def test_the_write_driven_control_survives_the_ledger_default(self):
        campaign = self._campaign("--mvp", "--no-window-aware-capacity")
        try:
            self.assertFalse(campaign.window_aware_capacity)
            self.assertTrue(campaign.advert_window_capacity_adaptive)
        finally:
            campaign.close()

    def test_the_per_peer_rule_survives_the_ledger_default(self):
        campaign = self._campaign(
            "--mvp", "--advert-window-capacity", "per-peer", "--no-window-aware-capacity"
        )
        try:
            self.assertFalse(campaign.window_aware_capacity)
            self.assertTrue(campaign.advert_window_capacity_per_peer)
        finally:
            campaign.close()


class BenchSwitch(unittest.TestCase):
    def test_bench_accepts_the_write_driven_control(self):
        result = subprocess.run(
            [sys.executable, "-m", "sfpp.bench", "--help"],
            cwd=str(Path(__file__).resolve().parents[1]),
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--no-window-aware-capacity", result.stdout)
        self.assertIn("--advert-window-capacity", result.stdout)


class MvpPrecedence(unittest.TestCase):
    def _opts(self, *args):
        return C.build_parser(length_defaults="legacy").parse_args(["--mvp", *args])

    def test_mvp_turns_window_aware_on(self):
        opts = C.apply_mvp(self._opts())
        self.assertTrue(opts.window_aware_capacity)
        self.assertEqual(opts.advert_window_capacity, "adaptive")

    def test_an_explicit_no_overrides_the_preset(self):
        opts = C.apply_mvp(self._opts("--no-window-aware-capacity"))
        self.assertFalse(opts.window_aware_capacity)

    def test_an_explicit_capacity_rule_survives_the_preset(self):
        opts = C.apply_mvp(self._opts("--advert-window-capacity", "per-peer"))
        self.assertEqual(opts.advert_window_capacity, "per-peer")

    def test_an_explicit_fixed_capacity_survives_the_preset(self):
        opts = C.apply_mvp(self._opts("--advert-window-capacity", "48"))
        self.assertEqual(opts.advert_window_capacity, "48")


if __name__ == "__main__":
    unittest.main()
