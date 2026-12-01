"""Tests for the D1 runner's claims, result validation and duplicate check."""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from . import runner


def _row(**extra):
    row = {
        "scenario": "T2",
        "arm": "enum",
        "preset": "SHORT_FAST",
        "seed": 1,
        "hours": 2.0,
        "sim_version": "1.41.0",
        "baseline": False,
        "sfpp": {"enum_requests": 2, "provides": 3},
        "sr_bytes": 300,
        "catchup_s": 100.0,
    }
    row.update(extra)
    return row


class Claims(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.lock = self.dir / "cell.lock"
        self.out = self.dir / "cell.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_a_live_claim_is_not_stolen(self):
        self.assertTrue(runner.claim(self.lock, self.out, "a", 60))
        self.assertFalse(runner.claim(self.lock, self.out, "b", 60))

    def test_release_is_ownership_aware(self):
        self.assertTrue(runner.claim(self.lock, self.out, "a", 60))
        runner.release(self.lock, "b")
        self.assertTrue(self.lock.is_dir())
        runner.release(self.lock, "a")
        self.assertFalse(self.lock.exists())

    def test_a_stale_claim_is_taken_over(self):
        self.assertTrue(runner.claim(self.lock, self.out, "a", 1))
        old = os.path.getmtime(self.lock) - 10
        os.utime(self.lock, (old, old))
        self.assertTrue(runner.claim(self.lock, self.out, "b", 1))
        self.assertEqual((self.lock / runner.OWNER).read_text().strip(), "b")
        runner.release(self.lock, "a")
        self.assertTrue(self.lock.is_dir())

    def test_a_live_owner_is_never_stolen_even_when_old(self):
        self.assertTrue(runner.claim(self.lock, self.out, str(os.getpid()), 1))
        old = os.path.getmtime(self.lock) - 10
        os.utime(self.lock, (old, old))
        self.assertFalse(runner.claim(self.lock, self.out, "other", 1))

    def test_two_processes_take_a_stale_claim_exactly_once(self):
        self.assertTrue(runner.claim(self.lock, self.out, "first", 1))
        old = os.path.getmtime(self.lock) - 10
        os.utime(self.lock, (old, old))
        root = str(Path(__file__).resolve().parents[1])
        code = (
            "import sys; from sfpp import runner; "
            "sys.exit(0 if runner.claim(sys.argv[1], sys.argv[2], sys.argv[3], 1) else 1)"
        )
        procs = [
            subprocess.Popen(
                [sys.executable, "-c", code, str(self.lock), str(self.out), f"p{i}"],
                cwd=root,
            )
            for i in range(2)
        ]
        codes = sorted(proc.wait() for proc in procs)
        self.assertEqual(codes, [0, 1])

    def test_a_result_beats_a_claim(self):
        self.out.write_text("{}", encoding="utf-8")
        self.assertFalse(runner.claim(self.lock, self.out, "a", 60))


class Results(unittest.TestCase):
    def test_a_truncated_result_is_invalid(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "x.json"
            path.write_text('{"scenario": "T2"', encoding="utf-8")
            self.assertFalse(runner.result_is_valid(path)[0])
            path.write_text(json.dumps({"scenario": "T2"}), encoding="utf-8")
            self.assertFalse(runner.result_is_valid(path)[0])
            path.write_text(json.dumps(_row()), encoding="utf-8")
            self.assertTrue(runner.result_is_valid(path)[0])


class Duplicates(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _write(self, name, row, cell=None):
        path = self.dir / f"{name}.json"
        row = dict(row)
        row["cell"] = name if cell is None else cell
        path.write_text(json.dumps(row), encoding="utf-8")

    def test_two_different_names_with_the_same_outcome_are_a_duplicate(self):
        self._write("base", _row())
        self._write("variant", _row(advert_rotation="8f"))
        groups = runner.duplicate_outcomes(self.dir)
        self.assertEqual(len(groups), 1)
        self.assertEqual({name for name, _ in groups[0]}, {"base", "variant"})

    def test_a_stamp_taken_at_a_different_time_is_the_same_outcome(self):
        self._write("base", _row(stamp_start={"commit": "c", "at_utc": "2026-12-01T00:00:00+00:00"}))
        self._write("variant", _row(stamp_start={"commit": "c", "at_utc": "2026-12-01T00:00:05+00:00"}))
        groups = runner.duplicate_outcomes(self.dir)
        self.assertEqual(len(groups), 1)
        self.assertEqual({name for name, _ in groups[0]}, {"base", "variant"})

    def test_different_outcomes_are_not_a_duplicate(self):
        self._write("base", _row())
        self._write("variant", _row(sr_bytes=999))
        self.assertEqual(runner.duplicate_outcomes(self.dir), [])

    def test_a_different_arm_with_the_same_outcome_is_not_a_duplicate(self):
        self._write("base", _row())
        self._write("other", _row(arm="sketch"))
        self.assertEqual(runner.duplicate_outcomes(self.dir), [])

    def test_an_inert_short_or_off_cell_is_ignored(self):
        self._write("base", _row())
        self._write("short", _row(hours=0.1))
        self._write("off", _row(baseline=True))
        self._write("inert", _row(sfpp={}, catchup_s=None, sr_bytes=12))
        self.assertEqual(runner.duplicate_outcomes(self.dir), [])

    def test_two_files_for_one_cell_are_a_duplicate_file(self):
        self._write("base", _row())
        self._write("copy", _row(), cell="base")
        self.assertEqual(runner.duplicate_outcomes(self.dir), [])
        self.assertEqual(len(runner.duplicate_files(self.dir)), 1)


if __name__ == "__main__":
    unittest.main()
