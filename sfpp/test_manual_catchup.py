"""The 0-hop manual catch-up switch: off by default, and the on arm serves and is overheard."""

import unittest

from . import bench


def _campaign(*flags):
    return bench._campaign(
        "enum", "SHORT_FAST", 0.6, 1, 60,
        extra=["--mvp", "--position-interval-s", "900", "--telemetry-interval-s", "1800",
               "--traffic-profile", "broadcast-only", "--congestion-scaling",
               "--hop-assign", "centrality", *flags],
    )


class ManualCatchup(unittest.TestCase):
    def test_off_by_default(self):
        c = _campaign()
        try:
            report = c.run()
            self.assertIsNone(report.get("manual_catchup"))
        finally:
            c.close()

    def test_a_zero_hop_request_is_served_and_overheard(self):
        c = _campaign(
            "--manual-catchup-0hop",
            "--manual-catchup-clients", "2",
            "--manual-catchup-at-s", "180",
        )
        try:
            report = c.run()
        finally:
            c.close()
        state = report["manual_catchup"]
        self.assertEqual(state["requests"], 2)
        self.assertGreater(state["served_frames"], 0)
        self.assertGreater(state["served_objects"], 0)
        self.assertGreater(state["neighbours_filed"], 0)
        self.assertGreater(state["holes_closed"], 0)
        self.assertGreater(state["airtime_s"], 0)


if __name__ == "__main__":
    unittest.main()
