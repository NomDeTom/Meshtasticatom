"""Synthetic fixtures for the mechanical D18 threshold analysis."""

import json
import tempfile
import unittest
from pathlib import Path

from . import analyse_d18 as A

AIRTIME = {"global": 1000, "local": 1200, "content": 1500, "time": 2000}
SHARE = {"global": 1.0, "local": 0.80, "content": 0.97, "time": 0.97}


def _mode(tag):
    for mode in A.MODES:
        if f"-{mode}-" in tag:
            return mode
    return "global"


def _write(directory, mutate=None):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    for scenario, tag in A.expected_cells():
        for seed in A.SEEDS:
            mode = _mode(tag)
            row = {
                "scenario": scenario,
                "arm": "enum",
                "preset": "SHORT_FAST",
                "seed": seed,
                "hours": 12.0 if scenario == "T2" else 2.0,
                "cell": f"{scenario}__enum__SHORT_FAST__s{seed:02d}__{tag}",
                "coordination": "leaderless",
                "sr_bytes": AIRTIME[mode],
                "bucket_convergence": {"bucket_summary_agree_share": SHARE[mode]},
                "bucket_fill": {"archives": [{"closed": 0}]},
            }
            if scenario == "T2":
                row["catchup_s"] = 1000.0
                row["m13_by_node"] = {"1": 1.0}
                row["roles"] = {"targets": [1]}
            else:
                row["audit_mismatches"] = 0
            if tag == "d18-content-broadcast":
                row["sr_bytes"] = 1800
            if tag == "d18-content-scratchoff":
                row["sr_bytes"] = 1700
            if mutate:
                row = mutate(scenario, tag, seed, row)
            text = json.dumps(row, sort_keys=True)
            (directory / f"{row['cell']}.json").write_text(text, encoding="utf-8")


class Thresholds(unittest.TestCase):
    def test_the_pre_registered_thresholds_are_mechanical(self):
        with tempfile.TemporaryDirectory() as tmp:
            _write(tmp)
            report = A.analyse(tmp)
        self.assertTrue(report["thresholds"]["1"]["pass"])
        self.assertFalse(report["thresholds"]["2"]["pass"])
        self.assertTrue(report["thresholds"]["3"]["pass"])
        self.assertTrue(report["thresholds"]["5"]["pass"])
        self.assertTrue(report["thresholds"]["6"]["pass"])
        self.assertNotIn("local", report["thresholds"]["4"]["passing"])
        self.assertIn("global", report["thresholds"]["4"]["passing"])
        self.assertIn("content", report["thresholds"]["4"]["passing"])

    def test_a_stalled_target_fails_threshold_one(self):
        def stall(scenario, tag, seed, row):
            if scenario == "T2" and tag == "d18-local-clean" and seed in (1, 2, 3):
                row["catchup_s"] = None
            return row

        with tempfile.TemporaryDirectory() as tmp:
            _write(tmp, stall)
            report = A.analyse(tmp)
        self.assertFalse(report["thresholds"]["1"]["pass"])
        self.assertIn("T2:d18-local-clean", report["thresholds"]["1"]["failed"])

    def test_a_missing_cell_fails_threshold_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            _write(tmp)
            path = Path(tmp) / (
                "T2__enum__SHORT_FAST__s02__d18-time-line.json"
            )
            path.unlink()
            report = A.analyse(tmp)
        self.assertFalse(report["thresholds"]["1"]["pass"])
        self.assertIn("T2:d18-time-line", report["thresholds"]["1"]["failed"])

    def test_the_report_names_the_failed_threshold(self):
        with tempfile.TemporaryDirectory() as tmp:
            _write(tmp)
            text = A.format_report(A.analyse(tmp))
        self.assertIn("threshold 2 local summary: FAIL", text)
        self.assertIn("threshold 1 convergence: PASS", text)


if __name__ == "__main__":
    unittest.main()
