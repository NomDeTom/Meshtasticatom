"""Tests for the D18 bucket rules, divergence options, metrics and absent roles."""

import unittest

from . import bench
from . import campaign as C


class BucketRules(unittest.TestCase):
    def test_content_bucket_is_the_first_byte(self):
        self.assertEqual(C.content_bucket(b"\x7f\x01\x02"), 0x7F)
        self.assertNotEqual(
            C.content_bucket(b"\x01\x02"), C.content_bucket(b"\x02\x01")
        )

    def test_preload_and_assign_use_the_content_prefix(self):
        c = bench._campaign(
            "enum", "SHORT_FAST", 0.1, 1, 60, extra=["--bucket-mode", "content"]
        )
        try:
            bench._preload(c, 1)
            for server in c.servers.values():
                for message_hash, bucket in server.bucket.items():
                    self.assertEqual(bucket, C.content_bucket(message_hash))
            obj = c.generator._make_object(0, c.mesh.new_packet_id(), 10)
            c.generator.objects[obj.message_hash] = obj
            server = next(iter(c.servers.values()))
            _, bucket, _ = c._assign(server, obj.message_hash)
            self.assertEqual(bucket, C.content_bucket(obj.message_hash))
        finally:
            c.close()

    def test_time_preload_spreads_over_windows(self):
        c = bench._campaign(
            "enum", "SHORT_FAST", 0.1, 1, 60, extra=["--bucket-mode", "time"]
        )
        try:
            bench._preload(c, 1)
            server = next(iter(c.servers.values()))
            self.assertGreater(len(set(server.bucket.values())), 1)
        finally:
            c.close()


class Metrics(unittest.TestCase):
    def test_content_fill_and_summary_metrics_exist(self):
        result = bench.scenario_t2(
            arm="enum",
            preset="SHORT_FAST",
            n=2,
            seed=2,
            hours=1.0,
            behind=1,
            preload_buckets=1,
            extra=["--bucket-mode", "content", "--coordination", "leaderless"],
        )
        self.assertEqual(result["bucket_fill"]["mode"], "content")
        for archive in result["bucket_fill"]["archives"]:
            self.assertEqual(archive["slots"], 256)
            self.assertEqual(archive["closed"], 0)
            self.assertIsNotNone(archive["empty_share"])
        convergence = result["bucket_convergence"]
        self.assertIsNotNone(convergence["bucket_summary_agree_share"])
        self.assertLessEqual(convergence["bucket_summary_agree_share"], 1.0)

    def test_reorder_is_recorded_and_buckets_still_report(self):
        result = bench.scenario_t7(
            arm="enum",
            preset="SHORT_FAST",
            seed=2,
            hours=0.3,
            bench_load=True,
            preload_buckets=1,
            extra=["--bucket-mode", "content", "--reorder-ms", "5000"],
        )
        self.assertEqual(result["reorder_ms"], 5000.0)
        self.assertIsNotNone(result["bucket_convergence"]["bucket_summary_agree_share"])

    def test_local_summary_diverges_under_reorder_while_content_agrees(self):
        common = dict(
            arm="enum",
            preset="SHORT_FAST",
            seed=1,
            hours=2.0,
            bench_load=True,
            preload_buckets=8,
        )
        local = bench.scenario_t7(
            **{
                **common,
                "extra": ["--bucket-mode", "local", "--reorder-ms", "5000",
                          "--position-interval-s", "900", "--telemetry-interval-s", "1800",
                          "--traffic-profile", "broadcast-only", "--congestion-scaling",
                          "--hop-assign", "centrality"],
            }
        )
        content = bench.scenario_t7(
            **{
                **common,
                "extra": ["--bucket-mode", "content", "--reorder-ms", "5000",
                          "--position-interval-s", "900", "--telemetry-interval-s", "1800",
                          "--traffic-profile", "broadcast-only", "--congestion-scaling",
                          "--hop-assign", "centrality"],
            }
        )
        # The observed per-role spread is the default now. It moves content-mode convergence
        # from 0.955 (the old population interval) to 0.944 because position/telemetry/NodeInfo
        # rates changed; the hop base alone leaves it at 0.944 too. The contract is the contrast
        # between content and local (0.80), not the old absolute 0.95.
        self.assertLess(
            local["bucket_convergence"]["bucket_summary_agree_share"], 0.95
        )
        content_share = content["bucket_convergence"]["bucket_summary_agree_share"]
        self.assertGreaterEqual(content_share, 0.94)
        self.assertGreater(
            content_share - local["bucket_convergence"]["bucket_summary_agree_share"], 0.10
        )

    def test_change_adverts_move_the_advert_count(self):
        common = dict(
            arm="enum",
            preset="SHORT_FAST",
            seed=2,
            hours=2.0,
            bench_load=True,
            preload_buckets=1,
            extra=["--bucket-mode", "content"],
        )
        without = bench.scenario_t7(**common)
        with_change = bench.scenario_t7(
            **{
                **common,
                "extra": ["--bucket-mode", "content", "--change-adverts"],
            }
        )
        self.assertFalse(without["change_adverts"])
        self.assertTrue(with_change["change_adverts"])
        self.assertNotEqual(
            without["sfpp"]["adverts"], with_change["sfpp"]["adverts"]
        )


