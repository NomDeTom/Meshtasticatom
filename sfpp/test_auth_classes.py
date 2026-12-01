"""Authentication classes, the two held states, and the Strict sender's refusal.

Hand-computed from SfppExchange's sfppRecoveredAuthClass/sfppRecoveredState and the serve filter,
and Router::perhapsEncode's Strict refusal.
"""

import unittest

from . import bench, mesh as M

NOW_MS = 3_010_000.0


def _campaign(*flags, policy=None):
    extra = [
        "--window-hours",
        "24",
        "--object-time",
        "stamped",
        "--mvp",
        "--advert-arm",
        "W",
    ]
    if policy is not None:
        extra += ["--signing-policy-map", policy]
    extra += list(flags)
    return bench._campaign(
        "enum", "SHORT_FAST", 0.1, 1, 60, extra=extra
    )


class _Packet:
    def __init__(self, length, signed=False, aead=False):
        self.length = length
        self.xeddsa_signed = signed
        self.aead_channel = aead


class Capture(unittest.TestCase):
    def setUp(self):
        self.c = _campaign()
        self.c.mesh.now = NOW_MS
        self.server = next(iter(self.c.servers.values()))

    def tearDown(self):
        self.c.close()

    def test_each_live_capture_is_classed_as_the_firmware_classes_it(self):
        # signedDataFits: Data + 66 B signature + 16 B header <= 255, so length <= 173.
        self.assertEqual(self.c._live_auth_class(_Packet(100, signed=True)), "verified")
        self.assertEqual(self.c._live_auth_class(_Packet(100, aead=True)), "aead")
        self.assertEqual(self.c._live_auth_class(_Packet(100)), "unsigned")
        self.assertEqual(self.c._live_auth_class(_Packet(174)), "too_long")

    def test_a_recovered_object_is_classed_from_its_own_evidence(self):
        obj = self.c.generator._make_object(0, self.c.mesh.new_packet_id(), 10)
        obj.auth_class = "verified"
        self.assertEqual(self.c._recovered_auth_class(obj), "verified")
        obj.auth_class = "unsigned"
        self.assertEqual(self.c._recovered_auth_class(obj), "unsigned")


class States(unittest.TestCase):
    def _world(self, policy):
        c = _campaign()
        c.mesh.now = NOW_MS
        server = next(iter(c.servers.values()))
        c.mesh.nodes[server.index].signature_policy = M.SIGNATURE_POLICY_STRICT
        return c, server

    def _object(self, c, signed):
        obj = c.generator._make_object(0, c.mesh.new_packet_id(), 10)
        obj.signed = signed
        obj.auth_class = "verified" if signed else "unsigned"
        c.generator.objects[obj.message_hash] = obj
        return obj

    def test_a_strict_receiver_holds_an_unsigned_recovered_object(self):
        c, server = self._world("0:STRICT")
        try:
            obj = self._object(c, signed=False)
            c._store_reassembled(server, obj.message_hash, heard_ago_s=10)
            self.assertEqual(server.auth_class[obj.message_hash], "unsigned")
            self.assertEqual(server.auth_state[obj.message_hash], "held")
            self.assertEqual(c.counters.held_undispensable, 1)
        finally:
            c.close()

    def test_a_discarded_unattested_object_becomes_a_verified_hole(self):
        c, server = self._world("0:STRICT")
        try:
            c.hold_unattested = False
            obj = self._object(c, signed=False)
            c._store_reassembled(server, obj.message_hash, heard_ago_s=10)
            self.assertEqual(server.auth_state[obj.message_hash], "hole")
            self.assertEqual(c.counters.verified_hole, 1)
        finally:
            c.close()

    def test_a_signed_recovered_object_is_active_even_under_strict(self):
        c, server = self._world("0:STRICT")
        try:
            obj = self._object(c, signed=True)
            c._store_reassembled(server, obj.message_hash, heard_ago_s=10)
            self.assertEqual(server.auth_state[obj.message_hash], "active")
        finally:
            c.close()

    def test_a_verified_copy_upgrades_a_held_row(self):
        c, server = self._world("0:STRICT")
        try:
            obj = self._object(c, signed=False)
            c._store_reassembled(server, obj.message_hash, heard_ago_s=10)
            self.assertEqual(server.auth_state[obj.message_hash], "held")
            obj.signed = True
            obj.auth_class = "verified"
            c._store_reassembled(server, obj.message_hash, heard_ago_s=10)
            self.assertEqual(server.auth_state[obj.message_hash], "active")
            self.assertEqual(c.counters.auth_upgrades, 1)
        finally:
            c.close()


