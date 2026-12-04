"""The campaign report carries the archive-side hearing figures the calibration compares."""

import unittest
from pathlib import Path

from . import bench

WORLD = (
    Path(__file__).resolve().parents[1]
    / "sfpp/worlds/uk-mesh-region-observed-anon/uk-mesh-region-observed-anon-topology.json"
)


class ArchiveHearing(unittest.TestCase):
    def test_a_broadcast_class_reports_what_the_archives_heard(self):
        campaign = bench._campaign(
            "enum",
            "NARROW_SLOW",
            0.2,
            1,
            60,
            extra=["--mvp", "--position-interval-s", "600"],
            topology_file=str(WORLD),
        )
        try:
            report = campaign.run()
        finally:
            campaign.close()
        position = report["by_class"]["position"]
        for key in (
            "archive_heard_share",
            "archive_receivers_per_packet",
            "archive_hops",
            "archive_hop_counts",
            "archive_snr",
        ):
            self.assertIn(key, position)
        self.assertGreater(position["archive_heard_share"], 0.0)
        self.assertLessEqual(position["archive_heard_share"], 1.0)
        self.assertGreater(position["archive_receivers_per_packet"]["p90"], 0)
        self.assertGreater(sum(position["archive_hop_counts"].values()), 0)
        self.assertIsNotNone(position["archive_snr"]["median"])


if __name__ == "__main__":
    unittest.main()
