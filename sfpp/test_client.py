"""The client hydration path (R1) and its one-outage presence assumption."""

import unittest

from . import bench
from .campaign import build_parser, run_once


class ClientRecovery(unittest.TestCase):
    def test_a_returning_client_recovers_a_missed_text(self):
        opts = build_parser(length_defaults="legacy").parse_args(
            [
                "--nodes", "8",
                "--area", "1000",
                "--min-dist", "20",
                "--servers", "1",
                "--protocol", "enum",
                "--client-requests-per-hour", "6",
                "--client-fraction", "0.8",
                "--client-outage-hours", "0.4",
                "--hours", "1.0",
                "--advert-interval-s", "30",
                "--pacer-interval-s", "1",
                "--pacer-max-frames", "100",
                "--traffic-profile", "broadcast-only",
                "--congestion-scaling", "--hop-assign", "centrality",
                "--no-charts",
            ]
        )
        report = run_once(opts, seed=5)
        client = report["client"]
        self.assertGreater(client["requests"], 0)
        self.assertGreater(client["recovered"], 0, "no client recovered a missed text")
        self.assertIsNotNone(client["latency_p50_ms"])
        self.assertGreater(client["reply_bytes"], 0)

    def test_the_claim_rule_lets_one_archive_answer(self):
        opts = build_parser(length_defaults="legacy").parse_args(
            [
                "--nodes", "10",
                "--area", "1000",
                "--min-dist", "20",
                "--servers", "3",
                "--protocol", "enum",
                "--client-requests-per-hour", "4",
                "--client-fraction", "0.5",
                "--client-outage-hours", "0.2",
                "--client-request-selection", "claim",
                "--hours", "1.0",
                "--advert-interval-s", "30",
                "--pacer-interval-s", "1",
                "--pacer-max-frames", "100",
                "--traffic-profile", "broadcast-only",
                "--congestion-scaling", "--hop-assign", "centrality",
                "--no-charts",
            ]
        )
        report = run_once(opts, seed=5)
        self.assertGreater(report["client"]["claims"], 0)
        self.assertEqual(report["sfpp"]["duplicate_serves"], 0)

    def test_a_lying_archive_shows_up_in_placement_error(self):
        opts = build_parser(length_defaults="legacy").parse_args(
            [
                "--nodes", "8",
                "--area", "1000",
                "--min-dist", "20",
                "--servers", "1",
                "--protocol", "enum",
                "--client-requests-per-hour", "6",
                "--client-fraction", "0.8",
                "--client-outage-hours", "0.4",
                "--liar-archives", "1",
                "--liar-offset-s", "3600",
                "--hours", "1.0",
                "--advert-interval-s", "30",
                "--pacer-interval-s", "1",
                "--pacer-max-frames", "100",
                "--traffic-profile", "broadcast-only",
                "--congestion-scaling", "--hop-assign", "centrality",
                "--no-charts",
            ]
        )
        client = run_once(opts, seed=5)["client"]
        self.assertGreater(client["placement_error_p50_ms"], 1_000_000.0)


class NoNearestArchive(unittest.TestCase):
    def test_a_solo_archive_skips_the_request(self):
        c = bench._campaign(
            "enum",
            "SHORT_FAST",
            0.2,
            1,
            60,
            extra=["--servers", "1", "--client-requests-per-hour", "6"],
        )
        try:
            self.assertEqual(len(c.servers), 1)
            server = next(iter(c.servers.values()))
            c.client_requests[server.index] = {
                "cursor": 0,
                "last_request_ms": 0.0,
                "pending_ms": None,
                "outage_until": 0.0,
            }
            before = getattr(c.counters, "client_requests_no_archive", 0)
            c._client_request(server.index)
            self.assertEqual(
                c.counters.client_requests_no_archive, before + 1
            )
            self.assertEqual(c.client_metrics["requests"], 0)
        finally:
            c.close()


if __name__ == "__main__":
    unittest.main()
