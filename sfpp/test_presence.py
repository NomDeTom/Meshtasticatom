"""Tests for the multi-outage presence model (P3/S6)."""

import unittest

from . import bench


class Presence(unittest.TestCase):
    def test_a_client_can_have_more_than_one_outage(self):
        c = bench._campaign(
            "enum",
            "SHORT_FAST",
            6.0,
            1,
            60,
            extra=[
                "--servers",
                "2",
                "--client-outage-hours",
                "1",
                "--client-outages",
                "2",
                "--client-requests-per-hour",
                "1",
                "--client-fraction",
                "0.25",
            ],
        )
        try:
            c._schedule_client_requests()
            self.assertGreaterEqual(len(c.client_requests), 1)
            self.assertEqual(
                c.client_metrics["outages"], 2 * len(c.client_requests)
            )
        finally:
            c.close()

    def test_one_outage_remains_the_default(self):
        c = bench._campaign(
            "enum",
            "SHORT_FAST",
            6.0,
            1,
            60,
            extra=[
                "--servers",
                "2",
                "--client-outage-hours",
                "1",
                "--client-requests-per-hour",
                "1",
                "--client-fraction",
                "0.25",
            ],
        )
        try:
            c._schedule_client_requests()
            self.assertEqual(c.client_metrics["outages"], len(c.client_requests))
        finally:
            c.close()


if __name__ == "__main__":
    unittest.main()
