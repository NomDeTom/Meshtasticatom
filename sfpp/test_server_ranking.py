"""The firmware's server ranking: demote after two strikes, decay, and lift on a filed pull.

Hand-computed from SfppHoleLedger's PeerRecord/rankedLoss and SfppExchange's endPull.
"""

import unittest

from . import bench
from .hole_ledger import HoleLedger

ROOT = b"root"
HOUR = 60 * 60 * 1000


class Demotion(unittest.TestCase):
    def _demoted(self):
        led = HoleLedger(mvp=True)
        led.set_peer_loss(10, 5, True, 5)
        led.note_peer_strike(10, 0)
        self.assertFalse(led.is_demoted(10, 0))
        led.note_peer_strike(10, 0)
        return led

    def test_two_strikes_demote_below_every_measured_loss(self):
        led = self._demoted()
        self.assertTrue(led.is_demoted(10, 0))
        self.assertEqual(led.ranked_loss(10, 0), 101)

    def test_a_served_pull_lifts_the_demotion(self):
        led = self._demoted()
        led.note_peer_served(10)
        self.assertFalse(led.is_demoted(10, 0))
        self.assertEqual(led.ranked_loss(10, 0), 5)

    def test_the_demotion_decays_with_the_strike_count(self):
        led = self._demoted()
        # One whole hour leaves one strike, below the two that demote.
        self.assertFalse(led.is_demoted(10, HOUR))
        self.assertEqual(led.ranked_loss(10, HOUR), 5)
        # A fresh strike at that hour leaves two again.
        led.note_peer_strike(10, HOUR)
        self.assertTrue(led.is_demoted(10, HOUR))
        self.assertEqual(led.ranked_loss(10, HOUR), 101)

    def test_a_demoted_peer_loses_to_any_measured_source(self):
        led = HoleLedger(mvp=True)
        led.set_peer_loss(10, 0, True, 5)
        led.note_peer_strike(10, 0)
        led.note_peer_strike(10, 0)
        led.set_peer_loss(20, 80, True, 5)
        led.note_hole(ROOT, 1, 10, 0, 0)
        led.note_hole(ROOT, 1, 20, 0, 0)
        self.assertEqual(led.next_due(0)["peer"], 20)


class Eviction(unittest.TestCase):
    def test_a_spent_and_demoted_record_survives_an_idle_one(self):
        led = HoleLedger(capacity=2, mvp=True)
        led.set_peer_loss(10, 5, True, 5)
        led.charge_peer(10, 0)
        led.note_peer_strike(10, 0)
        led.note_peer_strike(10, 0)
        led.set_peer_loss(20, 5, True, 5)
        led.set_peer_loss(30, 5, True, 5)
        peers = [record.peer for record in led.peers]
        self.assertIn(10, peers)
        self.assertNotIn(20, peers)
        self.assertIn(30, peers)


class Pull(unittest.TestCase):
    def test_a_pull_the_peer_filed_lifts_its_demotion(self):
        c = bench._campaign(
            "enum",
            "SHORT_FAST",
            0.1,
            1,
            60,
            extra=["--window-hours", "24", "--mvp"],
        )
        try:
            server = next(iter(c.servers.values()))
            peer = next(i for i in c.servers if i != server.index)
            ledger = c._ledger_for(server.index)
            ledger.set_peer_loss(peer, 5, True, 5)
            ledger.note_peer_strike(peer, c.mesh.now)
            ledger.note_peer_strike(peer, c.mesh.now)
            self.assertTrue(ledger.is_demoted(peer, c.mesh.now))
            token = c._ledger_pull_begin(server, peer, [7])
            record = c.ledger_pulls[token]
            record["by_peer"] = 1
            record["remaining"] = set()
            c._finish_pull(token)
            self.assertFalse(ledger.is_demoted(peer, c.mesh.now))
        finally:
            c.close()


if __name__ == "__main__":
    unittest.main()
