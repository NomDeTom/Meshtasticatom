"""Three reach-shape measures and the secondary histogram/mmean figures."""

import unittest

from sfpp import reachscore as R


class Shape(unittest.TestCase):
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
