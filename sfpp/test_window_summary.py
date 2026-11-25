"""Tests for the Q2d window summary, digest request and passive flag."""

import unittest

from . import bench
from . import campaign as C
from .sketchindex import checksum_contribution


class WindowSummary(unittest.TestCase):
    def test_the_summary_is_count_and_xor_of_bucket_checksums(self):
        c = bench._campaign(
            "enum",
            "SHORT_FAST",
            1.0,
            1,
            60,
            extra=["--window-summary", "directed", "--window-hours", "24"],
        )
        try:
            c.mesh.now = 48 * 3600_000.0
            bench._preload(c, 1)
            server = next(iter(c.servers.values()))
            digests = c._window_bucket_digests(server)
            count, checksum = c._window_summary(server)
            self.assertEqual(count, sum(value[0] for value in digests.values()))
            expected = 0
            for value in digests.values():
                expected ^= value[1]
            self.assertEqual(checksum, expected)
        finally:
            c.close()

    def test_a_mismatching_advert_requests_digests_on_the_same_advert(self):
        c = bench._campaign(
            "enum",
            "SHORT_FAST",
            1.0,
            1,
            60,
            extra=["--window-summary", "directed", "--window-hours", "24"],
        )
        try:
            server = next(iter(c.servers.values()))
            peer = next(i for i in c.servers if i != server.index)
            before = c.counters.window_digest_requests
            c._check_window_summary(
                server,
                {"src": peer, "window_count": 99, "window_checksum": 99},
            )
            self.assertEqual(c.counters.window_digest_requests, before + 1)
            self.assertEqual(c.hole_found_adverts, [0])
        finally:
            c.close()

    def test_the_passive_flag_marks_listen_only_archives(self):
        c = bench._campaign(
            "enum",
            "SHORT_FAST",
            1.0,
            1,
            60,
            extra=["--listen-only-archives", "1", "--servers", "3"],
        )
        try:
            self.assertEqual(len(c.listen_only), 1)
            server = c.servers[next(iter(c.listen_only))]
            self.assertIsNotNone(server)
        finally:
            c.close()

    def test_a_small_run_records_the_q2d_fields(self):
        result = bench.scenario_t2(
            arm="enum",
            preset="SHORT_FAST",
            n=2,
            seed=2,
            hours=1.0,
            behind=1,
            preload_buckets=1,
            extra=[
                "--window-summary",
                "directed",
                "--window-hours",
                "24",
                "--listen-only-archives",
                "1",
                "--bucket-mode",
                "content",
                "--coordination",
                "leaderless",
            ],
        )
        self.assertEqual(result["window_summary"], "directed")
        self.assertEqual(result["listen_only_archives"], 1)
        self.assertIsInstance(result["hole_found_adverts"], list)


if __name__ == "__main__":
    unittest.main()
