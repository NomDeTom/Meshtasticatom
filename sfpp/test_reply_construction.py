"""Firmware-faithful reply and trigger construction (gap items 4, 5, 6, 9).

Each lever is default-off; these tests pin the firmware rule the lever turns on.
"""
import random
import unittest

from sfpp import campaign as C
from sfpp import mesh as M
from sfpp import traffic as T
from sfpp.wire_lengths import routing_data_length


def _mesh(**kwargs):
    return M.build(
        M.make_config(),
        12,
        6000.0,
        random.Random(5),
        hop_limit=7,
        profile="2.8",
        **kwargs,
    )


class Defaults(unittest.TestCase):
    def test_all_levers_default_off(self):
        opts = C.build_parser(length_defaults="legacy").parse_args([])
        for name in (
            "firmware_reply_construction",
            "firmware_nodeinfo_suppression",
            "firmware_nodeinfo_direct",
            "firmware_pki_failure",
            "firmware_traceroute_response",
        ):
            self.assertFalse(getattr(opts, name), name)
        mesh = _mesh()
        for name in (
            "firmware_reply_construction",
            "firmware_nodeinfo_suppression",
            "firmware_nodeinfo_direct",
            "firmware_pki_failure",
            "firmware_traceroute_response",
        ):
            self.assertFalse(getattr(mesh, name), name)


class ReplyConstruction(unittest.TestCase):
    def _request(self, rx, origin=0, portnum=T.NODEINFO_APP, hops=2, want_ack=True):
        packet = M.Packet(
            10,
            origin,
            portnum,
            40,
            hop_limit=7 - hops,
            destination=rx,
            want_ack=want_ack,
            want_response=True,
        )
        packet.hop_start = 7
        return packet

    def test_reply_hop_follows_the_request(self):
        mesh = _mesh(firmware_reply_construction=True)
        reply = mesh._perhaps_nodeinfo_reply(1, self._request(1, hops=2))
        self.assertIsNotNone(reply)
        self.assertEqual(reply.hop_limit, 4)
        self.assertEqual(reply.hop_start, 4)
        mesh.now = 31 * 60_000.0
        zero = self._request(1, hops=0)
        zero.hop_start = 0
        zero.hop_limit = 0
        reply = mesh._perhaps_nodeinfo_reply(1, zero)
        self.assertEqual(reply.hop_limit, 0)

    def test_reply_inherits_want_ack_and_priority(self):
        mesh = _mesh(firmware_reply_construction=True)
        reply = mesh._perhaps_nodeinfo_reply(1, self._request(1, want_ack=True))
        self.assertTrue(reply.want_ack)
        self.assertEqual(reply.priority, M.PRIORITY_RELIABLE)

    def test_a_position_reply_is_throttled_to_three_minutes(self):
        mesh = _mesh(firmware_reply_construction=True)
        request = self._request(1, portnum=T.POSITION_APP)
        self.assertIsNotNone(mesh._perhaps_position_reply(1, request))
        mesh.now = 60_000.0
        self.assertIsNone(mesh._perhaps_position_reply(1, request))
        mesh.now = 3 * 60_000.0
        self.assertIsNotNone(mesh._perhaps_position_reply(1, request))


class NodeInfoSuppression(unittest.TestCase):
    def _request(self, origin=0):
        packet = M.Packet(
            20, origin, T.NODEINFO_APP, 40, destination=1, want_response=True
        )
        packet.hop_start = 3
        packet.hop_limit = 2
        return packet

    def test_a_requester_is_suppressed_for_twelve_hours(self):
        mesh = _mesh(firmware_nodeinfo_suppression=True)
        self.assertIsNotNone(mesh._perhaps_nodeinfo_reply(1, self._request(0)))
        mesh.now = 31 * 60_000.0  # past the 30 min throttle, inside 12 h
        self.assertIsNone(mesh._perhaps_nodeinfo_reply(1, self._request(0)))
        mesh.now = 12 * 60 * 60_000.0 + 31 * 60_000.0 + 1
        self.assertIsNotNone(mesh._perhaps_nodeinfo_reply(1, self._request(0)))

    def test_a_new_node_triggers_our_nodeinfo(self):
        mesh = _mesh(firmware_nodeinfo_suppression=True)
        packet = M.Packet(21, 0, T.POSITION_APP, 20, hop_limit=3)
        mesh._receive(1, packet, -90.0)
        self.assertGreaterEqual(mesh.stats["nodeinfo_triggers"], 1)

    def test_a_channel_change_requests_replies(self):
        mesh = _mesh(firmware_nodeinfo_suppression=True)
        packet = mesh.notify_channel_change(1)
        self.assertIsNotNone(packet)
        self.assertTrue(packet.want_response)


