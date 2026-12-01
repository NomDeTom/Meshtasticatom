"""A listing page from a busy source counts as progress on an item pull (156fc9a6e)."""

import unittest

from . import bench
from .hole_ledger import IN_FLIGHT

OBSERVER, PEER, OTHER = 4, 6, 9


def _campaign():
    return bench._campaign(
        "enum",
        "SHORT_FAST",
        1.0,
        1,
        60,
        extra=["--mvp", "--hole-ledger"],
    )


class BusySourceListing(unittest.TestCase):
    def test_a_listing_to_another_requester_extends_the_item_pull(self):
        c = _campaign()
        try:
            c.mesh.now = 1_000.0
            ledger = c._ledger_for(OBSERVER)
            sid = 7
            ledger.note_hole(c.root_hash, sid, PEER, 0, c.mesh.now)
            self.assertEqual(ledger.next_due(c.mesh.now)["sid"], sid)
            c.ledger_inflight[(OBSERVER, sid)] = {
                "peer": PEER,
                "deadline_ms": c.mesh.now + 1_000.0,
                "ids": 1,
                "pull": None,
            }
            c._handle_sr(
                c.mesh.nodes[OBSERVER],
                "sr:enum_provide",
                {"src": PEER, "dst": OTHER, "bucket": 0, "ids": []},
                hops=1,
            )
            self.assertGreater(
                c.ledger_inflight[(OBSERVER, sid)]["deadline_ms"],
                c.mesh.now + 1_000.0,
            )
            # Reliability still counts only a filled item, not the page.
            self.assertEqual(ledger.find(c.root_hash, sid).state, IN_FLIGHT)
        finally:
            c.close()

    def test_a_range_reply_to_another_requester_extends_the_item_pull(self):
        c = _campaign()
        try:
            c.mesh.now = 1_000.0
            ledger = c._ledger_for(OBSERVER)
            sid = 7
            ledger.note_hole(c.root_hash, sid, PEER, 0, c.mesh.now)
            self.assertEqual(ledger.next_due(c.mesh.now)["sid"], sid)
            c.ledger_inflight[(OBSERVER, sid)] = {
                "peer": PEER,
                "deadline_ms": c.mesh.now + 1_000.0,
                "ids": 1,
                "pull": None,
            }
            c._handle_sr(
                c.mesh.nodes[OBSERVER],
                "sr:range_reply",
                {"src": PEER, "dst": OTHER, "requester": OTHER, "ids": []},
                hops=1,
            )
            self.assertGreater(
                c.ledger_inflight[(OBSERVER, sid)]["deadline_ms"],
                c.mesh.now + 1_000.0,
            )
        finally:
            c.close()


if __name__ == "__main__":
    unittest.main()
