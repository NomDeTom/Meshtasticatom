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


if __name__ == "__main__":
    unittest.main()
