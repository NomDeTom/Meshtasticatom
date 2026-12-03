"""The switch-check: firing, UNPROVEN, and the previous-merge comparison."""

import json
import tempfile
import unittest
from pathlib import Path

from . import switch_check as SC


def _row(delivery=0.5, counter=3, transport=None):
    row = {
        "sim_version": "1",
        "scenario": "T2",
        "sfpp_enabled": True,
        "report_baseline": {"text_on_air_mean": delivery, "text_reception_mean": 0.6},
        "traffic": {},
        "scorecard": {"airtime": {"per_node": {"sfpp_s": [10.0]}}, "session_catchup": []},
        "sfpp": {},
    }
    if counter is not None:
        row["sfpp"]["overheard_recheck"] = counter
    if transport is not None:
        row["provide_transport"] = transport
    return row


def _write(root, arm, row):
    directory = Path(root) / arm
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "check__s01.json").write_text(json.dumps(row), encoding="utf-8")


class Check(unittest.TestCase):
    def test_a_zero_counter_is_a_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(root / "runs", "baseline", _row(counter=None))
            _write(root / "runs", "overheard-recheck", _row(counter=0))
            failures, lines = SC.check(bench=root / "runs", out=root / "out")
            self.assertTrue(failures)
            self.assertIn("overheard-recheck", failures[0])

    def test_a_missing_counter_is_unproven_not_passed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(root / "runs", "baseline", _row(counter=None))
            _write(root / "runs", "channel-num", _row(counter=None, delivery=0.55))
            failures, _lines = SC.check(bench=root / "runs", out=root / "out")
            self.assertEqual(failures, [])
            text = (root / "out" / "switch-check.md").read_text()
            self.assertIn("UNPROVEN", text)

    def test_an_unexpected_change_is_a_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(root / "previous", "baseline", _row(counter=None))
            _write(root / "previous", "overheard-recheck", _row(delivery=0.5))
            _write(root / "runs", "baseline", _row(counter=None))
            _write(root / "runs", "overheard-recheck", _row(delivery=0.6))
            failures, _lines = SC.check(
                bench=root / "runs", previous_bench=root / "previous", out=root / "out"
            )
            self.assertTrue(any("did not declare" in failure for failure in failures))

    def test_an_expected_change_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(root / "previous", "baseline", _row(counter=None))
            _write(root / "previous", "overheard-recheck", _row(delivery=0.5))
            _write(root / "runs", "baseline", _row(counter=None))
            _write(root / "runs", "overheard-recheck", _row(delivery=0.6))
            failures, _lines = SC.check(
                bench=root / "runs",
                previous_bench=root / "previous",
                expect={"overheard-recheck"},
                out=root / "out",
            )
            self.assertEqual(failures, [])

    def test_the_table_is_written(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(root / "runs", "baseline", _row(counter=None))
            _write(root / "runs", "overheard-recheck", _row())
            SC.check(bench=root / "runs", out=root / "out")
            self.assertTrue((root / "out" / "switch-check.md").is_file())
            self.assertTrue((root / "out" / "switch-check.tsv").is_file())


    def test_a_refused_switch_is_listed_not_failed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(root / "runs", "baseline", _row(counter=None))
            _write(root / "runs", "overheard-recheck", _row())
            failures, _lines = SC.check(
                campaign=root / "runs",
                refused={"interference-level": "not modelled on this path"},
                out=root / "out",
            )
            self.assertEqual(failures, [])
            self.assertIn("refused", (root / "out" / "switch-check.md").read_text())
