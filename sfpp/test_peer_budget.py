"""The firmware's per-peer request budget and strike decay, from SfppHoleLedger.

Hand-computed: 12 requests per 10 min, halved per recent strike to a floor of 1, one strike
decaying per whole hour with the fractional hour kept.
"""

import unittest

from . import bench
from .hole_ledger import HoleLedger

ROOT = b"root"


class Budget(unittest.TestCase):
    def _ledger(self):
        return HoleLedger(mvp=True)

    def test_twelve_requests_in_a_ten_minute_window(self):
        led = self._ledger()
        self.assertEqual(led.peer_budget_left(10, 0), 12)
        for used in range(1, 13):
            led.charge_peer(10, 0)
            self.assertEqual(led.peer_budget_left(10, 0), 12 - used)
        self.assertEqual(led.peer_budget_left(10, 599_999), 0)
        # The window rolls from its first charge.
        self.assertEqual(led.peer_budget_left(10, 600_000), 12)

    def test_a_float_clock_still_gives_an_integer_strike_count(self):
        led = self._ledger()
        led.note_peer_strike(10, 0.0)
        led.note_peer_strike(10, 0.0)
        self.assertEqual(led.peer_budget_left(10, 0.0), 3)
        self.assertEqual(led.decayed_strikes(10, 3_600_000.0), 1)

    def test_a_strike_halves_the_budget_to_a_floor_of_one(self):
        led = self._ledger()
        led.note_peer_strike(10, 0)
        self.assertEqual(led.peer_budget_left(10, 0), 6)
        led.note_peer_strike(10, 0)
        self.assertEqual(led.peer_budget_left(10, 0), 3)
        led.note_peer_strike(10, 0)
        self.assertEqual(led.peer_budget_left(10, 0), 1)
        led.note_peer_strike(10, 0)
        self.assertEqual(led.peer_budget_left(10, 0), 1)

    def test_strikes_decay_one_per_hour_and_keep_the_fraction(self):
        led = self._ledger()
        led.note_peer_strike(10, 0)
        led.note_peer_strike(10, 30 * 60_000)
        self.assertEqual(led.decayed_strikes(10, 30 * 60_000), 2)
        # 90 min after the first strike: one whole hour has decayed, and the hour starts then.
        led.note_peer_strike(10, 90 * 60_000)
        self.assertEqual(led.decayed_strikes(10, 90 * 60_000), 2)
        # 30 min later: no further whole hour since the carried start at 60 min.
        self.assertEqual(led.decayed_strikes(10, 120 * 60_000), 1)
        # One more strike at 120 min leaves two, decaying from 120 min.
        led.note_peer_strike(10, 120 * 60_000)
        self.assertEqual(led.decayed_strikes(10, 179 * 60_000), 2)
        self.assertEqual(led.decayed_strikes(10, 180 * 60_000), 1)

    def test_a_hole_waits_while_every_source_is_out_of_budget(self):
        led = self._ledger()
        led.note_hole(ROOT, 1, 10, 100, 0)
        led.note_hole(ROOT, 2, 20, 10, 0)
        for _ in range(12):
            led.charge_peer(10, 0)
        # Peer 10 is older but out of budget; the newer peer 20 is asked instead.
        due = led.next_due(0)
        self.assertEqual((due["sid"], due["peer"]), (2, 20))
        self.assertEqual(led.find(ROOT, 1).state, "open")
        self.assertIsNone(led.next_due(0))
        # The window rolls and the waiting hole is due again.
        due = led.next_due(600_000)
        self.assertEqual((due["sid"], due["peer"]), (1, 10))

    def test_a_hole_with_no_unstruck_source_is_quarantined(self):
        led = self._ledger()
        led.note_hole(ROOT, 1, 10, 0, 0)
        led.strike(ROOT, 1, 10, 0)
        self.assertTrue(led.quarantined(ROOT, 1))


class Charge(unittest.TestCase):
    def test_a_refused_pull_does_not_spend_the_peer_budget(self):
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
            ledger.note_hole(c.root_hash, 7, peer, 0, c.mesh.now)
            radio = c.mesh.nodes[server.index]
            radio.util_ring = [4500.0] * 6
            radio.util_index = 0
            radio.util_epoch = c.mesh.now
            c._ledger_tick()
            self.assertIsNone(ledger._find_peer(peer))
            self.assertEqual(ledger.peer_budget_left(peer, c.mesh.now), 12)
            radio.util_ring = [500.0] * 6
            radio.util_epoch = c.mesh.now
            c._ledger_tick()
            self.assertEqual(ledger.peer_budget_left(peer, c.mesh.now), 11)
        finally:
            c.close()


if __name__ == "__main__":
    unittest.main()
