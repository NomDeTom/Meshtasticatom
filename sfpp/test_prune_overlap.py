"""Prune retains interferers by end time so in-flight frames keep their overlaps."""

import random
import unittest

from . import mesh as M


class FakePacket:
    def __init__(self, ident):
        self.id = ident
        self.tx_power_delta = 0.0
        self.channel = 0
        self.preset = None
        self.length = 20


def _tx(start, end, ident):
    return M.Transmission(FakePacket(ident), ident % 4, start, end, M.CLIENT)


def _mesh(mode="firmware"):
    conf = M.make_config(preset="MEDIUM_FAST", region="US")
    mesh = M.build(
        conf, 4, 3000.0, random.Random(5), min_dist=10.0,
        prune_overlap=mode,
    )
    mesh._set_airtime_window()
    mesh._lost_to_phy = lambda *a, **k: False
    mesh._receive = lambda *a, **k: "received"
    return mesh


def _seed(mesh, count):
    expired = [_tx(-10000 + i * 0.01, -9000 + i * 0.01, 9) for i in range(count)]
    a = _tx(0.0, 640.0, 0)
    b = _tx(600.0, 1240.0, 1)
    c = _tx(650.0, 800.0, 2)
    mesh.transmissions = expired + [a, b, c]
    return a, b, c


class PruneOverlap(unittest.TestCase):
    def test_keeps_an_interferer_still_overlapping_an_inflight_frame(self):
        mesh = _mesh("firmware")
        a, b, c = _seed(mesh, 3997)
        mesh.now = 800.0
        mesh._prune()
        self.assertIn(a, mesh.transmissions)
        self.assertIn(b, mesh.transmissions)
        self.assertIn(c, mesh.transmissions)
        self.assertEqual(len(mesh.transmissions), 3)

    def test_prune_threshold_3999_is_unchanged(self):
        mesh = _mesh("firmware")
        _seed(mesh, 3996)
        mesh.now = 800.0
        mesh._prune()
        self.assertEqual(len(mesh.transmissions), 3999)

    def test_deliver_keeps_the_active_interferer_for_later_deliveries(self):
        mesh = _mesh("firmware")
        a, b, c = _seed(mesh, 3997)
        mesh.now = 800.0
        seen = []
        real_overlap = mesh._overlapping
        def overlap(tx):
            others = real_overlap(tx)
            seen.append([o.start for o in others])
            return others
        mesh._overlapping = overlap
        mesh._deliver(b)
        self.assertIn(a, mesh.transmissions)
        self.assertIn(0.0, seen[0])

    def test_default_off_keeps_legacy_start_time_prune(self):
        mesh = _mesh("off")
        a, b, c = _seed(mesh, 3997)
        mesh.now = 800.0
        mesh._prune()
        self.assertNotIn(a, mesh.transmissions)


if __name__ == "__main__":
    unittest.main()
