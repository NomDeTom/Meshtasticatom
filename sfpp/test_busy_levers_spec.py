"""The busy-lever and realistic-world drop-test specs load, plan and carry the right arms."""

import json
import tempfile
import unittest
from pathlib import Path

from . import campaign_runner as CR

ROOT = Path(__file__).resolve().parents[1]
WORLD = "sfpp/worlds/westcoast-mesh-observed-anon/westcoast-mesh-observed-anon-topology.json"


class BusyLeverSpecs(unittest.TestCase):
    def _spec(self, name):
        return CR.normalize(CR.load_spec(ROOT / "sfpp" / "campaigns" / f"{name}.json"))

    def _jobs(self, spec):
        with tempfile.TemporaryDirectory() as tmp:
            return CR.plan(spec, Path(tmp), "HEAD", [])

    def test_busy_levers(self):
        spec = self._spec("busy-levers")
        self.assertEqual(spec["tool"], "campaign")
        self.assertIn(WORLD, spec["base"])
        self.assertIn("degree:0.10", spec["base"])
        self.assertNotIn("--mvp", spec["base"])
        self.assertIn("--no-congestion-scaling", spec["base"])
        self.assertIn("0.15", spec["base"])
        self.assertEqual(sorted(spec["cells"]), ["MF-D1.5", "MF-D3"])
        self.assertEqual(len(spec["arms"]), 9)
        for arm in (
            "observed-nosfpp", "position-uniform-1h", "position-off", "telemetry-off",
            "nodeinfo-off", "hop-limit-2", "router-share-05", "router-share-28",
            "faster-preset",
        ):
            self.assertIn(arm, spec["arms"])
        self.assertIn("--no-hop-spread", spec["arms"]["hop-limit-2"])
        self.assertEqual(len(self._jobs(spec)), 180)

    def test_the_busy_lever_cells_carry_the_two_densities(self):
        world = json.loads((ROOT / "sfpp" / "campaigns" / "busy-levers.json").read_text())
        densities = {}
        for cell, args in world["cells"].items():
            densities[cell] = args[args.index("--density") + 1]
        self.assertEqual(densities, {"MF-D3": "3", "MF-D1.5": "1.5"})
        self.assertIn("--position-interval-s", world["base"])
        self.assertIn("11170", world["base"])

    def test_drop_test_on_the_realistic_world(self):
        spec = self._spec("drop-test-westcoast-mesh")
        self.assertEqual(spec["tool"], "campaign")
        self.assertIn(WORLD, spec["base"])
        self.assertIn("degree:0.10", spec["base"])
        self.assertIn("--no-congestion-scaling", spec["base"])
        self.assertIn("0.15", spec["base"])
        self.assertIn("11170", spec["base"])
        self.assertIn("30770", spec["base"])
        self.assertEqual(sorted(spec["cells"]), ["density-3", "density-6"])
        self.assertEqual(len(spec["arms"]), 8)
        for arm in (
            "all-sfpp", "all-nosfpp", "no-position-sfpp", "no-position-nosfpp",
            "no-telemetry-sfpp", "no-telemetry-nosfpp", "neither-sfpp", "neither-nosfpp",
        ):
            self.assertIn(arm, spec["arms"])
        self.assertEqual(len(self._jobs(spec)), 160)


if __name__ == "__main__":
    unittest.main()
