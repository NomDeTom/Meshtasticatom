"""Node roles at upstream develop, and the in-flight rebroadcast PRs as switches.

Hand-computed from FloodingRouter.cpp, RadioInterface.cpp, NextHopRouter.cpp and Router.cpp at
meshtastic/firmware develop 4dc5fee; each switch keeps current develop as its default.
"""

import random
import unittest

from . import mesh as M
from . import terrain as T

NOW = 100_000.0


def small_mesh(**kwargs):
    rng = random.Random(7)
    return M.build(
        M.make_config(), 8, 4000.0, rng, hop_limit=3, profile="2.8", **kwargs
    )


def heard(mesh, rx, peer, hops_away=0):
    return mesh.note_heard(rx, peer, hops_away=hops_away)


def queued_relay(mesh, rx, packet):
    relay = packet.copy()
    relay.hop_limit -= 1
    mesh.nodes[rx].queue.append(M.QueueEntry(relay))
    return mesh.nodes[rx].queue[0]


def remember(mesh, rx, packet, direct):
    mesh.nodes[rx].remember(
        packet.id,
        M.SeenRecord(
            packet.origin,
            packet.hop_limit,
            packet.next_hop,
            mesh.now,
            heard_from_sender=direct,
        ),
    )


class RoleDefaults(unittest.TestCase):
    def test_client_hidden_installs_local_only(self):
        n = 6
        scenario = T.Scenario(
            name="role-defaults",
            points=[],
            antenna_height=[],
            roles=[M.CLIENT_HIDDEN] * n,
        )
        mesh = M.build(
            M.make_config(), n, 4000.0, random.Random(3), scenario=scenario
        )
        self.assertEqual({node.role for node in mesh.nodes}, {M.CLIENT_HIDDEN})
        self.assertEqual(
            {node.rebroadcast_mode for node in mesh.nodes},
            {M.REBROADCAST_LOCAL_ONLY},
        )


class RebroadcastModeGate(unittest.TestCase):
    def test_local_only_relays_decoded_traffic_known_only_and_none_do_not(self):
        mesh = small_mesh()
        packet = M.Packet(1, 5, 1, 40, hop_limit=3)  # origin 5 is unknown
        mesh.nodes[0].rebroadcast_mode = M.REBROADCAST_LOCAL_ONLY
        self.assertTrue(mesh.is_rebroadcaster(0, packet))
        mesh.nodes[0].rebroadcast_mode = M.REBROADCAST_KNOWN_ONLY
        self.assertFalse(mesh.is_rebroadcaster(0, packet))
        mesh.nodes[0].rebroadcast_mode = M.REBROADCAST_NONE
        self.assertFalse(mesh.is_rebroadcaster(0, packet))

    def test_local_only_opaque_unicast_needs_a_known_party(self):
        mesh = small_mesh()
        mesh.nodes[0].rebroadcast_mode = M.REBROADCAST_LOCAL_ONLY
        packet = M.Packet(
            2, 5, 70, 40, hop_limit=3, opaque=True, destination=6
        )
        sent = []
        mesh.send = lambda rx, relay: sent.append(relay)
        mesh._relay_opaque(0, packet)
        self.assertEqual(sent, [])
        heard(mesh, 0, 5)
        mesh._relay_opaque(0, packet)
        self.assertEqual(len(sent), 1)


class ClientBaseDevelop(unittest.TestCase):
    def test_a_favourite_heard_from_the_sender_relays_early(self):
        mesh = small_mesh()
        mesh.nodes[0].role = M.CLIENT_BASE
        mesh.nodes[0].favourites = {2}
        direct = M.Packet(1, 2, 1, 40, hop_limit=3)
        relayed = M.Packet(2, 2, 1, 40, hop_limit=3)
        relayed.hop_start, relayed.hop_limit = 3, 2
        self.assertTrue(mesh._rebroadcasts_early(0, direct))
        self.assertFalse(mesh._rebroadcasts_early(0, relayed))

    def test_a_favourite_direct_neighbour_that_missed_clamps_instead_of_cancelling(self):
        mesh = small_mesh()
        mesh.nodes[0].role = M.CLIENT_BASE
        mesh.nodes[0].favourites = {1}
        heard(mesh, 0, 1, hops_away=0)
        packet = M.Packet(9, 3, 70, 40, hop_limit=3)
        packet.hop_start, packet.hop_limit = 3, 2
        entry = queued_relay(mesh, 0, packet)
        remember(mesh, 0, packet, direct=False)
        mesh._handle_dupe(0, packet, False)
        self.assertIn(entry, mesh.nodes[0].queue)
        self.assertGreater(entry.tx_after, mesh.now)
        self.assertEqual(mesh.stats["favourite_late_clamps"], 1)


class ClientBasePr12545(unittest.TestCase):
    def _mesh(self):
        mesh = small_mesh(client_base_mode="pr12545")
        mesh.nodes[0].role = M.CLIENT_BASE
        return mesh

    def test_a_direct_duplicate_moves_late_at_full_power_and_normal_hops(self):
        mesh = self._mesh()
        packet = M.Packet(9, 3, 70, 40, hop_limit=3)
        packet.hop_start, packet.hop_limit = 3, 2
        entry = queued_relay(mesh, 0, packet)
        before = entry.packet.hop_limit
        remember(mesh, 0, packet, direct=True)
        mesh._handle_dupe(0, packet, False)
        self.assertIn(entry, mesh.nodes[0].queue)
        self.assertEqual(entry.packet.hop_limit, before)
        self.assertEqual(entry.packet.tx_power_delta, 0.0)
        self.assertGreater(entry.tx_after, mesh.now)
        self.assertEqual(mesh.stats["client_base_dupes_direct"], 1)

    def test_an_indirect_duplicate_becomes_a_minus_six_db_zero_hop_fill_in(self):
        mesh = self._mesh()
        packet = M.Packet(9, 3, 70, 40, hop_limit=3)
        packet.hop_start, packet.hop_limit = 3, 2
        entry = queued_relay(mesh, 0, packet)
        taken = entry.packet.hops_taken()
        remember(mesh, 0, packet, direct=False)
        mesh._handle_dupe(0, packet, False)
        self.assertIn(entry, mesh.nodes[0].queue)
        self.assertEqual(entry.packet.hop_limit, 0)
        self.assertEqual(entry.packet.hop_start, taken)
        self.assertEqual(entry.packet.tx_power_delta, -6.0)
        self.assertGreater(entry.tx_after, mesh.now)
        self.assertEqual(mesh.stats["client_base_fillins"], 1)


