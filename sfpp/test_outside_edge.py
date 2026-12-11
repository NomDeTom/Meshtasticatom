import unittest
from sfpp import outside_edge as O


class Split(unittest.TestCase):
    def test_split_sums_to_the_daily_active_count_and_marks_overlap(self):
        out = O.split_senders(in_world=257, heard=710, no_bit=167, outside=473, daily_active=900)
        self.assertEqual(out["in_world"], 237)
        self.assertEqual(out["heard_but_outside"], 473)
        self.assertEqual(out["never_heard"], 190)
        self.assertEqual(out["overlap_no_bit_outside"], 167)
        self.assertTrue(out["overlap_is_upper_bound"])

    def test_a_measured_intersection_can_be_smaller_than_the_upper_bound(self):
        out = O.split_senders(257, 710, 167, 473, 900, overlap=57)
        self.assertEqual(out["overlap_no_bit_outside"], 57)
        self.assertFalse(out["overlap_is_upper_bound"])
