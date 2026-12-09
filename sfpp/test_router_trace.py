"""The per-node chutil category rings and the per-router trace contract."""

import unittest

from . import mesh as M


class RouterTrace(unittest.TestCase):
    def test_breakdown_splits_tx_from_total(self):
        mesh = M.build(M.make_config(), 3, 1000.0, __import__("random").Random(1), hop_limit=3, profile="2.8")
        node = mesh.nodes[0]
        t = 1000.0
        node.log_tx_airtime(t, 3000.0)          # own TX 3 s in the 60 s ring
        node.log_airtime(t, 1200.0, kind="rx_first")
        node.log_airtime(t, 800.0, kind="rx_dup")
        node.log_airtime(t, 500.0, kind="rx_all")
        node.log_airtime(t, 400.0, kind="background")
        b = node.channel_utilization_breakdown(t)
        self.assertAlmostEqual(b["own_tx"], 3000.0 / 60000.0 * 100.0, places=3)
        self.assertAlmostEqual(b["rx_first"], 1200.0 / 60000.0 * 100.0, places=3)
        self.assertAlmostEqual(b["rx_dup"], 800.0 / 60000.0 * 100.0, places=3)
        self.assertAlmostEqual(b["rx_all"], 500.0 / 60000.0 * 100.0, places=3)
        self.assertAlmostEqual(b["background"], 400.0 / 60000.0 * 100.0, places=3)
        total = sum(b.values())
        self.assertAlmostEqual(total, node.channel_utilization_percent(t), places=2)

    def test_tx_airtime_has_a_category(self):
        mesh = M.build(M.make_config(), 2, 1000.0, __import__("random").Random(2), hop_limit=3, profile="2.8")
        mesh.nodes[1].log_tx_airtime(5000.0, 6000.0)
        self.assertGreater(mesh.nodes[1].channel_utilization_breakdown(5000.0)["own_tx"], 0.0)


if __name__ == "__main__":
    unittest.main()
