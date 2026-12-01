"""Fix 14 at the firmware's current behaviour: one refusal, one named ID, one peer's share.

Hand-computed from SfppExchange.cpp:431-441 and SfppFrame.cpp:211-276.
"""

import unittest

from . import bench

OBSERVER, PEER, OTHER = 4, 6, 9


def _campaign(*flags):
    return bench._campaign(
        "enum",
        "SHORT_FAST",
        1.0,
        1,
        60,
        extra=["--hole-ledger", "--window-hours", "24", "--mvp", *flags],
    )


class RefusedFrameStrike(unittest.TestCase):
    def _object(self, c, destination):
        obj = c.generator._make_object(
            0, c.mesh.new_packet_id(), 10, destination=destination
        )
        c.generator.objects[obj.message_hash] = obj
        return obj

    def _payload(self, obj, dst, declared=None):
        return {
            "src": PEER,
            "dst": dst,
            "hash": obj.message_hash if declared is None else declared,
            "index": 0,
            "total": 1,
            "part": obj.encrypted_bytes,
            "meta": True,
            "encap_to": obj.destination,
            "encap_from": obj.sender,
            "packet_id": obj.packet_id,
            "heard_ago_s": 0,
            "stamp": None,
        }

    def test_a_refusal_strikes_only_the_named_id_of_an_addressed_answer(self):
        c = _campaign()
        try:
            c.mesh.now = 1_000
            ledger = c._ledger_for(OBSERVER)
            named = self._object(c, 1234)
            other = self._object(c, 5678)
            named_sid = c._sid(named.message_hash)
            other_sid = c._sid(other.message_hash)
            ledger.note_hole(c.root_hash, named_sid, PEER, 0, c.mesh.now)
            ledger.note_hole(c.root_hash, other_sid, PEER, 0, c.mesh.now)

            # The frame went to somebody else: not an answer to us.
            c._offer_frame(OBSERVER, self._payload(named, OTHER))
            self.assertFalse(
                ledger.find(c.root_hash, named_sid).source(PEER)["struck"]
            )

            # Addressed to us, but we are not pulling from this peer.
            c._offer_frame(OBSERVER, self._payload(named, OBSERVER))
            self.assertFalse(
                ledger.find(c.root_hash, named_sid).source(PEER)["struck"]
            )

            # Addressed to us while the item pull is live: only the frame's own ID is struck.
            c.ledger_inflight[(OBSERVER, named_sid)] = {
                "peer": PEER,
                "deadline_ms": c.mesh.now + 60_000,
                "ids": 1,
                "pull": None,
            }
            c._offer_frame(OBSERVER, self._payload(named, OBSERVER))
            self.assertTrue(
                ledger.find(c.root_hash, named_sid).source(PEER)["struck"]
            )
            self.assertFalse(
                ledger.find(c.root_hash, other_sid).source(PEER)["struck"]
            )
        finally:
            c.close()

    def test_a_refusal_strikes_the_recomputed_not_the_declared_hash(self):
        c = _campaign()
        try:
            c.mesh.now = 1_000
            ledger = c._ledger_for(OBSERVER)
            right = self._object(c, 1234)
            declared = b"X" * 16
            right_sid = c._sid(right.message_hash)
            declared_sid = c._sid(declared)
            ledger.note_hole(c.root_hash, right_sid, PEER, 0, c.mesh.now)
            ledger.note_hole(c.root_hash, declared_sid, PEER, 0, c.mesh.now)
            c.ledger_inflight[(OBSERVER, right_sid)] = {
                "peer": PEER,
                "deadline_ms": c.mesh.now + 60_000,
                "ids": 1,
                "pull": None,
            }
            c._offer_frame(
                OBSERVER, self._payload(right, OBSERVER, declared=declared)
            )
            self.assertTrue(
                ledger.find(c.root_hash, right_sid).source(PEER)["struck"]
            )
            self.assertFalse(
                ledger.find(c.root_hash, declared_sid).source(PEER)["struck"]
            )
        finally:
            c.close()

    def test_a_listing_pull_alone_does_not_gate_a_refusal(self):
        c = _campaign()
        try:
            c.mesh.now = 1_000
            ledger = c._ledger_for(OBSERVER)
            obj = self._object(c, 1234)
            sid = c._sid(obj.message_hash)
            ledger.note_hole(c.root_hash, sid, PEER, 0, c.mesh.now)
            c.ledger_inflight[(OBSERVER, 0)] = {
                "peer": PEER,
                "deadline_ms": c.mesh.now + 60_000,
                "ids": 1,
                "pull": None,
            }
            c._ledger_strike_frame(OBSERVER, PEER, OBSERVER, obj.message_hash)
            self.assertFalse(
                ledger.find(c.root_hash, sid).source(PEER)["struck"]
            )
            c.ledger_inflight[(OBSERVER, sid)] = {
                "peer": PEER,
                "deadline_ms": c.mesh.now + 60_000,
                "ids": 1,
                "pull": None,
            }
            c._ledger_strike_frame(OBSERVER, PEER, OBSERVER, obj.message_hash)
            self.assertTrue(
                ledger.find(c.root_hash, sid).source(PEER)["struck"]
            )
        finally:
            c.close()

    def test_a_frame_older_than_the_window_is_dropped_before_the_refusal(self):
        # SfppExchange.cpp:427-429 returns on heardAgoS before the text refusal and its strike.
        c = _campaign()
        try:
            c.mesh.now = 1_000
            c.servers[OBSERVER].window_ms = 24 * 3600_000.0
            ledger = c._ledger_for(OBSERVER)
            obj = self._object(c, 1234)
            sid = c._sid(obj.message_hash)
            ledger.note_hole(c.root_hash, sid, PEER, 0, c.mesh.now)
            c.ledger_inflight[(OBSERVER, sid)] = {
                "peer": PEER,
                "deadline_ms": c.mesh.now + 60_000,
                "ids": 1,
                "pull": None,
            }
            payload = self._payload(obj, OBSERVER)
            payload["heard_ago_s"] = 25 * 3600
            refused = c.counters.frame_filing_refused
            c._offer_frame(OBSERVER, payload)
            self.assertFalse(
                ledger.find(c.root_hash, sid).source(PEER)["struck"]
            )
            self.assertEqual(c.counters.frame_filing_refused, refused)
            self.assertEqual(c.frame_slots[OBSERVER], {})
        finally:
            c.close()


