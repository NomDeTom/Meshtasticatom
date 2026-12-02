"""Hand-computed range arithmetic for the sketch-windowing fallbacks (analysis §2.3-§2.6)."""

import unittest

from . import windowing as W


class HashRanges(unittest.TestCase):
    def test_the_prefix_is_the_top_bits(self):
        self.assertEqual(W.hash_prefix(0b1011_0000_0000_0000, 2), 0b10)
        self.assertEqual(W.hash_prefix(0b1011_0000_0000_0000, 4), 0b1011)
        self.assertEqual(W.hash_prefix(1234, 0), 0)
        self.assertEqual(W.hash_prefix(1234, 20), W.hash_prefix(1234, 16))

    def test_the_depth_fits_the_difference_into_the_capacity(self):
        # Analysis §2.6: d≈108, c=48 -> D=2, four ranges.
        self.assertEqual(W.range_depth(108, 48), 2)
        self.assertEqual(W.range_depth(48, 48), 0)
        self.assertEqual(W.range_depth(49, 48), 1)
        self.assertEqual(W.range_depth(4, 48), 0)

    def test_the_ranges_group_by_prefix(self):
        groups = W.range_buckets([0x0000, 0x4000, 0x8000, 0xC000], 2)
        self.assertEqual([len(group) for group in groups], [1, 1, 1, 1])
        self.assertEqual(W.range_buckets([], 2), [])


class Staged(unittest.TestCase):
    def test_the_analysis_warm_start_takes_three_ranges(self):
        # Analysis §2.5: four ranges of ~27, d≈108, c=48 -> 108, 81, 54, then 27 decodes.
        stages, remaining = W.staged_stages([27, 27, 27, 27], 48)
        self.assertEqual((stages, remaining), (3, 27))

    def test_a_whole_listing_is_one_stage(self):
        self.assertEqual(W.staged_stages([179], 48), (1, 0))

    def test_a_difference_that_already_fits_takes_no_stage(self):
        self.assertEqual(W.staged_stages([], 48), (0, 0))


class Extension(unittest.TestCase):
    def test_doubling_reaches_the_difference(self):
        # Analysis §2.4: c=4 -> 8 -> 16 -> 32 -> 48, four round trips, 176 B of new sums.
        target, rounds = W.extension_target(4, 108)
        self.assertEqual((target, rounds), (48, 4))
        self.assertEqual(W.extension_bytes(4, target), 176)

    def test_a_small_gap_is_one_round_trip(self):
        # Analysis §2.4: c=35, c'=48 -> 52 B in one round trip.
        target, rounds = W.extension_target(35, 48)
        self.assertEqual((target, rounds), (48, 1))
        self.assertEqual(W.extension_bytes(35, target), 52)


class Interval(unittest.TestCase):
    def test_the_shared_interval_is_the_shorter_window(self):
        now = 1_000_000.0
        t0, t1 = W.interval_bounds(now, 3600_000.0, 7200_000.0, 300_000.0)
        self.assertEqual(t0, now - 3600_000.0)
        self.assertEqual(t1, now - 300_000.0)


if __name__ == "__main__":
    unittest.main()
