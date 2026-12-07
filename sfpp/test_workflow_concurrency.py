"""The campaign workflows must not serialise per-preset or repeated dispatches.

A shared group keyed on the cells let one startup-failed run hold the slot and stall every
later dispatch of the same spec and commit. Each dispatch now gets its own `github.run_id`
group, which is stronger than the cell split: per-preset runs and repeated dispatches never
wait on each other, and a stuck run cannot block a new one. The manual sketch workflow still
groups by its campaign cells.
"""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _group(path):
    text = (ROOT / path).read_text(encoding="utf-8")
    match = re.search(r"^concurrency:\n(?:.*\n)*?  group:\s*(.+)$", text, re.MULTILINE)
    if match is None:
        raise AssertionError(f"no concurrency group in {path}")
    return match.group(1).strip()


class WorkflowConcurrency(unittest.TestCase):
    def test_the_campaign_matrix_groups_each_dispatch_alone(self):
        self.assertIn("github.run_id", _group(".github/workflows/sim_campaigns.yml"))

    def test_the_manual_workflow_groups_by_cells(self):
        self.assertIn(
            "inputs.campaign_cells",
            _group(".github/workflows/sim_native_sketch.yml"),
        )

    def test_a_per_preset_group_stays_under_the_length_limit(self):
        cells = " ".join(
            f"SF12-D{d}-{p}" for d in ("1", "1.5", "2", "3", "4") for p in ("fw", "obs")
        )
        group = (
            "sim-native-sketch-sfpp/campaigns/capacity.json-"
            + "a" * 40
            + "-"
            + cells
        )
        self.assertLess(len(group), 256)


if __name__ == "__main__":
    unittest.main()