class NodeInfoDirect(unittest.TestCase):
    def test_a_router_answers_from_cache_at_hop_zero(self):
        mesh = _mesh(firmware_nodeinfo_direct=True)
        mesh.nodes[1].role = M.ROUTER
        heard = M.Packet(30, 5, T.NODEINFO_APP, 40, hop_limit=3)
        mesh._receive(1, heard, -90.0)
        request = M.Packet(
            31, 0, T.NODEINFO_APP, 40, hop_limit=3, destination=5, want_response=True
        )
        request.hop_start = 3
        request.hop_limit = 3
        reply = mesh._perhaps_nodeinfo_direct(1, request)
        self.assertIsNotNone(reply)
        self.assertEqual(reply.origin, 5)
        self.assertEqual(reply.destination, 0)
        self.assertEqual(reply.hop_limit, 0)


class PkiFailure(unittest.TestCase):
    def _opaque(self, origin=0):
        packet = M.Packet(40, origin, T.TEXT_MESSAGE_APP, 20, destination=1)
        packet.opaque = True
        return packet

    def test_unknown_key_sends_nak_and_nodeinfo(self):
        mesh = _mesh(firmware_pki_failure=True)
        mesh._maybe_pki_failure(1, self._opaque())
        self.assertEqual(mesh.stats["pki_unknown_pubkey_naks"], 1)
        self.assertEqual(mesh.stats["pki_nodeinfo_replies"], 1)

    def test_ack_proof_adds_eight_bytes_for_a_keyed_peer(self):
        mesh = _mesh(firmware_pki_failure=True)
        mesh.note_heard(1, 0).has_key = True
        packet = M.Packet(
            41, 0, T.TEXT_MESSAGE_APP, 20, destination=1, want_ack=True
        )
        ack = mesh._perhaps_ack(1, packet)
        self.assertEqual(ack.length, M.ACK_PAYLOAD_BYTES + M.ACK_PROOF_BYTES)

    def test_the_dm_succeeds_after_the_key_is_learned(self):
        mesh = _mesh(firmware_pki_failure=True)
        self.assertIsNone(
            mesh.originate(0, T.TEXT_MESSAGE_APP, 20, destination=1, pki=True)
        )
        mesh.note_heard(0, 1).has_key = True
        self.assertIsNotNone(
            mesh.originate(0, T.TEXT_MESSAGE_APP, 20, destination=1, pki=True)
        )


class TracerouteResponse(unittest.TestCase):
    def _request(self, rx=1, hops=3, destination=1):
        packet = M.Packet(
            50, 0, T.TRACEROUTE_APP, M.TRACEROUTE_BASE_BYTES, destination=destination
        )
        packet.route = []
        packet.hop_start = hops
        packet.hop_limit = 0
        return packet

    def test_reply_hop_is_response_sized_and_zero_hop_is_zero(self):
        mesh = _mesh(firmware_traceroute_response=True)
        reply = mesh._perhaps_traceroute_reply(1, self._request(hops=3))
        self.assertEqual(reply.hop_limit, 5)
        zero = self._request(hops=0)
        zero.hop_start = 0
        zero.hop_limit = 0
        self.assertEqual(mesh._perhaps_traceroute_reply(1, zero).hop_limit, 0)

    def test_a_multi_hop_broadcast_request_is_ignored(self):
        mesh = _mesh(firmware_traceroute_response=True)
        request = self._request(hops=2, destination=M.BROADCAST)
        self.assertIsNone(mesh._perhaps_traceroute_reply(1, request))

    def test_the_reply_carries_the_snr_arrays(self):
        mesh = _mesh(firmware_traceroute_response=True)
        request = self._request(hops=0)
        request.route = []
        request.route_snr = []
        request.rx_snr = -3.5
        mesh._record_traceroute_hop(1, request)
        reply = mesh._perhaps_traceroute_reply(1, request)
        self.assertEqual(reply.route_snr, [-3.5])


