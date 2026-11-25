"""Tests for the Q2b retention, stamped time, W metrics and sketch-capacity cells."""

import unittest

from . import bench


class StampedTime(unittest.TestCase):
    def test_first_archive_stamps_and_a_lower_stamp_refiles(self):
        c = bench._campaign(
            "enum",
            "SHORT_FAST",
            2.0,
            1,
            60,
            extra=["--object-time", "stamped", "--bucket-mode", "time"],
        )
        try:
            c.mesh.now = 5 * 3600_000.0
            obj = c.generator._make_object(0, c.mesh.new_packet_id(), 10)
            c.generator.objects[obj.message_hash] = obj
            server = next(iter(c.servers.values()))
            c._archive_text(server, obj.message_hash)
            self.assertEqual(obj.stamp_ms, int(c.mesh.now))
            old_bucket = server.bucket[obj.message_hash]
            c._apply_stamp(server, obj.message_hash, 0)
            self.assertEqual(obj.stamp_ms, 0)
            self.assertNotEqual(server.bucket[obj.message_hash], old_bucket)
            self.assertEqual(c.counters.stamp_refiles, 1)
        finally:
            c.close()


class Retention(unittest.TestCase):
    def test_one_hour_retention_evicts_before_a_two_hour_hole_returns(self):
        result = bench.scenario_t2(
            arm="enum",
            preset="SHORT_FAST",
            n=1,
            seed=2,
            hours=3.0,
            behind=1,
            return_after_h=2.0,
            extra=[
                "--bucket-mode",
                "content",
                "--coordination",
                "leaderless",
                "--retention-hours",
                "1",
            ],
        )
        self.assertEqual(result["hole_age_h"], 2.0)
        self.assertIsNone(result["catchup_s"])
        self.assertGreater(result["sfpp"]["retention_evicted"], 0)

    def test_retention_pattern_is_per_archive(self):
        c = bench._campaign(
            "enum",
            "SHORT_FAST",
            1.0,
            1,
            60,
            extra=["--retention-hours", "24,48,72", "--servers", "3"],
        )
        try:
            values = sorted(
                server.retention_ms / 3600_000.0
                for server in c.servers.values()
            )
            self.assertEqual(values, [24.0, 48.0, 72.0])
        finally:
            c.close()


class WindowMetrics(unittest.TestCase):
    def test_w_metrics_exist_and_compare_sets(self):
        result = bench.scenario_t2(
            arm="enum",
            preset="SHORT_FAST",
            n=2,
            seed=2,
            hours=2.0,
            behind=1,
            preload_buckets=1,
            extra=[
                "--bucket-mode",
                "content",
                "--coordination",
                "leaderless",
                "--window-hours",
                "24",
            ],
        )
        metrics = result["window_metrics"]
        self.assertIsNotNone(metrics)
        self.assertEqual(metrics["window_hours"], 24.0)
        self.assertIsNotNone(metrics["window_agree_share"])
        self.assertIsNotNone(metrics["bucket_summary_agree_share_w"])
        self.assertEqual(
            sorted(metrics["holes_by_age"]), ["0-6", "12-24", "6-12", ">24"]
        )


class SketchCapacity(unittest.TestCase):
    def test_a_larger_advert_sketch_costs_more(self):
        common = dict(
            arm="enum",
            preset="SHORT_FAST",
            n=2,
            seed=2,
            hours=2.0,
            behind=1,
            extra=["--bucket-mode", "content", "--coordination", "leaderless"],
        )
        small = bench.scenario_t2(
            **{**common, "extra": common["extra"] + ["--sketch-capacity", "4"]}
        )
        large = bench.scenario_t2(
            **{**common, "extra": common["extra"] + ["--sketch-capacity", "16"]}
        )
        self.assertEqual(small["sketch_capacity"], 4)
        self.assertEqual(large["sketch_capacity"], 16)
        self.assertGreater(large["sfpp"]["advert_bytes"], small["sfpp"]["advert_bytes"])


if __name__ == "__main__":
    unittest.main()
