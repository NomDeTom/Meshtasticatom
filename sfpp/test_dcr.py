"""DCR uses the vendored scorer: pressure lowers the coding rate, never raises it."""

import unittest
from types import SimpleNamespace

from . import bench
from . import mesh as M


class DcrDirection(unittest.TestCase):
    def test_congested_pressure_does_not_raise_the_preset_cr(self):
        c = bench._campaign(
            "enum", "NARROW_SLOW", 0.1, 1, 60, extra=["--mvp", "--dcr"]
        )
        try:
            c.mesh.now = 1_000.0
            packet = M.Packet(c.mesh.new_packet_id(), 0, 1, 40, hop_limit=3)
            node = SimpleNamespace(
                index=0,
                queue=[object()] * 10,
                tx_ring=[0.0] * 60,
                channel_utilization_percent=lambda now: 90.0,
            )
            chosen = c.mesh._dynamic_coding_rate(node, packet)
            self.assertTrue(chosen is None or chosen <= 6, chosen)
        finally:
            c.close()

    def test_a_changed_cr_is_counted(self):
        # The switch-check has no other way to prove the DCR switch fired: the cr_var_* counters
        # belong to --coding-rate-var, a different switch.
        c = bench._campaign(
            "enum", "NARROW_SLOW", 0.1, 1, 60, extra=["--mvp", "--dcr"]
        )
        try:
            c.mesh.now = 1_000.0
            packet = M.Packet(c.mesh.new_packet_id(), 0, 1, 40, hop_limit=3)
            node = SimpleNamespace(
                index=0,
                queue=[object()] * 10,
                tx_ring=[0.0] * 60,
                channel_utilization_percent=lambda now: 90.0,
            )
            before = c.mesh.stats["dcr_changed"]
            chosen = c.mesh._dynamic_coding_rate(node, packet)
            self.assertIsNotNone(chosen, "NARROW_SLOW's CR6 changes under congestion")
            self.assertEqual(c.mesh.stats["dcr_changed"] - before, 1)
        finally:
            c.close()


if __name__ == "__main__":
    unittest.main()
