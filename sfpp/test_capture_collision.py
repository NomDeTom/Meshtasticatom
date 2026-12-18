"""The capture-aware collision model as an opt-in arm.

Off, the SF++ mesh uses the consistent receiver lock by default (legacy was the old rule). On, an
overlap is decided by the fuller lib.phy model: capture above the threshold, the preamble lock
window, and the tolerated payload tail.
"""

import random
import unittest

from . import bench
from . import mesh as M


def _mesh():
    conf = M.make_config()
    return M.build(conf, 8, 3000.0, random.Random(5), hop_limit=3, profile="2.8")


def _pair(mesh):
    # Equal power, the later frame overlapping only the last 50 ms of the earlier one's payload.
    tx = M.Transmission(M.Packet(1, 0, 1, 40), 0, 0.0, 1000.0, M.CLIENT)
    other = M.Transmission(M.Packet(2, 2, 1, 40), 2, 950.0, 1950.0, M.CLIENT)
    return tx, other, mesh.rssi[2][1]


class CaptureCollisionFlag(unittest.TestCase):
    def test_make_config_sets_the_flag_only_when_asked(self):
        self.assertFalse(M.make_config().CAPTURE_COLLISION_MODEL_ENABLED)
        self.assertTrue(
            M.make_config(capture_collision=True).CAPTURE_COLLISION_MODEL_ENABLED
        )

    def test_the_campaign_flag_reaches_the_config(self):
        c = bench._campaign(
            "enum", "SHORT_FAST", 0.2, 1, 60, extra=["--capture-collision"]
        )
        try:
            self.assertTrue(c.conf.CAPTURE_COLLISION_MODEL_ENABLED)
        finally:
            c.close()

    def test_the_arm_tolerates_a_short_late_tail(self):
        mesh = _mesh()
        mesh.conf.CAPTURE_COLLISION_MODEL_ENABLED = True
        tx, other, rssi = _pair(mesh)
        self.assertTrue(mesh._survives_capture(tx, 1, rssi, [other], -200.0))

    def test_default_lock_survives_a_short_late_tail_but_legacy_loses_it(self):
        tx, other, rssi = _pair(_mesh())
        self.assertTrue(_mesh()._survives_capture(tx, 1, rssi, [other], -200.0))
        conf = M.make_config()
        legacy = M.build(conf, 8, 3000.0, random.Random(5), hop_limit=3, profile="2.8",
                         capture_lock="legacy")
        tx, other, rssi = _pair(legacy)
        self.assertFalse(legacy._survives_capture(tx, 1, rssi, [other], -200.0))


if __name__ == "__main__":
    unittest.main()
