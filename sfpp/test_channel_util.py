"""Channel utilisation is the union of busy intervals; typed entries are a breakdown, not extra."""

import unittest

from . import mesh as M


class ChannelUtil(unittest.TestCase):
    def test_overlapping_frames_count_once(self):
        ch = M.RadioChannel()
        ch.sense_busy(0.0, 100.0)
        ch.sense_busy(50.0, 150.0)
        self.assertEqual(sum(ch.util_ring), 150.0)

    def test_own_tx_interval_is_in_the_union(self):
        # _deliver charges the transmitter's own interval through sense_busy (mesh.py:4221).
        ch = M.RadioChannel()
        ch.sense_busy(0.0, 100.0)
        self.assertEqual(sum(ch.util_ring), 100.0)

    def test_own_tx_is_not_counted_twice(self):
        ch = M.RadioChannel()
        ch.log_tx_airtime(100.0, 100.0)
        ch.sense_busy(100.0, 200.0)
        self.assertEqual(sum(ch.util_ring), 100.0)

    def test_rx_all_is_not_counted_twice(self):
        ch = M.RadioChannel()
        ch.sense_busy(0.0, 100.0)
        ch.log_airtime(100.0, 100.0, kind="rx_all")
        self.assertEqual(sum(ch.util_ring), 100.0)


if __name__ == "__main__":
    unittest.main()
