"""The local/Actions equivalence comparator names a real difference and ignores bookkeeping."""

import json
import tempfile
import unittest
from pathlib import Path

from . import sim_compare as C


def _row(**extra):
    row = {
        "sim_version": "1",
        "scenario": "T2",
        "arm": "enum",
        "seed": 1,
        "cell": "standard__s01",
        "baseline": False,
        "scorecard": {"session_catchup": [{"tau_90_s": 12.5}]},
        "sfpp": {"frames_sent": 7},
        "wall_seconds": 1.0,
        "host": "here",
        "stamp": {"commit": "aaa", "at_utc": "now"},
        "inputs": {"world": {"path": "/x", "sha256": "a"}},
    }
    row.update(extra)
    return row


class Compare(unittest.TestCase):
    def _write(self, root, name, row):
        path = Path(root) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(row), encoding="utf-8")

    def test_a_measurement_difference_is_reported(self):
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            self._write(a, "on/standard__s01.json", _row())
            self._write(b, "on/standard__s01.json", _row(sfpp={"frames_sent": 8}))
            differences, _ = C.compare(a, b)
            self.assertEqual(len(differences), 1)
            self.assertIn("frames_sent", differences[0][0])

    def test_wall_time_host_and_paths_are_ignored(self):
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            one = _row(transport="aaa")
            two = _row(
                transport="bbb",
                wall_seconds=99.0,
                cpu_s=12.0,
                host="other",
                stamp={"commit": "bbb", "at_utc": "later"},
                inputs={"world": {"path": "/elsewhere", "sha256": "b"}},
            )
            self._write(a, "on/standard__s01.json", one)
            self._write(b, "on/standard__s01.json", two)
            differences, _ = C.compare(a, b)
            self.assertEqual(differences, [])

    def test_old_and_new_cell_names_pair_by_run_identity(self):
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            old = _row(cell="T2__enum__NARROW_SLOW__standard__s01__fixed")
            self._write(a, "fixed/T2__enum__NARROW_SLOW__standard__s01__fixed.json", old)
            self._write(b, "fixed/standard__s01.json", _row())
            differences, notes = C.compare(a, b)
            self.assertEqual(differences, [])
            self.assertTrue(notes)

    def test_a_campaign_report_baseline_block_does_not_break_pairing(self):
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            report = _row(baseline={"text_on_air_mean": 0.5})
            self._write(a, "fixed/standard__s01.json", report)
            self._write(b, "fixed/standard__s01.json", report)
            differences, _ = C.compare(a, b)
            self.assertEqual(differences, [])

    def test_an_absent_and_an_empty_drop_class_are_the_same_run(self):
        # The option landed after older runs; absent and [] both mean nothing was dropped.
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            self._write(a, "on/standard__s01.json", _row(opts={"archive_class": [], "drop_class": []}))
            self._write(b, "on/standard__s01.json", _row(opts={"archive_class": []}))
            differences, _ = C.compare(a, b)
            self.assertEqual(differences, [])

    def test_a_real_drop_class_difference_is_reported(self):
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            self._write(a, "on/standard__s01.json", _row(opts={"drop_class": []}))
            self._write(b, "on/standard__s01.json", _row(opts={"drop_class": ["position"]}))
            differences, _ = C.compare(a, b)
            self.assertEqual(len(differences), 1)
            self.assertIn("drop_class", differences[0][0])

    def test_an_absent_and_a_zero_dcr_counter_are_the_same_run(self):
        # The counter landed after older runs and is zero when DCR never changes a CR.
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            self._write(a, "on/standard__s01.json", _row(traffic={"dcr_changed": 0}))
            self._write(b, "on/standard__s01.json", _row(traffic={}))
            differences, _ = C.compare(a, b)
            self.assertEqual(differences, [])

    def test_a_nonzero_dcr_counter_is_reported(self):
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            self._write(a, "on/standard__s01.json", _row(traffic={"dcr_changed": 0}))
            self._write(b, "on/standard__s01.json", _row(traffic={"dcr_changed": 3}))
            differences, _ = C.compare(a, b)
            self.assertEqual(len(differences), 1)
            self.assertIn("dcr_changed", differences[0][0])

    def test_an_absent_drop_class_still_flags_a_real_drop_list(self):
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            self._write(a, "on/standard__s01.json", _row(opts={}))
            self._write(b, "on/standard__s01.json", _row(opts={"drop_class": ["position"]}))
            differences, _ = C.compare(a, b)
            self.assertEqual(len(differences), 1)
            self.assertIn("drop_class", differences[0][0])

    def test_an_absent_dcr_counter_still_flags_a_nonzero_one(self):
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            self._write(a, "on/standard__s01.json", _row(traffic={}))
            self._write(b, "on/standard__s01.json", _row(traffic={"dcr_changed": 3}))
            differences, _ = C.compare(a, b)
            self.assertEqual(len(differences), 1)
            self.assertIn("dcr_changed", differences[0][0])

    def test_absent_snr_loss_defaults_match(self):
        # The SNR-loss option arrived after older runs; off is 0 and the width default is 3.
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            self._write(a, "on/standard__s01.json", _row(opts={"snr_loss_max": 0.0, "snr_loss_width_db": 3.0}))
            self._write(b, "on/standard__s01.json", _row(opts={}))
            differences, _ = C.compare(a, b)
            self.assertEqual(differences, [])

    def test_a_real_snr_loss_value_is_reported(self):
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            self._write(a, "on/standard__s01.json", _row(opts={"snr_loss_max": 0.0}))
            self._write(b, "on/standard__s01.json", _row(opts={"snr_loss_max": 0.2}))
            differences, _ = C.compare(a, b)
            self.assertEqual(len(differences), 1)
            self.assertIn("snr_loss_max", differences[0][0])
