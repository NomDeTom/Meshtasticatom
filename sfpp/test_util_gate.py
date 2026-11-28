"""The SF++ utilisation gate: the hand-computed thresholds, deferral and refusal counts."""

import unittest
from unittest import mock

from . import bench
from . import utilgate as UG
from .campaign import Campaign, build_parser


def _campaign(extra=None):
    additions = ["--window-hours", "24", "--object-time", "stamped"]
    additions += list(extra or [])
    return bench._campaign("enum", "SHORT_FAST", 1.0, 3, 60, extra=additions)


def _set_channel(c, node, pct):
    """Set AirTime's six 10 s buckets so channelUtilizationPercent reads exactly `pct`."""
    radio = c.mesh.nodes[node]
    per_bucket = pct * 100.0
    radio.util_ring = [per_bucket] * 6
    radio.util_index = 0
    radio.util_epoch = c.mesh.now


def _set_air(c, node, pct):
    """Set AirTime's sixty 1 min buckets so utilizationTXPercent reads exactly `pct`."""
    radio = c.mesh.nodes[node]
    radio.tx_ring = [0.0] * 60
    radio.tx_ring[0] = pct * 36_000.0
    radio.tx_index = 0
    radio.tx_epoch = c.mesh.now


class Thresholds(unittest.TestCase):
    """25% for an advert, 40% for a frame, half the duty cycle for both."""

    def setUp(self):
        self.c = _campaign(["--util-gate"])
        self.server = next(iter(self.c.servers.values()))
        self.node = self.server.index

    def tearDown(self):
        self.c.close()

    def _advert(self):
        return self.c._sr_send(
            self.node,
            "sr:advert",
            {
                "src": self.node,
                "dst": None,
                "bucket": 0,
                "tip": -1,
                "sketch": None,
                "checksum": 0,
                "count": 0,
                "salt": 0,
                "members": set(),
            },
            18,
            polite=True,
        )

    def _frame(self):
        # Let anything already queued (an advert that was allowed) go out first. Count this node's
        # own SF++ transmit time, because a broadcast frame's relays are also transmissions.
        self.c.mesh.run(self.c.mesh.now + 5_000.0)
        before = self.c.mesh.sr_tx_airtime_ms_by_node[self.node]
        self.c._send_served(
            self.server, "sr:item_frame", {"src": self.node}, 80
        )
        self.c.mesh.run(self.c.mesh.now + 5_000.0)
        return self.c.mesh.sr_tx_airtime_ms_by_node[self.node] - before

    def test_above_polite_refuses_an_advert_but_serves_a_frame(self):
        _set_channel(self.c, self.node, 30.0)
        before = self.c.mesh.stats["transmissions"]
        self.assertFalse(self._advert())
        self.assertEqual(self.c.mesh.stats["transmissions"], before)
        self.assertGreater(self._frame(), 0)
        self.assertEqual(
            self.c.gate_refusals[self.node]["sr:advert"]["channel"], 1
        )
        self.assertEqual(self.c.gate_refusals[self.node].get("sr:item_frame"), None)

    def test_above_the_send_threshold_refuses_everything(self):
        _set_channel(self.c, self.node, 45.0)
        before = self.c.mesh.stats["transmissions"]
        self.assertFalse(self._advert())
        self.assertEqual(self._frame(), 0)
        self.assertEqual(self.c.mesh.stats["transmissions"], before)

    def test_recovers_below_the_thresholds(self):
        _set_channel(self.c, self.node, 45.0)
        self.assertFalse(self._advert())
        _set_channel(self.c, self.node, 10.0)
        self.assertTrue(self._advert())
        self.assertGreater(self._frame(), 0)

    def test_half_the_duty_cycle_closes_both_gates(self):
        # EU_868 is a 10% region here, so the air limit is 5% of the last hour.
        _set_channel(self.c, self.node, 5.0)
        _set_air(self.c, self.node, 6.0)
        self.assertFalse(self._advert())
        self.assertEqual(self._frame(), 0)
        self.assertEqual(
            self.c.gate_refusals[self.node]["sr:advert"]["air"], 1
        )
        _set_air(self.c, self.node, 4.0)
        self.assertTrue(self._advert())
        self.assertGreater(self._frame(), 0)

    def test_a_refused_frame_spends_no_serve_budget(self):
        _set_channel(self.c, self.node, 45.0)
        budget = list(self.server.pacer.times)
        self.assertEqual(self._frame(), 0)
        self.assertEqual(self.server.pacer.times, budget)
        _set_channel(self.c, self.node, 10.0)
        self.assertGreater(self._frame(), 0)
        self.assertEqual(len(self.server.pacer.times), len(budget) + 1)

    def test_refusals_are_counted_by_node_kind_and_reason(self):
        _set_channel(self.c, self.node, 45.0)
        self._advert()
        self._frame()
        counts = self.c.gate_refusals[self.node]
        self.assertEqual(counts["sr:advert"], {"channel": 1})
        self.assertEqual(counts["sr:item_frame"], {"channel": 1})


class Deferral(unittest.TestCase):
    """A refused exchange start waits for the drain tick and does not open the exchange."""

    def setUp(self):
        self.c = _campaign(["--util-gate"])
        self.server = next(iter(self.c.servers.values()))
        self.peer = next(i for i in self.c.servers if i != self.server.index)

    def tearDown(self):
        self.c.close()

    def test_a_gated_range_start_is_deferred_not_failed(self):
        _set_channel(self.c, self.server.index, 30.0)
        before = self.c.counters.range_requests
        self.c._start_window_range(self.server, self.peer, 0.0, 3_600_000.0, 4)
        state = self.c.range_state[self.server.index]
        self.assertIsNone(state["outstanding"])
        self.assertNotIn(
            self.server.index, self.c.window_exchange_deadline
        )
        self.assertEqual(self.c.counters.range_requests, before)
        self.assertEqual(self.c.gate_retries, 1)

        _set_channel(self.c, self.server.index, 10.0)
        self.c.mesh.run(self.c.mesh.now + UG.DRAIN_RETRY_MS + 1.0)
        self.assertIsNotNone(state["outstanding"])
        self.assertEqual(self.c.counters.range_requests, before + 1)
        self.assertIn(self.server.index, self.c.window_exchange_deadline)


class OffByDefault(unittest.TestCase):
    def test_the_gate_is_off_and_never_consulted(self):
        opts = build_parser().parse_args(
            ["--nodes", "8", "--area", "1000", "--servers", "1",
             "--protocol", "enum", "--hours", "0.2", "--no-charts"]
        )
        c = Campaign(opts, 5)
        try:
            with mock.patch.object(
                UG, "check", side_effect=AssertionError("gate consulted while off")
            ):
                c.run()
            self.assertFalse(c.util_gate)
            self.assertEqual(c.gate_refusals, {})
            self.assertEqual(c.gate_retries, 0)
        finally:
            c.close()


if __name__ == "__main__":
    unittest.main()
