"""The firmware's peer loss: advert-gap inbound loss, round-trip loss and loss ranking.

Hand-computed from SfppPeerLink.{h,cpp} and the ledger's rankedLoss/backoff.
"""

import unittest

from .hole_ledger import HoleLedger
from .peer_link import PeerLinks

ROOT = b"root"


def _seen(links, peer, times):
    for at in times:
        links.note_advert(peer, at)


class Inbound(unittest.TestCase):
    def test_the_cadence_is_the_median_of_seven_gaps_known_after_three(self):
        links = PeerLinks()
        _seen(links, 10, [0, 300_000, 600_000])
        link = links.find(10)
        self.assertEqual(link.gap_count, 2)
        self.assertEqual(link.base_interval_ms, 0)
        links.note_advert(10, 900_000)
        self.assertEqual(link.gap_count, 3)
        self.assertEqual(link.base_interval_ms, 300_000)
        # Nine more gaps, two long, and the median still tracks the normal cadence.
        _seen(links, 10, [1_200_000, 1_500_000, 2_400_000, 2_700_000, 3_000_000, 3_300_000])
        self.assertEqual(links.find(10).base_interval_ms, 300_000)

    def test_a_float_clock_still_counts_integer_gaps(self):
        links = PeerLinks()
        _seen(links, 10, [0.0, 300_000.0, 600_000.0, 900_000.0])
        links.note_advert(10, 1_800_000.0)
        self.assertEqual(links.find(10).inbound_samples, 4)
        self.assertAlmostEqual(links.find(10).inbound_loss, 0.5, places=6)

    def test_a_gap_counts_misses_and_an_extra_advert_is_no_sample(self):
        links = PeerLinks()
        _seen(links, 10, [0, 300_000, 600_000, 900_000])
        link = links.find(10)
        self.assertEqual(link.inbound_samples, 1)
        self.assertEqual(link.inbound_loss, 0.0)
        # Three cadences at 300 s: one arrived and two did not.
        links.note_advert(10, 1_800_000)
        self.assertAlmostEqual(link.inbound_loss, 0.5, places=6)
        self.assertEqual(link.inbound_samples, 4)
        # A 30 s gap is an extra advert, not a cadence sample.
        before = (link.inbound_loss, link.inbound_samples, link.gap_count)
        links.note_advert(10, 1_830_000)
        self.assertEqual(
            (link.inbound_loss, link.inbound_samples, link.gap_count), before
        )

    def test_one_gap_counts_at_most_eight_misses(self):
        links = PeerLinks()
        _seen(links, 10, [0, 300_000, 600_000, 900_000])
        before = links.find(10).inbound_samples
        links.note_advert(10, 900_000 + 300_000 * 100)
        # One arrived and at most eight missed, whatever the gap.
        self.assertEqual(links.find(10).inbound_samples - before, 9)
        other = PeerLinks()
        _seen(other, 10, [0, 300_000, 600_000, 900_000])
        other.note_advert(10, 900_000 + 300_000 * 9)
        self.assertAlmostEqual(
            links.find(10).inbound_loss, other.find(10).inbound_loss, places=9
        )


class RoundTrip(unittest.TestCase):
    def test_a_peer_is_rated_after_three_samples(self):
        links = PeerLinks()
        self.assertFalse(links.rated(10))
        links.note_exchange(10, 4, 3)
        links.note_exchange(10, 4, 3)
        self.assertFalse(links.rated(10))
        links.note_exchange(10, 4, 3)
        self.assertTrue(links.rated(10))
        self.assertAlmostEqual(links.find(10).round_trip_loss, 0.25)
        self.assertEqual(links.loss_percent(10), 25)

    def test_the_worse_of_the_two_losses_is_reported(self):
        links = PeerLinks()
        _seen(links, 10, [0, 300_000, 600_000, 900_000, 2_100_000])
        for _ in range(3):
            links.note_exchange(10, 4, 4)
        self.assertGreater(links.loss_percent(10), 0)
        self.assertEqual(links.find(10).round_trip_loss, 0.0)


class Ranking(unittest.TestCase):
    def test_the_lower_loss_source_is_asked_and_an_unrated_peer_counts_as_fifty(self):
        led = HoleLedger(mvp=True)
        led.set_peer_loss(10, 10, True, 5)
        led.set_peer_loss(20, 60, True, 5)
        led.note_hole(ROOT, 1, 10, 0, 0)
        led.note_hole(ROOT, 1, 20, 0, 0)
        self.assertEqual(led.next_due(0)["peer"], 10)
        # Unrated 30 is middling: after the rated 10, before the rated 60.
        led2 = HoleLedger(mvp=True)
        led2.set_peer_loss(10, 80, True, 5)
        led2.note_hole(ROOT, 1, 10, 0, 0)
        led2.note_hole(ROOT, 1, 30, 0, 0)
        self.assertEqual(led2.next_due(0)["peer"], 30)

    def test_a_failed_request_backs_off_proportionally_to_a_rated_loss(self):
        led = HoleLedger(mvp=True)
        led.set_peer_loss(10, 50, True, 5)
        led.note_hole(ROOT, 1, 10, 0, 0)
        led.next_due(0)
        led.failed(ROOT, 1, 1_000)
        # One attempt: 30 s base, +50% = 45 s.
        self.assertEqual(led.find(ROOT, 1).next_retry_ms, 46_000)

    def test_the_backoff_cap_holds_for_a_lossy_peer(self):
        led = HoleLedger(mvp=True)
        led.set_peer_loss(10, 100, True, 5)
        led.note_hole(ROOT, 1, 10, 0, 0)
        now = 0
        delays = []
        for _ in range(20):
            due = led.next_due(now)
            if due is None:
                break
            led.failed(ROOT, 1, now)
            hole = led.find(ROOT, 1)
            delays.append(hole.next_retry_ms - now)
            now = hole.next_retry_ms
        self.assertTrue(all(delay <= led.max_backoff_ms for delay in delays))
        self.assertEqual(delays[-1], led.max_backoff_ms)


if __name__ == "__main__":
    unittest.main()
