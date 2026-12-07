"""The three-state reach measurement: heard, missed, unknown."""

import unittest

from . import reach


class States(unittest.TestCase):
    def test_a_heard_packet_is_heard_even_if_the_mask_says_down(self):
        row = reach.states([0], set(), [0, 1])
        self.assertEqual(row, {"heard": 1, "missed": 0, "unknown": 1})

    def test_up_but_not_heard_is_missed_and_not_up_is_unknown(self):
        row = reach.states([0], [0, 1, 2], [0, 1, 2, 3])
        self.assertEqual(row, {"heard": 1, "missed": 2, "unknown": 1})

    def test_observers_outside_the_gateway_set_are_ignored(self):
        row = reach.states([7], [7, 8], [7, 8, 9])
        self.assertEqual(row, {"heard": 1, "missed": 1, "unknown": 1})
        row = reach.states([7], [7, 8], [7])
        self.assertEqual(row, {"heard": 1, "missed": 0, "unknown": 0})

    def test_reach_is_heard_over_heard_plus_missed(self):
        total = reach.aggregate([{"heard": 3, "missed": 1, "unknown": 5},
                                 {"heard": 1, "missed": 3, "unknown": 2}])
        self.assertAlmostEqual(total["heard_share"], 0.5)
        self.assertEqual(total["unknown_share"], 7 / 15)

    def test_no_up_gateways_leaves_reach_undefined(self):
        total = reach.aggregate([{"heard": 0, "missed": 0, "unknown": 4}])
        self.assertIsNone(total["heard_share"])


if __name__ == "__main__":
    unittest.main()