class Serving(unittest.TestCase):
    def setUp(self):
        self.c = _campaign()
        self.server = next(iter(self.c.servers.values()))
        self.c.mesh.nodes[self.server.index].signature_policy = (
            M.SIGNATURE_POLICY_STRICT
        )
        self.server.auth_state["h"] = "held"
        self.server.auth_state["hole"] = "hole"
        self.server.auth_state["active"] = "active"

    def tearDown(self):
        self.c.close()

    def test_a_held_row_is_served_to_a_zero_declaring_requester(self):
        self.server.peer_signature_overhead[100] = 0
        self.assertTrue(self.c._may_serve_row(self.server, "h", 100))
        self.assertTrue(self.c._may_serve_row(self.server, "active", 100))

    def test_a_held_row_is_withheld_from_a_signed_only_requester(self):
        self.server.peer_signature_overhead[200] = 66
        self.assertFalse(self.c._may_serve_row(self.server, "h", 200))
        self.assertEqual(self.c.counters.serve_withheld, 1)

    def test_a_held_row_is_withheld_when_the_requester_declared_nothing(self):
        self.assertFalse(self.c._may_serve_row(self.server, "h", 300))
        self.assertEqual(self.c.counters.serve_withheld, 1)

    def test_a_verified_hole_is_served_to_no_one(self):
        self.server.peer_signature_overhead[100] = 0
        self.assertFalse(self.c._may_serve_row(self.server, "hole", 100))
        self.assertFalse(self.c._may_serve_row(self.server, "hole", 300))


class StrictSender(unittest.TestCase):
    def setUp(self):
        self.c = _campaign()
        self.c.mesh.now = NOW_MS
        self.node = 0
        self.c.mesh.nodes[self.node].profile.signing = True

    def tearDown(self):
        self.c.close()

    def test_a_strict_sender_refuses_a_broadcast_it_cannot_sign(self):
        self.c.mesh.nodes[self.node].signature_policy = M.SIGNATURE_POLICY_STRICT
        # 174 B is the first length signedDataFits refuses (173 is the last that fits).
        self.assertIsNone(
            self.c.mesh.originate(self.node, 1, 174, kind="text", payload=b"x")
        )
        self.assertEqual(
            self.c.mesh.stats["packets_refused_too_large_strict"], 1
        )

    def test_a_balanced_sender_still_sends_an_unsigned_broadcast(self):
        self.c.mesh.nodes[self.node].signature_policy = M.SIGNATURE_POLICY_BALANCED
        packet = self.c.mesh.originate(self.node, 1, 174, kind="text", payload=b"x")
        self.assertIsNotNone(packet)
        self.assertFalse(packet.xeddsa_signed)

    def test_a_strict_sender_sends_a_unicast_too_large_to_sign_unsigned(self):
        # The firmware refuses only a broadcast; a NodeInfo unicast that cannot take a signature is
        # sent unsigned.
        self.c.mesh.nodes[self.node].signature_policy = M.SIGNATURE_POLICY_STRICT
        packet = self.c.mesh.originate(
            self.node,
            M.NODEINFO_PORTNUM,
            174,
            destination=1,
        )
        self.assertIsNotNone(packet)
        self.assertFalse(packet.xeddsa_signed)
        self.assertEqual(self.c.mesh.stats["packets_refused_too_large_strict"], 0)


class WithoutPreset(unittest.TestCase):
    def test_strict_auth_state_is_not_applied_without_the_preset(self):
        c = bench._campaign(
            "enum",
            "SHORT_FAST",
            0.1,
            1,
            60,
            extra=["--window-hours", "24", "--advert-arm", "W"],
        )
        try:
            c.mesh.now = NOW_MS
            server = next(iter(c.servers.values()))
            c.mesh.nodes[server.index].signature_policy = M.SIGNATURE_POLICY_STRICT
            obj = c.generator._make_object(0, c.mesh.new_packet_id(), 10)
            obj.signed = False
            obj.auth_class = "unsigned"
            c.generator.objects[obj.message_hash] = obj
            c._store_reassembled(server, obj.message_hash, heard_ago_s=10)
            self.assertEqual(server.auth_state.get(obj.message_hash, "active"), "active")
            self.assertTrue(c._may_serve_row(server, obj.message_hash, 300))
            self.assertEqual(c.counters.held_undispensable, 0)
        finally:
            c.close()


class FrameCap(unittest.TestCase):
    def test_the_preset_caps_the_item_frame_body_at_166_bytes(self):
        c = _campaign()
        try:
            self.assertEqual(c.frame_body_max, 166)
        finally:
            c.close()

    def test_without_the_preset_the_body_cap_still_168(self):
        c = bench._campaign(
            "enum",
            "SHORT_FAST",
            0.1,
            1,
            60,
            extra=["--window-hours", "24"],
        )
        try:
            self.assertEqual(c.frame_body_max, 168)
        finally:
            c.close()


class PerNodePolicy(unittest.TestCase):
    def test_a_policy_map_sets_one_node(self):
        c = _campaign(policy="1:STRICT,2:BALANCED")
        try:
            self.assertEqual(
                c.mesh.nodes[1].signature_policy, M.SIGNATURE_POLICY_STRICT
            )
            self.assertEqual(
                c.mesh.nodes[2].signature_policy, M.SIGNATURE_POLICY_BALANCED
            )
        finally:
            c.close()


if __name__ == "__main__":
    unittest.main()
