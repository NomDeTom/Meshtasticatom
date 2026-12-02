"""The runner's progress line carries wall time and rate, not just sim position."""

import time
import unittest

from . import campaign as C


class ProgressLine(unittest.TestCase):
    def test_wall_clock_and_rate(self):
        start = 1_000_000.0
        now = start + 20.0
        line = C.progress_line(1_164.0, 86_400.0, start, now)
        self.assertIn("progress sim_s=1164 of 86400", line)
        self.assertIn("wall=" + time.strftime("%H:%M:%S", time.localtime(now)), line)
        self.assertIn("rate=58.2", line)

    def test_zero_rate_at_the_start(self):
        start = 1_000_000.0
        line = C.progress_line(0, 86_400.0, start, start)
        self.assertIn("rate=0.0", line)


if __name__ == "__main__":
    unittest.main()
