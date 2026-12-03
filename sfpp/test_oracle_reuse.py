"""The oracle is rebuilt only when its compiled sources change."""

import os
import tempfile
import unittest
from pathlib import Path

from . import check_oracle as C


class Freshness(unittest.TestCase):
    def test_a_matching_stamp_is_current_and_a_changed_source_is_not(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "oracle"
            dest.write_bytes(b"fake")
            dest.chmod(0o755)
            fingerprint = C.source_fingerprint(None)
            Path(C.stamp_path(dest)).write_text(fingerprint + "\n", encoding="utf-8")
            self.assertTrue(C.oracle_is_current(None, dest))
            Path(C.stamp_path(dest)).write_text("stale\n", encoding="utf-8")
            self.assertFalse(C.oracle_is_current(None, dest))

    def test_a_missing_stamp_or_binary_is_not_current(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "oracle"
            self.assertFalse(C.oracle_is_current(None, dest))
            dest.write_bytes(b"fake")
            dest.chmod(0o755)
            self.assertFalse(C.oracle_is_current(None, dest))