class RebroadcastTimingPr12544(unittest.TestCase):
    def _mesh(self):
        return small_mesh(rebroadcast_timing="pr12544")

    def test_snr_is_clamped_and_the_rings_reverse(self):
        current = small_mesh()
        reverse = self._mesh()
        self.assertEqual(reverse.cw_size(0, -30.0), reverse.nodes[0].profile.cw_max)
        self.assertEqual(reverse.cw_size(0, 30.0), reverse.nodes[0].profile.cw_min)
        self.assertGreater(reverse.cw_size(0, -15.0), current.cw_size(0, -15.0))
        self.assertLess(reverse.cw_size(0, 5.0), current.cw_size(0, 5.0))

    def test_early_delay_uses_the_reversed_band(self):
        mesh = self._mesh()
        mesh.nodes[0].role = M.ROUTER
        profile = mesh.nodes[0].profile
        slot = mesh.slot_time_ms(0)
        for snr in (-10.0, 0.0, 8.0):
            cw = mesh.cw_size(0, snr)
            low = 2 * (profile.cw_max - cw)
            high = 2 * profile.cw_max
            for _ in range(50):
                delay = mesh.tx_delay_weighted(0, snr)
                self.assertGreaterEqual(delay, low * slot)
                self.assertLess(delay, high * slot)

    def test_non_early_delay_uses_the_reversed_band(self):
        mesh = self._mesh()
        mesh.nodes[0].role = M.CLIENT
        profile = mesh.nodes[0].profile
        slot = mesh.slot_time_ms(0)
        offset = 2 * profile.cw_max
        for snr in (-10.0, 0.0, 8.0):
            cw = mesh.cw_size(0, snr)
            low = offset + 2**profile.cw_max - 2**cw
            high = offset + 2**profile.cw_max
            for _ in range(50):
                delay = mesh.tx_delay_weighted(0, snr)
                self.assertGreaterEqual(delay, low * slot)
                self.assertLess(delay, high * slot)

    def test_the_worst_delay_is_constant(self):
        mesh = self._mesh()
        profile = mesh.nodes[0].profile
        slot = mesh.slot_time_ms(0)
        expected = (2 * profile.cw_max + 2**profile.cw_max) * slot
        for snr in (-10.0, 0.0, 8.0):
            self.assertEqual(mesh.tx_delay_weighted_worst(0, snr), expected)

    def test_retransmission_uses_the_constant_form(self):
        mesh = self._mesh()
        profile = mesh.nodes[0].profile
        slot = mesh.slot_time_ms(0)
        packet = M.Packet(1, 1, 70, 40, hop_limit=3)
        airtime = int(mesh.airtime_ms(packet.length, packet.coding_rate))
        expected = (
            2 * airtime
            + 2 * (2**profile.cw_max + profile.cw_max) * slot
            + M.PROCESSING_TIME_MSEC
        )
        self.assertEqual(mesh.retransmission_msec(0, packet), expected)


class OpaqueHopCostPr12459(unittest.TestCase):
    def _relayed_hops(self, mode):
        mesh = small_mesh(opaque_hop_cost=mode)
        mesh.should_decrement_hop_limit = lambda rx, packet: False
        packet = M.Packet(9, 1, 70, 40, hop_limit=3, opaque=True)
        packet.hop_start, packet.hop_limit = 3, 2
        sent = []
        mesh.send = lambda rx, relay: sent.append(relay)
        mesh._relay_opaque(0, packet)
        return sent[0].hop_limit if sent else None

    def test_a_zero_cost_opaque_relay_keeps_its_hop(self):
        self.assertEqual(self._relayed_hops("current"), 1)
        self.assertEqual(self._relayed_hops("pr12459"), 2)


class ZeroHopRelayPr12289(unittest.TestCase):
    def _queued(self, mode):
        mesh = small_mesh(zero_hop_relay=mode)
        mesh.should_decrement_hop_limit = lambda rx, packet: False
        packet = M.Packet(9, 1, 70, 40, hop_limit=0)
        queued = mesh.perhaps_rebroadcast(0, packet)
        return queued, list(mesh.nodes[0].queue)

    def test_a_zero_cost_packet_at_zero_hops_relays_once_more(self):
        queued, _ = self._queued("current")
        self.assertFalse(queued)
        queued, queue = self._queued("pr12289")
        self.assertTrue(queued)
        self.assertEqual(queue[-1].packet.hop_limit, 0)


if __name__ == "__main__":
    unittest.main()


class RelayOrder(unittest.TestCase):
    def test_flat_ignores_the_link_snr(self):
        snr = small_mesh()
        flat = small_mesh(relay_order="flat")
        self.assertNotEqual(snr.cw_size(0, -15.0), snr.cw_size(0, 5.0))
        self.assertEqual(flat.cw_size(0, -15.0), flat.cw_size(0, 5.0))
