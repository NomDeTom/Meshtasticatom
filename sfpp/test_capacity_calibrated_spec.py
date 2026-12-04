"""The capacity spec on the calibrated base: D<k> means k x today's density 3."""

import json
import re
import unittest
from pathlib import Path

from . import campaign_runner as CR

ROOT = Path(__file__).resolve().parents[1]
WORLD = "sfpp/worlds/westcoast-mesh-observed-anon/westcoast-mesh-observed-anon-topology.json"


class CalibratedCapacitySpec(unittest.TestCase):
    def setUp(self):
        self.path = ROOT / "sfpp" / "campaigns" / "capacity.json"
        self.data = json.loads(self.path.read_text(encoding="utf-8"))
        self.spec = CR.normalize(CR.load_spec(self.path))

    def test_it_uses_the_calibrated_world_and_loss(self):
        base = self.spec["base"]
        self.assertIn(WORLD, base)
        self.assertIn("--extra-loss", base)
        self.assertEqual(base[base.index("--extra-loss") + 1], "0.15")

    def test_every_density_is_three_times_its_label(self):
        self.assertEqual(len(self.spec["cells"]), 60)
        for name, args in self.spec["cells"].items():
            match = re.search(r"-D([0-9.]+)-(obs|fw)$", name)
            self.assertIsNotNone(match, name)
            density = float(args[args.index("--density") + 1])
            self.assertAlmostEqual(density, 3.0 * float(match.group(1)), msg=name)

    def test_only_observed_cells_disable_congestion_scaling(self):
        for name, args in self.spec["cells"].items():
            if name.endswith("-obs"):
                self.assertIn("--no-congestion-scaling", args, name)
            else:
                self.assertNotIn("--no-congestion-scaling", args, name)


if __name__ == "__main__":
    unittest.main()
