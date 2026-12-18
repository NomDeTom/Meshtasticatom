"""Position dedup runs only for fresh IDs, after ordinary duplicate and role handling."""

import random
import unittest

from . import mesh as M


def _mesh(role=M.ROUTER, mode="firmware"):
    conf = M.make_config(preset="MEDIUM_FAST", region="US")
    mesh = M.build(
        conf, 4, 3000.0, random.Random(5), min_dist=10.0,
        firmware_position_relay_dedup=True,
        firmware_position_relay_dedup_share=1.0,
        position_dedup_order=mode,
    )
    mesh.nodes[1].role = role
    return mesh


def _first_position(mesh):
    p = mesh.originate(0, M.POSITION_PORTNUM, 20, kind="position", payload=b"x")
    assert p is not None
    return p


class PositionDedupOrder(unittest.TestCase):
    def test_router_with_a_queued_relay_keeps_it_on_a_duplicate(self):
        for mode in ("firmware",):
            mesh = _mesh(M.ROUTER, mode)
            p = _first_position(mesh)
            mesh._receive(1, p, -80.0)
            self.assertEqual(len(mesh.nodes[1].queue), 1)
            self.assertEqual(mesh.stats["position_dedup_drops"], 0)
            dupe = p.copy()
            dupe.relay = True
            dupe.hop_start = p.hop_start
            dupe.hop_limit = p.hop_limit - 1
            mesh._receive(1, dupe, -80.0)
            self.assertEqual(len(mesh.nodes[1].queue), 1)
            self.assertEqual(mesh.stats["position_dedup_drops"], 0)

    def test_router_late_clamps_the_queued_relay(self):
        mesh = _mesh(M.ROUTER_LATE, "firmware")
        p = _first_position(mesh)
        mesh._receive(1, p, -80.0)
        self.assertEqual(len(mesh.nodes[1].queue), 1)
        dupe = p.copy()
        dupe.relay = True
        dupe.hop_start = p.hop_start
        dupe.hop_limit = p.hop_limit - 1
        mesh._receive(1, dupe, -80.0)
        self.assertEqual(len(mesh.nodes[1].queue), 1)
        self.assertEqual(mesh.stats["late_window_clamps"], 1)
        self.assertEqual(mesh.stats["position_dedup_drops"], 0)

    def test_position_filter_still_applies_to_a_fresh_id(self):
        mesh = _mesh(M.ROUTER, "firmware")
        p = _first_position(mesh)
        mesh._receive(1, p, -80.0)
        fresh = p.copy()
        fresh.id = mesh.new_packet_id()
        fresh.relay = False
        fresh.hop_start = fresh.hop_limit
        mesh._receive(1, fresh, -80.0)
        self.assertEqual(mesh.stats["position_dedup_drops"], 1)
        self.assertEqual(len(mesh.nodes[1].queue), 1)

    def test_default_off_keeps_legacy_cancellation(self):
        mesh = _mesh(M.ROUTER, "off")
        p = _first_position(mesh)
        mesh._receive(1, p, -80.0)
        self.assertEqual(len(mesh.nodes[1].queue), 1)
        dupe = p.copy()
        dupe.relay = True
        dupe.hop_start = p.hop_start
        dupe.hop_limit = p.hop_limit - 1
        mesh._receive(1, dupe, -80.0)
        self.assertEqual(len(mesh.nodes[1].queue), 0)
        self.assertEqual(mesh.stats["position_dedup_drops"], 1)


if __name__ == "__main__":
    unittest.main()