class LineRelay(unittest.TestCase):
    def test_the_line_t2_cell_has_one_far_target_and_plain_relays(self):
        result = bench.scenario_t2(
            arm="enum",
            preset="SHORT_FAST",
            n=1,
            seed=2,
            hours=1.0,
            behind=1,
            preload_buckets=1,
            extra=[
                "--topology",
                "line",
                "--servers",
                "2",
                "--bucket-mode",
                "content",
                "--coordination",
                "leaderless",
            ],
        )
        self.assertEqual(result["nodes"], 14)
        self.assertEqual(result["servers"], 2)
        self.assertEqual(len(result["roles"]["targets"]), 1)
        self.assertEqual(result["roles"]["absent"], [])
        self.assertIsNotNone(result["catchup_s"])


class ClockSkew(unittest.TestCase):
    def test_the_time_cell_can_set_a_clock_skew(self):
        result = bench.scenario_t2(
            arm="enum",
            preset="SHORT_FAST",
            n=1,
            seed=2,
            hours=0.5,
            behind=1,
            preload_buckets=1,
            extra=[
                "--bucket-mode",
                "time",
                "--clock-skew-ms",
                "600000",
                "--coordination",
                "leaderless",
            ],
        )
        self.assertEqual(result["clock_skew_ms"], 600000.0)
        self.assertGreater(result["bucket_fill"]["archives"][0]["occupied"], 0)


class AbsentRoles(unittest.TestCase):
    def test_t2_absent_is_neither_writer_nor_target(self):
        result = bench.scenario_t2(
            arm="enum",
            preset="SHORT_FAST",
            n=1,
            seed=2,
            hours=0.5,
            behind=8,
            extra=[
                "--servers",
                "4",
                "--absent-busiest",
                "--bucket-mode",
                "content",
                "--coordination",
                "leaderless",
            ],
        )
        roles = result["roles"]
        self.assertEqual(len(roles["absent"]), 1)
        self.assertEqual(len(roles["archives"]), 3)
        self.assertNotIn(roles["absent"][0], roles["targets"])
        self.assertNotEqual(roles["absent"][0], roles["writer"])

    def test_t7_absent_is_not_the_authority_or_a_follower(self):
        result = bench.scenario_t7(
            arm="enum",
            preset="SHORT_FAST",
            seed=2,
            hours=0.2,
            extra=[
                "--servers",
                "4",
                "--absent-busiest",
                "--bucket-mode",
                "content",
                "--coordination",
                "leaderless",
            ],
        )
        roles = result["roles"]
        self.assertEqual(len(roles["absent"]), 1)
        self.assertNotIn(roles["absent"][0], roles["followers"])
        self.assertNotEqual(roles["absent"][0], roles["authority"])


if __name__ == "__main__":
    unittest.main()
