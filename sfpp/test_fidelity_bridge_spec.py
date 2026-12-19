"""The fidelity bridge reruns two invisible-dial arms unchanged.

Its documents are compared with run 50301922691, so every argument the two arms, the cells,
the base and the seeds pass must equal the invisible-dial spec's own.
"""

import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent / "campaigns"


class FidelityBridgeSpec(unittest.TestCase):
    def test_bridge_arms_match_the_invisible_dial(self):
        bridge = json.loads((ROOT / "v44m-fidelity-bridge.json").read_text())
        dial = json.loads((ROOT / "v44m-invisible-dial.json").read_text())
        self.assertEqual(sorted(bridge["arms"]), ["packet-m150-s100", "presence-m200-s100"])
        for arm, args in bridge["arms"].items():
            self.assertEqual(args, dial["arms"][arm])
        for key in ("base", "cells", "seeds", "tool", "world", "schedule"):
            self.assertEqual(bridge[key], dial[key])

    def test_bridge_has_twenty_jobs(self):
        bridge = json.loads((ROOT / "v44m-fidelity-bridge.json").read_text())
        self.assertEqual(len(bridge["arms"]) * len(bridge["cells"]) * len(bridge["seeds"]), 20)


class DefaultsPairedSpec(unittest.TestCase):
    def test_differs_from_the_bridge_only_in_length_defaults(self):
        paired = json.loads((ROOT / "v44m-defaults-paired.json").read_text())
        bridge = json.loads((ROOT / "v44m-fidelity-bridge.json").read_text())
        swap = json.dumps(bridge).replace('"--length-defaults", "legacy"', '"--length-defaults", "capture"')
        expected = json.loads(swap)
        for key in ("arms", "base", "cells", "seeds", "tool", "world", "schedule"):
            self.assertEqual(paired[key], expected[key])
        self.assertIn('"--length-defaults", "capture"', json.dumps(paired))


if __name__ == "__main__":
    unittest.main()
