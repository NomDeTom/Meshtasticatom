"""The per-node chutil category rings and the per-router trace contract."""

import unittest

from . import mesh as M


class RouterTrace(unittest.TestCase):
    def test_breakdown_splits_tx_from_total(self):
        mesh = M.build(M.make_config(), 3, 1000.0, __import__("random").Random(1), hop_limit=3, profile="2.8")
        node = mesh.nodes[0]
        t = 1000.0
        # Each interval is both a typed category and part of the busy union, as _deliver charges
        # the transmitter and every receiver through sense_busy. The categories partition it.
        spans = (
            ("own_tx", 3000.0),                 # own TX 3 s in the 60 s ring
            ("rx_first", 1200.0),
            ("rx_dup", 800.0),
            ("rx_all", 500.0),
            ("background", 400.0),
        )
        cursor = t
        for kind, duration in spans:
            if kind == "own_tx":
                node.log_tx_airtime(cursor, duration)
            else:
                node.log_airtime(cursor, duration, kind=kind)
            node.sense_busy(cursor, cursor + duration)
            cursor += duration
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


class RouterTraceEmission(unittest.TestCase):
    def test_router_trace_rows_carry_the_mean_breakdown(self):
        from . import campaign as C

        class Node:
            def __init__(self, role):
                self.role = role

        nodes = [Node("ROUTER"), Node("CLIENT"), Node("ROUTER_LATE")]
        util = [[10.0, 20.0], [5.0], [0.0, 0.0]]
        breakdown = [
            [
                {"own_tx": 1.0, "rx_first": 2.0, "rx_dup": 0.0, "rx_all": 0.5, "background": 0.0},
                {"own_tx": 3.0, "rx_first": 0.0, "rx_dup": 1.0, "rx_all": 0.5, "background": 0.0},
            ],
            [{"own_tx": 0.0, "rx_first": 0.0, "rx_dup": 0.0, "rx_all": 0.0, "background": 0.0}],
            [{"own_tx": 1.0, "rx_first": 1.0, "rx_dup": 1.0, "rx_all": 1.0, "background": 1.0}],
        ]
        rows = C.router_trace_rows(nodes, util, breakdown)
        self.assertEqual([r["index"] for r in rows], [0, 2])
        b = rows[0]["breakdown"]
        self.assertAlmostEqual(b["own_tx"], 2.0, places=4)
        self.assertAlmostEqual(b["rx_first"], 1.0, places=4)
        self.assertAlmostEqual(b["rx_dup"], 0.5, places=4)
        self.assertAlmostEqual(b["rx_all"], 0.5, places=4)
        self.assertAlmostEqual(b["background"], 0.0, places=4)
        self.assertEqual(rows[1]["breakdown"]["background"], 1.0)


if __name__ == "__main__":
    unittest.main()
