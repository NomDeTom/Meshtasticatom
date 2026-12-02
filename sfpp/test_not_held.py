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

    def test_a_refusal_with_no_ids_releases_the_listing(self):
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
                    "src": PEER,
                    "dst": OBSERVER,
                    "content_class": CONTENT_CLASS_TEXT,
                    "ids": [],
                },
            )
            self.assertIsNone(ledger.find(c.root_hash, 0))
            self.assertNotIn((OBSERVER, 0), c.ledger_inflight)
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
