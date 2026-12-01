import unittest

from . import topology_real as T


class AntennaHeight(unittest.TestCase):
    def test_a_site_altitude_never_becomes_the_antenna_height(self):
        node = {"kind": "repeater", "elevation_m": 513.0}
        self.assertEqual(T.antenna_height_m(node, 10.9), 10.9)

    def test_a_companion_keeps_the_hand_height(self):
        node = {"kind": "companion", "elevation_m": 120.0}
        self.assertEqual(T.antenna_height_m(node, 10.9), T.COMPANION_HEIGHT_M)

    def test_a_fitted_mast_of_any_height_in_the_fit_s_range_is_kept(self):
        self.assertEqual(T.antenna_height_m({"kind": "repeater"}, 62.07648776086137),
                         62.07648776086137)
        self.assertEqual(T.antenna_height_m({"kind": "repeater"}, 150.0), 150.0)


if __name__ == "__main__":
    unittest.main()
