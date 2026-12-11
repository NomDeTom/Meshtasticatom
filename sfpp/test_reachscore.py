"""Three reach-shape measures and the secondary histogram/mmean figures."""

import unittest

from sfpp import reachscore as R


class Shape(unittest.TestCase):
    def test_different_lengths_are_padded_with_zero_bins(self):
        self.assertAlmostEqual(R.score([1, 0, 0], [1, 0, 0, 1])["histogram_distance"], 100.0)

    def test_three_measures_and_secondary_numbers(self):
        counts = [5, 3, 2, 0, 0, 0, 0, 0, 0, 4, 1, 0]
        out = R.score(counts, [4, 2, 3, 0, 0, 0, 0, 0, 0, 5, 1, 0])
        self.assertEqual(out["local_peak_12"], 8 / 15 * 100)
        self.assertEqual(out["far_hump_position"], 10)
        self.assertEqual(out["far_hump_height"], 4 / 15 * 100)
        self.assertAlmostEqual(out["mean_gateways"], sum((k + 1) * c for k, c in enumerate(counts)) / 15)
        self.assertAlmostEqual(out["histogram_distance"], 100 * 4 / 15, places=2)


if __name__ == "__main__":
    unittest.main()

class Windows(unittest.TestCase):
    def test_pair_distance_is_direct_between_two_windows(self):
        self.assertAlmostEqual(R.pair_distance([1, 0], [0, 1]), 200.0)

    def test_two_window_difference_and_seed_band(self):
        out = R.window_compare([1, 0], [0, 1], [1, 0])
        self.assertEqual(out["difference"]["far_hump_position"], 1)
        band = R.seed_band([[1, 0], [0, 1]], [1, 0])
        self.assertEqual(band["far_hump_position"]["min"], 1)
        self.assertEqual(band["far_hump_position"]["max"], 2)
