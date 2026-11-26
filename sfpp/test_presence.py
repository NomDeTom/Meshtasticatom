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


class PassiveShare(unittest.TestCase):
    def test_the_share_selects_the_last_half_or_all_but_one(self):
        for share, expected in (("50", 2), ("most", 3)):
            c = bench._campaign(
                "enum",
                "SHORT_FAST",
                1.0,
                1,
                60,
                extra=["--servers", "4", "--passive-share", share],
            )
            try:
                self.assertEqual(len(c.passive_archives), expected)
            finally:
                c.close()

    def test_a_passive_archive_sends_no_request(self):
        c = bench._campaign(
            "enum",
            "SHORT_FAST",
            1.0,
            1,
            60,
            extra=["--servers", "4", "--passive-share", "50"],
        )
        try:
            passive = next(iter(c.passive_archives))
            for kind in ("sr:range_request", "sr:enum_request", "sr:item_request"):
                c._sr_send(passive, kind, {"src": passive}, 20)
            self.assertEqual(c.mesh.sr_tx_bytes_by_node[passive], 0)
        finally:
            c.close()

    def test_hybrid_keeps_the_same_nonempty_passive_set(self):
        common = ["--servers", "4", "--passive-share", "50"]
        passive = bench._campaign(
            "enum", "SHORT_FAST", 1.0, 1, 60, extra=common
        )
        hybrid = bench._campaign(
            "enum",
            "SHORT_FAST",
            1.0,
            1,
            60,
            extra=common + ["--holdoff-adverts", "1"],
        )
        try:
            self.assertTrue(passive.passive_archives)
            self.assertEqual(hybrid.passive_archives, passive.passive_archives)
        finally:
            passive.close()
            hybrid.close()

    def test_holdoff_reactivates_a_passive_archive(self):
        c = bench._campaign(
            "enum",
            "SHORT_FAST",
            0.01,
            1,
            1,
            extra=[
                "--servers",
                "4",
                "--passive-share",
                "50",
                "--holdoff-adverts",
                "1",
                "--advert-interval-s",
                "1",
            ],
        )
        try:
            self.assertTrue(c.passive_archives)
            c.run()
            self.assertTrue(c.passive_archives_released)
            self.assertEqual(c.passive_archives_released, c.passive_archives)
        finally:
            c.close()


if __name__ == "__main__":
    unittest.main()
