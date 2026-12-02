"""The time-sliced range listing arm and C3's doomed-decode guard."""

import unittest

from . import bench
from . import campaign as C


def _campaign(*extra):
    return bench._campaign(
        "enum",
        "SHORT_FAST",
        0.2,
        1,
        60,
        extra=["--hole-ledger", "--object-time", "stamped", *extra],
    )


class Slices(unittest.TestCase):
    def test_slices_cover_the_whole_interval(self):
        slices = C.range_listing_slices(1000, 5000, 4)
        self.assertEqual(slices[0][0], 1000)
        self.assertEqual(slices[-1][1], 5000)
        self.assertTrue(all(a[1] == b[0] for a, b in zip(slices, slices[1:])))

    def test_one_slice_is_allowed(self):
        self.assertEqual(C.range_listing_slices(0, 10, 1), [(0.0, 10.0)])


class RangeListing(unittest.TestCase):
    def test_off_by_default_and_on_counts_each_slice(self):
        c = _campaign()
        try:
            self.assertFalse(c.range_listing)
            server = next(iter(c.servers.values()))
            peer = next(i for i in c.servers if i != server.index)
            sent = []
            noted = []
            c._sr_send = lambda *args, **kwargs: sent.append(args[0]) or True
            c._ledger_note_difference = (
                lambda server, peer, ids, t0, t1: noted.append((t0, t1, list(ids)))
            )
            c.range_listing = True
            c.range_listing_slices = 4
            c._range_listing_repair(server, peer, 0.0, 4000.0, 48)
            self.assertEqual(c.counters.range_listings_sent, 4)
            self.assertEqual(len(sent), 4)
        finally:
            c.close()

    def test_switches_are_parsed(self):
        c = _campaign("--range-listing")
        try:
            self.assertTrue(c.range_listing)
        finally:
            c.close()

