"""The not-held gate, the listing-too-large release and the advert-answer cooldown."""

import unittest

from . import bench

OBSERVER, PEER, OTHER = 4, 6, 9
CONTENT_CLASS_TEXT = 1


def _campaign(*flags):
    return bench._campaign(
        "enum",
        "SHORT_FAST",
        1.0,
        1,
        60,
        extra=["--mvp", "--hole-ledger", "--window-hours", "24", *flags],
    )


class NotHeld(unittest.TestCase):
    def test_only_an_id_in_this_peers_item_pull_is_struck(self):
        c = _campaign()
        try:
            c.mesh.now = 1_000.0
            ledger = c._ledger_for(OBSERVER)
            for sid in (7, 8):
                ledger.note_hole(c.root_hash, sid, PEER, 0, c.mesh.now)
            c.ledger_inflight[(OBSERVER, 7)] = {
                "peer": PEER,
                "deadline_ms": c.mesh.now + 60_000.0,
                "ids": 2,
                "pull": None,
            }
            c._recv_not_held(
                c.servers[OBSERVER],
                {
                    "src": PEER,
                    "dst": OBSERVER,
                    "content_class": CONTENT_CLASS_TEXT,
                    "ids": [7, 8],
                },
            )
            self.assertTrue(ledger.find(c.root_hash, 7).source(PEER)["struck"])
            self.assertFalse(ledger.find(c.root_hash, 8).source(PEER)["struck"])
        finally:
            c.close()

    def _listing_pull(self, c, peer=PEER):
        ledger = c._ledger_for(OBSERVER)
        ledger.note_hole(c.root_hash, 0, peer, 0, c.mesh.now)
        c.ledger_inflight[(OBSERVER, 0)] = {
            "peer": peer,
            "deadline_ms": c.mesh.now + 60_000.0,
            "ids": 1,
            "pull": None,
        }
        return ledger

    def test_listing_too_large_releases_the_listing(self):
        c = _campaign()
        try:
            c.mesh.now = 1_000.0
            ledger = self._listing_pull(c)
            c._recv_listing_too_large(
                c.servers[OBSERVER],
                {
                    "src": PEER,
                    "dst": OBSERVER,
                    "content_class": CONTENT_CLASS_TEXT,
                },
            )
            self.assertIsNone(ledger.find(c.root_hash, 0))
            self.assertNotIn((OBSERVER, 0), c.ledger_inflight)
        finally:
            c.close()

    def test_an_empty_not_held_does_not_release_the_listing(self):
        c = _campaign()
        try:
            c.mesh.now = 1_000.0
            ledger = self._listing_pull(c)
            c._recv_not_held(
                c.servers[OBSERVER],
                {
                    "src": PEER,
                    "dst": OBSERVER,
                    "content_class": CONTENT_CLASS_TEXT,
                    "ids": [],
                },
            )
            self.assertIsNotNone(ledger.find(c.root_hash, 0))
            self.assertIn((OBSERVER, 0), c.ledger_inflight)
        finally:
            c.close()

    def test_the_legacy_placeholder_without_ids_is_listing_too_large(self):
        c = _campaign()
        try:
            c.mesh.now = 1_000.0
            ledger = self._listing_pull(c)
            c._recv_request_done(
                c.mesh.nodes[OBSERVER],
                {
                    "src": PEER,
                    "dst": OBSERVER,
                    "content_class": CONTENT_CLASS_TEXT,
                },
            )
            self.assertIsNone(ledger.find(c.root_hash, 0))
        finally:
            c.close()

    def test_a_serve_once_skip_sends_no_not_held(self):
        c = _campaign("--serve-once", "skip")
        try:
            c.mesh.now = 1_000.0
            server = c.servers[OBSERVER]
            c._serve_once_decision = lambda *a, **k: "skip"
            sent = []
            c._send_served = (
                lambda srv, kind, payload, *a, **k: sent.append((kind, payload))
            )
            c._recv_item_request(
                server, {"src": PEER, "bucket": 0, "ids": [7]}
            )
            self.assertEqual(sent, [])
        finally:
            c.close()

    def test_a_full_requester_queue_gets_a_listing_too_large_reply(self):
        c = _campaign()
        try:
            c.mesh.now = 1_000.0
            server = c.servers[OBSERVER]
            for i in range(2):
                server.bucket[i.to_bytes(16, "little")] = 0
                server.held[i.to_bytes(16, "little")] = i + 1
            server.enum_tx_queues[PEER] = [{}] * 256
            c._listing_chunk_size = lambda: 1
            sent = []
            c._send_served = (
                lambda srv, kind, payload, *a, **k: sent.append((kind, payload))
            )
            c._recv_enum_request(
                server, {"src": PEER, "bucket": 0, "content_class": CONTENT_CLASS_TEXT}
            )
            self.assertEqual([kind for kind, _ in sent], ["sr:listing_too_large"])
        finally:
            c.close()

    def test_the_recovered_marker_takes_the_frames_verified_claim(self):
        c = _campaign()
        try:
            c.mesh.now = 1_000.0
            node = next(i for i in range(len(c.mesh.nodes)) if i not in c.servers)
            obj = c.generator._make_object(
                PEER, c.mesh.new_packet_id(), 10
            )
            obj.auth_class = "unsigned"  # ground truth is not what the marker carries
            c.generator.objects[obj.message_hash] = obj
            c._offer_frame(
                node,
                {
                    "src": PEER,
                    "hash": obj.message_hash,
                    "part": obj.encrypted_bytes,
                    "index": 0,
                    "total": 1,
                    "meta": True,
                    "heard_ago_s": 10,
                    "encap_to": obj.destination,
                    "encap_from": obj.sender,
                    "packet_id": obj.packet_id,
                    "stamp": None,
                    "origin_verified": True,
                },
            )
            self.assertTrue(c.recovered_deliveries[-1]["origin_verified"])
        finally:
            c.close()

    def test_a_delivered_recovery_carries_the_recovered_marker(self):
        c = _campaign()
        try:
            c.mesh.now = 1_000.0
            server = c.servers[OBSERVER]
            obj = c.generator._make_object(
                OBSERVER, c.mesh.new_packet_id(), 10
            )
            c.generator.objects[obj.message_hash] = obj
            c._file_bystander(
                OBSERVER,
                obj.message_hash,
                42,
                archive=server.index,
                origin_verified=True,
            )
            marker = c.recovered_deliveries[-1]
            self.assertEqual(marker["rx_time_ms"], 1_000.0)
            self.assertEqual(marker["age_s"], 42)
            self.assertEqual(marker["archive"], server.index)
            self.assertTrue(marker["origin_verified"])
            self.assertEqual(c._recovered_marker_report()["deliveries"], 1)
        finally:
            c.close()

    def test_a_listing_over_255_pages_gets_a_listing_too_large_reply(self):
        c = _campaign()
        try:
            c.mesh.now = 1_000.0
            server = c.servers[OBSERVER]
            for i in range(260):
                server.bucket[i.to_bytes(16, "little")] = 0
                server.held[i.to_bytes(16, "little")] = i + 1
            c._listing_chunk_size = lambda: 1
            sent = []
            c._send_served = (
                lambda srv, kind, payload, *a, **k: sent.append((kind, payload))
            )
            c._recv_enum_request(
                server, {"src": PEER, "bucket": 0, "content_class": CONTENT_CLASS_TEXT}
            )
            self.assertEqual([kind for kind, _ in sent], ["sr:listing_too_large"])
            self.assertNotIn("ids", sent[0][1])
        finally:
            c.close()

    def test_a_refusal_from_another_peer_does_not_release_the_listing(self):
        # SfppPuller.cpp:671-679 releases only the listing pull from the replying peer.
        c = _campaign()
        try:
            c.mesh.now = 1_000.0
            ledger = c._ledger_for(OBSERVER)
            ledger.note_hole(c.root_hash, 0, PEER, 0, c.mesh.now)
            c.ledger_inflight[(OBSERVER, 0)] = {
                "peer": PEER,
                "deadline_ms": c.mesh.now + 60_000.0,
                "ids": 1,
                "pull": None,
            }
            c._recv_not_held(
                c.servers[OBSERVER],
                {
                    "src": OTHER,
                    "dst": OBSERVER,
                    "content_class": CONTENT_CLASS_TEXT,
                    "ids": [],
                },
            )
            self.assertIsNotNone(ledger.find(c.root_hash, 0))
            self.assertIn((OBSERVER, 0), c.ledger_inflight)
        finally:
            c.close()

    def test_an_unknown_item_request_gets_a_not_held_reply(self):
        c = _campaign()
        try:
            c.mesh.now = 1_000.0
            server = c.servers[OBSERVER]
            sent = []
            c._send_served = (
                lambda srv, kind, payload, *a, **k: sent.append((kind, payload))
            )
            c._recv_item_request(
                server, {"src": PEER, "bucket": 0, "ids": [7]}
            )
            self.assertEqual([kind for kind, _ in sent], ["sr:not_held"])
            self.assertEqual(sent[0][1]["ids"], [7])
            self.assertEqual(sent[0][1]["dst"], PEER)
        finally:
            c.close()

    def test_a_not_held_id_leaves_the_peers_loss_sample(self):
        # SfppPuller.cpp:687-696 erases the ID from the pull and counts it in byOthers.
        c = _campaign()
        try:
            c.mesh.now = 1_000.0
            ledger = c._ledger_for(OBSERVER)
            for sid in (7, 8):
                ledger.note_hole(c.root_hash, sid, PEER, 0, c.mesh.now)
            token = 41
            c.ledger_pulls[token] = {
                "observer": OBSERVER,
                "peer": PEER,
                "listing": False,
                "expected": 2,
                "by_peer": 0,
                "by_others": 0,
                "rx": False,
                "remaining": {7, 8},
                "deadline_ms": c.mesh.now + 60_000.0,
            }
            for sid in (7, 8):
                c.ledger_inflight[(OBSERVER, sid)] = {
                    "peer": PEER,
                    "deadline_ms": c.mesh.now + 60_000.0,
                    "ids": 2,
                    "pull": token,
                }
            c._recv_not_held(
                c.servers[OBSERVER],
                {
                    "src": PEER,
                    "dst": OBSERVER,
                    "content_class": CONTENT_CLASS_TEXT,
                    "ids": [7],
                },
            )
            record = c.ledger_pulls[token]
            self.assertEqual(record["by_others"], 1)
            self.assertEqual(record["remaining"], {8})
            c._recv_not_held(
                c.servers[OBSERVER],
                {
                    "src": PEER,
                    "dst": OBSERVER,
                    "content_class": CONTENT_CLASS_TEXT,
                    "ids": [8],
                },
            )
            self.assertNotIn(token, c.ledger_pulls)
        finally:
            c.close()


class AdvertAnswerCooldown(unittest.TestCase):
    def test_the_cooldown_is_spent_only_when_the_answer_sends(self):
        c = _campaign()
        try:
            c.mesh.now = 1_000.0
            server = c.servers[OBSERVER]
            scheduled = []
            c.mesh.at = lambda when, fn: scheduled.append(fn)
            c._advert_send = lambda *args, **kwargs: False
            c._recv_advert_request(
                server,
                {"src": PEER, "dst": None, "content_class": CONTENT_CLASS_TEXT},
            )
            scheduled[-1]()
            self.assertIsNone(server.last_advert_answer_ms)

            scheduled.clear()
            c._advert_send = lambda *args, **kwargs: True
            c._recv_advert_request(
                server,
                {"src": PEER, "dst": None, "content_class": CONTENT_CLASS_TEXT},
            )
            scheduled[-1]()
            self.assertIsNotNone(server.last_advert_answer_ms)
        finally:
            c.close()


if __name__ == "__main__":
    unittest.main()
