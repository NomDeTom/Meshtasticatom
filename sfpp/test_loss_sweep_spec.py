"""The finer per-reception loss sweep on the calibrated westcoast-mesh world."""

import tempfile
import unittest
from pathlib import Path

from . import campaign_runner as CR

ROOT = Path(__file__).resolve().parents[1]
WORLD = "sfpp/worlds/westcoast-mesh-observed-anon/westcoast-mesh-observed-anon-topology.json"
LOSSES = ("0.10", "0.125", "0.15", "0.175", "0.20", "0.225", "0.25")


class LossSweepSpec(unittest.TestCase):
    def _spec(self):
        return CR.normalize(
            CR.load_spec(ROOT / "sfpp" / "campaigns" / "calibration-loss-sweep.json")
        )

    def test_the_base_is_the_calibrated_observed_profile(self):
        spec = self._spec()
        base = spec["base"]
        self.assertIn(WORLD, base)
        self.assertIn("degree:0.10", base)
        self.assertIn("--no-congestion-scaling", base)
        self.assertEqual(base[base.index("--density") + 1], "3")
        self.assertIn("11170", base)
        self.assertIn("30770", base)
        self.assertNotIn("--mvp", base)
        self.assertEqual(sorted(spec["arms"]), ["observed-nosfpp", "observed-sfpp"])

    def test_seven_loss_cells_seventy_jobs(self):
        spec = self._spec()
        self.assertEqual(len(spec["cells"]), 7)
        for value in LOSSES:
            cell = spec["cells"][f"loss-{value}"]
            self.assertEqual(cell[cell.index("--extra-loss") + 1], value)
            self.assertEqual(cell[cell.index("--preset") + 1], "MEDIUM_FAST")
        with tempfile.TemporaryDirectory() as tmp:
            jobs = CR.plan(spec, Path(tmp), "HEAD", [])
        self.assertEqual(len(jobs), 140)


if __name__ == "__main__":
    unittest.main()
