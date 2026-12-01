"""Refactor step 9 removed the firmware's bucket and direct-message paths; the sim marks its own."""

import unittest

from . import bench
from .campaign import LEGACY_ONLY_PATHS


class LegacyOnlyPaths(unittest.TestCase):
    def test_the_preset_report_names_every_legacy_only_path(self):
        c = bench._campaign(
            "enum", "SHORT_FAST", 0.1, 1, 60, extra=["--mvp"]
        )
        try:
            report = c._mvp_report()
            self.assertEqual(report["legacy_only_paths"], list(LEGACY_ONLY_PATHS))
            self.assertIn("archive_dms", report["legacy_only_paths"])
            self.assertIn("dm_sent", report["legacy_only_paths"])
        finally:
            c.close()

    def test_a_run_without_the_preset_has_no_preset_report(self):
        c = bench._campaign("enum", "SHORT_FAST", 0.1, 1, 60)
        try:
            self.assertIsNone(c._mvp_report())
        finally:
            c.close()


if __name__ == "__main__":
    unittest.main()
