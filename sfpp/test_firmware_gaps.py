"""The highest-effect firmware gaps: default-on send gates and two default-OFF levers.

RED first: on the parent none of these switches exists and every run reproduces the old
behaviour. The tests pin the firmware rule the lever turns on, not a tuned value.
"""
import random
import unittest
from unittest import mock

from sfpp import campaign as C
from sfpp import mesh as M
from sfpp import traffic as T

POSITION_FLOOR_S = 6 * 60 * 60 + 6 * 60  # Default.h:26 stationary sender floor


def _mesh(**kwargs):
    return M.build(
        M.make_config(),
        12,
        6000.0,
        random.Random(5),
        hop_limit=3,
        profile="2.8",
        **kwargs,
    )


class FlagsAreDefaultOff(unittest.TestCase):
    def test_two_levers_default_off_and_the_gate_default_on(self):
        opts = C.build_parser().parse_args([])
        for name in ("firmware_position_dedup", "firmware_relay_retx"):
            self.assertFalse(getattr(opts, name), name)
        self.assertTrue(M.make_config().CHANNEL_UTIL_TX_GATE_ENABLED)

    def test_build_levers_default_off(self):
        mesh = _mesh()
        for name in ("firmware_position_dedup", "firmware_relay_retx"):
            self.assertFalse(getattr(mesh, name), name)


class SendGates(unittest.TestCase):
    def _blocked(self, gate_on, portnum, role="CLIENT", util=30.0, kind="position"):
        mesh = _mesh()
        mesh.conf.CHANNEL_UTIL_TX_GATE_ENABLED = gate_on
        mesh.nodes[1].role = role
        with mock.patch.object(
            M.Node, "channel_utilization_percent", lambda self, now: util
        ), mock.patch.object(M.Node, "utilization_tx_percent", lambda self, now: 0.0):
            return mesh.originate(1, portnum, 20, kind=kind) is None

    def test_position_is_polite_on_by_default_and_off_with_the_switch(self):
        self.assertTrue(self._blocked(True, T.POSITION_APP))
        self.assertFalse(self._blocked(False, T.POSITION_APP))

    def test_nodeinfo_uses_the_impolite_40_percent(self):
        self.assertFalse(self._blocked(True, T.NODEINFO_APP, util=30.0, kind="nodeinfo"))
        self.assertTrue(self._blocked(True, T.NODEINFO_APP, util=41.0, kind="nodeinfo"))

    def test_tracker_position_uses_the_impolite_40_percent(self):
        self.assertFalse(
            self._blocked(True, T.POSITION_APP, role="TRACKER", util=30.0)
        )

    def test_the_air_half_duty_gate_closes_the_periodic_send(self):
        mesh = _mesh()
        mesh.duty_cycle_percent = 10.0
        node = mesh.nodes[1]
        node.util_ring = [0.0] * len(node.util_ring)
        node.tx_ring = [0.0] * len(node.tx_ring)
        node.tx_ring[0] = 0.06 * 3_600_000.0
        node.tx_index = 0
        node.tx_epoch = mesh.now
        self.assertTrue(mesh.originate(1, T.POSITION_APP, 20, kind="position") is None)


class PositionFloorAndDedup(unittest.TestCase):
    def _rate(self, dedup, interval_s=3600.0):
        mesh = _mesh(firmware_position_dedup=dedup)
        mix = (
            T.Class(
                "position", T.POSITION_APP, 1.0, 20, 4, 1.0, router_per_hour=1.0 / 12
            ),
        )
        gen = T.Generator(
            mesh,
            random.Random(7),
            bytes(range(16)),
            mix=mix,
            broadcast_interval_s=interval_s,
        )
        return gen.class_rate("position", 0)

    def test_stationary_client_is_held_to_the_6h6m_floor(self):
        self.assertAlmostEqual(self._rate(True), 3600.0 / POSITION_FLOOR_S)
        self.assertAlmostEqual(self._rate(False), 1.0)

    def test_a_static_position_is_dropped_within_the_6h_window(self):
        mesh = _mesh(firmware_position_dedup=True)
        first = M.Packet(1, 0, T.POSITION_APP, 20, kind="position")
        second = M.Packet(2, 0, T.POSITION_APP, 20, kind="position")
        mesh.now = 0.0
        mesh._receive(1, first, -90.0)
        mesh.now = 60 * 60 * 1000.0
        mesh._receive(1, second, -90.0)
        self.assertGreaterEqual(mesh.stats["position_dedup_drops"], 1)

        mesh = _mesh(firmware_position_dedup=False)
        mesh.now = 0.0
        mesh._receive(1, M.Packet(1, 0, T.POSITION_APP, 20, kind="position"), -90.0)
        mesh.now = 60 * 60 * 1000.0
        mesh._receive(1, M.Packet(2, 0, T.POSITION_APP, 20, kind="position"), -90.0)
        self.assertEqual(mesh.stats["position_dedup_drops"], 0)


class RelayRetransmissionAndAck(unittest.TestCase):
    def test_a_relay_starts_its_own_retransmission(self):
        mesh = _mesh(firmware_relay_retx=True)
        packet = M.Packet(20, 0, T.POSITION_APP, 20, hop_limit=2, destination=5)
        packet.next_hop = mesh.nodes[2].relay_byte
        mesh.get_next_hop = lambda rx, destination, relay: mesh.nodes[3].relay_byte
        mesh._receive(2, packet, -90.0)
        self.assertIn(20, mesh.nodes[2].reliable)

        mesh = _mesh(firmware_relay_retx=False)
        packet = M.Packet(20, 0, T.POSITION_APP, 20, hop_limit=2, destination=5)
        packet.next_hop = mesh.nodes[2].relay_byte
        mesh.get_next_hop = lambda rx, destination, relay: mesh.nodes[3].relay_byte
        mesh._receive(2, packet, -90.0)
        self.assertNotIn(20, mesh.nodes[2].reliable)

    def test_a_next_hop_ack_needs_no_want_ack(self):
        mesh = _mesh(firmware_relay_retx=True)
        packet = M.Packet(30, 0, T.POSITION_APP, 20, hop_limit=2, destination=1)
        packet.next_hop = mesh.nodes[1].relay_byte
        mesh._receive(1, packet, -90.0)
        self.assertGreaterEqual(mesh.stats["acks_sent"], 1)

        mesh = _mesh(firmware_relay_retx=False)
        packet = M.Packet(30, 0, T.POSITION_APP, 20, hop_limit=2, destination=1)
        packet.next_hop = mesh.nodes[1].relay_byte
        mesh._receive(1, packet, -90.0)
        self.assertEqual(mesh.stats["acks_sent"], 0)


if __name__ == "__main__":
    unittest.main()