class PerPeerSlots(unittest.TestCase):
    def test_a_peer_at_its_share_recycles_its_own_slot_not_the_oldest(self):
        c = _campaign("--archive-frame-slots", "4")
        try:
            c.mesh.now = 0
            c._frame_slot(OBSERVER, b"a1", 2, now=10, owner=PEER)
            c._frame_slot(OBSERVER, b"a2", 2, now=11, owner=PEER)
            c._frame_slot(OBSERVER, b"b1", 2, now=1, owner=OTHER)
            c._frame_slot(OBSERVER, b"c1", 2, now=2, owner=100)
            self.assertEqual(len(c.frame_slots[OBSERVER]), 4)

            c._frame_slot(OBSERVER, b"a3", 2, now=12, owner=PEER)
            keys = set(c.frame_slots[OBSERVER])
            self.assertNotIn(b"a1", keys)
            self.assertIn(b"a2", keys)
            self.assertIn(b"a3", keys)
            # The global oldest (b1) is another peer's below-share slot; it survives.
            self.assertIn(b"b1", keys)
            self.assertIn(b"c1", keys)
            self.assertEqual(
                sum(
                    1
                    for slot in c.frame_slots[OBSERVER].values()
                    if slot["owner"] == PEER
                ),
                2,
            )
        finally:
            c.close()


class PerNodeBodyCap(unittest.TestCase):
    def test_each_archive_splits_to_its_own_item_body_cap(self):
        c = _campaign("--mvp", "--frame-body-max-node", f"{OBSERVER}:64")
        try:
            c.mesh.now = 1_000
            obj = c.generator._make_object(
                0, c.mesh.new_packet_id(), 150
            )
            obj.stamp_ms = 0
            c.generator.objects[obj.message_hash] = obj
            for index in (OBSERVER, PEER):
                c.servers[index].held[obj.message_hash] = 1
            self.assertEqual(c.servers[OBSERVER].item_body_max, 64)
            self.assertEqual(c.servers[PEER].item_body_max, 166)

            def frames(server):
                got = []

                def fake(_server, _peer, _hash, _heard, _index, total, part, _meta, **_kw):
                    got.append((total, len(part)))

                original = c._send_frame
                c._send_frame = fake
                try:
                    c._send_object(server, OTHER, obj.message_hash)
                finally:
                    c._send_frame = original
                return got

            small = frames(c.servers[OBSERVER])
            big = frames(c.servers[PEER])
            self.assertTrue(small)
            self.assertTrue(big)
            self.assertEqual(len({total for total, _ in small}), 1)
            self.assertEqual(len({total for total, _ in big}), 1)
            self.assertGreater(small[0][0], big[0][0])
            self.assertLessEqual(max(length for _, length in small), 64)
            self.assertLessEqual(max(length for _, length in big), 150)
        finally:
            c.close()


if __name__ == "__main__":
    unittest.main()
