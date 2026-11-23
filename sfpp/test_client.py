"""The client hydration path (R1) and its one-outage presence assumption."""

import unittest

from .campaign import build_parser, run_once


class ClientRecovery(unittest.TestCase):
    def test_a_returning_client_recovers_a_missed_text(self):
        opts = build_parser().parse_args(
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
                "--no-charts",
            ]
        )
        report = run_once(opts, seed=5)
        client = report["client"]
        self.assertGreater(client["requests"], 0)
        self.assertGreater(client["recovered"], 0, "no client recovered a missed text")
        self.assertIsNotNone(client["latency_p50_ms"])
        self.assertGreater(client["reply_bytes"], 0)


if __name__ == "__main__":
    unittest.main()
