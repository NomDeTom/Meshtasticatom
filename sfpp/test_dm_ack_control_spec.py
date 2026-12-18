"""DM/ACK control spec extends the load base with generated want-ack DMs."""

import json
import random
import types
import unittest
from pathlib import Path

from . import campaign
from . import mesh as M
from . import traffic as T

ROOT = Path(__file__).resolve().parent
SPEC = ROOT / "campaigns" / "v43m-load-dm-ack-control.json"
LOAD = ROOT / "campaigns" / "v43m-load-base.json"


class DmAckControlSpec(unittest.TestCase):
    def _spec(self):
        return json.loads(SPEC.read_text())

    def test_spec_is_the_load_base_plus_generated_dms(self):
        spec = self._spec()
        base = json.loads(LOAD.read_text())
        self.assertEqual(spec["schema"], "sfpp-campaign-spec-v1")
        self.assertEqual(spec["tool"], "campaign")
        self.assertEqual(spec["seeds"], base["seeds"])
        self.assertEqual(spec["cells"], base["cells"])
        self.assertEqual(spec["arms"], base["arms"])
        self.assertNotIn("commit", spec)
        for flag in ("--hours", "--preset", "--text-per-hour", "--rx-busy-mode"):
            self.assertEqual(
                spec["base"][spec["base"].index(flag) + 1],
                base["base"][base["base"].index(flag) + 1],
                flag,
            )
        self.assertIn("--dm-per-hour", spec["base"])
        self.assertGreater(float(spec["base"][spec["base"].index("--dm-per-hour") + 1]), 0.0)

    def test_every_arm_parses_with_dm_rate_and_keeps_load_base_inputs(self):
        spec = self._spec()
        parser = campaign.build_parser()
        for cell, cflags in spec["cells"].items():
            for arm, aflags in spec["arms"].items():
                opts = parser.parse_args(spec["base"] + cflags + aflags)
                self.assertGreater(opts.dm_per_hour, 0.0, (cell, arm))
                self.assertEqual(opts.rx_busy_mode, "firmware-split", (cell, arm))
                self.assertEqual(opts.rx_crc_share, 1.0, (cell, arm))
                self.assertEqual(opts.protocol, "none", (cell, arm))

    def test_generated_dm_emits_want_ack(self):
        conf = M.make_config(preset="MEDIUM_FAST", region="US")
        mesh = M.build(
            conf, 3, 3000.0, random.Random(1), min_dist=10.0,
            fixed_links={(0, 1): 20.0, (1, 0): 20.0},
        )
        mesh.nodes[0].role = M.CLIENT
        mesh.nodes[1].role = M.CLIENT
        mesh.nodes[0].originates_dm = True
        mesh.nodes[1].originates_dm = True
        mesh.nodes[0].cold_keys.add(1)
        mesh.nodes[2].role = M.ROUTER
        captured = {}
        def fake_originate(node, portnum, length, **kwargs):
            captured.update(kwargs)
            return types.SimpleNamespace(id=99)
        mesh.originate = fake_originate
        dm = T.Class("dm", T.TEXT_MESSAGE_APP, 0.1, 53, 20, 0.4,
                     directed=True, congestion_scaled=False)
        gen = T.Generator(mesh, random.Random(1), b"x" * 32, mix=(dm,))
        gen.dm_targets = [1]
        gen.dm_pool = [0]
        gen._emit_directed(0, dm, 40, False)
        self.assertTrue(captured.get("want_ack"))
        self.assertTrue(captured.get("pki"))


if __name__ == "__main__":
    unittest.main()
