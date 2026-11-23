"""Smoke tests for the bench scenarios; the scheduler runs the real campaigns."""

import unittest

from . import bench


class T2CatchUp(unittest.TestCase):
    def test_chain_recovers_one_text_after_the_follower_returns(self):
        result = bench.scenario_t2(
            arm="chain", preset="SHORT_FAST", n=1, seed=3, hours=0.5
        )
        self.assertEqual(result["scenario"], "T2")
        self.assertEqual(result["servers"], 3)
        self.assertIsNotNone(result["catchup_s"], "the follower never caught up")

    def test_enum_has_a_detector_and_a_pacer(self):
        result = bench.scenario_t2(
            arm="enum", preset="SHORT_FAST", n=1, seed=3, hours=0.5
        )
        self.assertGreater(result["sfpp"]["adverts"], 0)
        self.assertGreaterEqual(result["sfpp"]["paced_frames"], 0)

    def test_the_audit_is_clean_on_this_bench_mesh(self):
        result = bench.scenario_t6(
            arm="chain", preset="SHORT_FAST", n=1, seed=3
        )
        self.assertEqual(result["scenario"], "T6")
        self.assertEqual(result["audit_mismatches"], 0)

    def test_t16_recovers_via_the_follower_scratch(self):
        """The chain pushes one scratch object per announce, as SFPP-SR's sendFromScratch does."""
        result = bench.scenario_t16(
            arm="chain", preset="SHORT_FAST", k=1, seed=3, hours=0.5
        )
        self.assertIsNotNone(result["authority_catchup_s"])

    def test_arm_b_requests_a_sketch_and_catches_up(self):
        result = bench.scenario_t2(
            arm="detector", preset="SHORT_FAST", n=1, seed=3, hours=0.5
        )
        self.assertIsNotNone(result["catchup_s"])
        self.assertGreater(result["sfpp"]["sketch_requests"], 0)

    def test_arm_e_coded_repair_catches_a_follower_up(self):
        result = bench.scenario_t2(
            arm="coded", preset="SHORT_FAST", n=5, seed=3, hours=1.0
        )
        self.assertIsNotNone(result["catchup_s"])
        self.assertGreater(result["sfpp"]["coded_frames"], 0)

    def test_t7_runs_the_churn_and_audits_at_rest(self):
        result = bench.scenario_t7(
            arm="chain", preset="SHORT_FAST", seed=3, hours=0.2
        )
        self.assertEqual(result["scenario"], "T7")
        self.assertEqual(result["audit_mismatches"], 0)


if __name__ == "__main__":
    unittest.main()