if __name__ == "__main__":
    unittest.main()


class CalculatedLengths(unittest.TestCase):
    # Data serialisations using Routing's selected oneof and the firmware proof tag.
    ACK = bytes.fromhex("080512021800352a0000004801")
    PROVEN_ACK = bytes.fromhex("0805120c180022080000000000000000352a0000004801")
    NAK = bytes.fromhex("080512021823352a0000004801")
    PROVEN_NAK = bytes.fromhex("0805120c182322080000000000000000352a0000004801")
    HEARTBEAT = bytes.fromhex("08411207080222030884074801")

    def test_parser_defaults_off(self):
        self.assertFalse(C.build_parser(length_defaults="legacy").parse_args([]).firmware_lengths)
        self.assertTrue(C.build_parser(length_defaults="legacy").parse_args(["--firmware-lengths"]).firmware_lengths)

    def test_selected_routing_oneof_with_proof(self):
        self.assertEqual(routing_data_length(35, proof=True), len(self.PROVEN_NAK))

    def test_ack_size_and_proof(self):
        mesh = _mesh(firmware_lengths=True, firmware_pki_failure=True)
        request = M.Packet(42, 0, T.TEXT_MESSAGE_APP, 20, destination=1, want_ack=True)
        ack = mesh._perhaps_ack(1, request)
        self.assertEqual(ack.length, len(self.ACK))
        mesh.note_heard(1, 0).has_key = True
        ack = mesh._perhaps_ack(1, request)
        self.assertEqual(ack.length, len(self.PROVEN_ACK))

    def test_nak_size(self):
        mesh = _mesh(firmware_lengths=True, firmware_pki_failure=True)
        request = M.Packet(42, 0, T.TEXT_MESSAGE_APP, 20, destination=1)
        request.opaque = True
        sent = []
        mesh.on_originate = lambda node, p: sent.append(p)
        mesh._maybe_pki_failure(1, request)
        self.assertEqual(next(p for p in sent if p.kind == "nak").length, len(self.NAK))

    def test_ack_channel_fallback(self):
        mesh = _mesh(firmware_lengths=True, firmware_pki_failure=True)
        request = M.Packet(42, 0, T.TEXT_MESSAGE_APP, 20, destination=1, want_ack=True)
        request.channel = 8
        self.assertIsNone(mesh._perhaps_ack(1, request))
        mesh.note_heard(1, 0).has_key = True
        ack = mesh._perhaps_ack(1, request)
        self.assertTrue(ack.pki_encrypted)
        self.assertEqual(ack.length, len(self.PROVEN_ACK) + 12)

    def test_store_forward_heartbeat(self):
        mesh = _mesh(firmware_lengths=True)
        generator = T.Generator(mesh, random.Random(7), b"root")
        cls = T.Class("store_forward", 65, 1, 30, 0, 1.0)
        self.assertEqual(generator._size(cls), len(self.HEARTBEAT))
        self.assertEqual(generator.draw_length(cls, 0, random.Random(7)),
                         (len(self.HEARTBEAT), "calculated"))

    def test_status_beacon_and_map_keep_profile_sizes(self):
        generator = T.Generator(_mesh(firmware_lengths=True), random.Random(7), b"root")
        generator.configure_lengths({})
        for name, port, size in (("node_status", 36, 30), ("mesh_beacon", 37, 14),
                                 ("map_report", 73, 50)):
            cls = T.Class(name, port, 1, size, 0, 1.0, nolora=port == 73)
            self.assertEqual(generator.draw_length(cls, 0, random.Random(7)), (size, "fallback"))
