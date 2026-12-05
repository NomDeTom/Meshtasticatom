"""The load/loss calibration sweep: seven cells over the observed westcoast-mesh profile."""

import tempfile
import unittest
from pathlib import Path

from . import campaign_runner as CR

ROOT = Path(__file__).resolve().parents[1]
WORLD = "sfpp/worlds/westcoast-mesh-observed-anon/westcoast-mesh-observed-anon-topology.json"


class CalibrationLoadSpec(unittest.TestCase):
    def _spec(self):
        return CR.normalize(
            CR.load_spec(ROOT / "sfpp" / "campaigns" / "capacity-calibration-load.json")
        )

    def _jobs(self, spec):
        with tempfile.TemporaryDirectory() as tmp:
            return CR.plan(spec, Path(tmp), "HEAD", [])

    def test_it_is_the_observed_profile_without_congestion_scaling(self):
        spec = self._spec()
        self.assertIn(WORLD, spec["base"])
        self.assertIn("--no-congestion-scaling", spec["base"])
        self.assertIn("degree:0.10", spec["base"])
        self.assertIn("--observed-per-role-rates", spec["base"])
        self.assertNotIn("--mvp", spec["base"])

    def test_cells_walk_the_load_and_loss_axes(self):
        spec = self._spec()
        cells = spec["cells"]
        self.assertEqual(
            sorted(cells),
            ["D1-e0", "D2-e0", "D2-e15", "D3-e0", "D3-e15", "D4-e0", "D4-e15"],
        )
        for name, args in cells.items():
            self.assertEqual(args[args.index("--preset") + 1], "MEDIUM_FAST")
            density = args[args.index("--density") + 1]
            self.assertEqual(density, name[1])
            if name.endswith("e15"):
                self.assertEqual(args[args.index("--extra-loss") + 1], "0.15")
            else:
                self.assertNotIn("--extra-loss", args)
        self.assertEqual(len(spec["arms"]), 1)
        self.assertEqual(len(self._jobs(spec)), 70)


if __name__ == "__main__":
    unittest.main()
