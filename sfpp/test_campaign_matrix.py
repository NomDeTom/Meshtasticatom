"""The Actions campaign collator: a failed job, missing artifact or refused verdict is named."""

import importlib.util
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _load():
    path = ROOT / ".github" / "scripts" / "campaign_matrix.py"
    spec = importlib.util.spec_from_file_location("campaign_matrix", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Problems(unittest.TestCase):
    def test_a_failed_job_names_its_cell_and_arm(self):
        summary = {
            "failures": [
                {
                    "job": {"kind": "on", "cell": "busy", "arm": "on", "seed": 3},
                    "status": 2,
                    "reason": "process exited 2",
                }
            ],
            "decision": [],
        }
        problems = _load()._problems(summary)
        self.assertEqual(len(problems), 1)
        self.assertIn("busy", problems[0])
        self.assertIn("on", problems[0])
        self.assertIn("seed 3", problems[0])

    def test_a_refused_verdict_names_the_missing_metric(self):
        summary = {
            "failures": [],
            "decision": [
                {"cell": "busy", "decision": None, "reason": "no verdict: missing on.m13_tau90_s"}
            ],
        }
        problems = _load()._problems(summary)
        self.assertEqual(len(problems), 1)
        self.assertIn("busy", problems[0])
        self.assertIn("m13_tau90_s", problems[0])

    def test_a_complete_campaign_has_no_problems(self):
        summary = {
            "failures": [],
            "decision": [{"cell": "busy", "decision": "on", "reason": None}],
        }
        self.assertEqual(_load()._problems(summary), [])
