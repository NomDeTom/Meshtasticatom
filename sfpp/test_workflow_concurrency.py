"""The campaign workflows must not serialise per-preset runs of one spec.

Every capacity preset runs the same spec and commit; without the cells in the
concurrency group GitHub keeps one running and one pending and cancels the rest.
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
    def test_the_campaign_matrix_groups_by_cells(self):
        self.assertIn("inputs.cells", _group(".github/workflows/sim_campaigns.yml"))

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
