"""The SF++ utilisation gate: the hand-computed thresholds, deferral and refusal counts."""

import json
import tempfile
import unittest
from unittest import mock

from . import bench
from . import scorecard as SC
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
        # A refused send spends its drain slot, so the next attempt waits one interval.
        self.server.pacer.last_ms = None
        self.assertGreater(self._frame(), 0)

    def test_a_refused_frame_spends_no_serve_budget(self):
        _set_channel(self.c, self.node, 45.0)
        budget = list(self.server.pacer.times)
        self.assertEqual(self._frame(), 0)
        self.assertEqual(self.server.pacer.times, budget)
        _set_channel(self.c, self.node, 10.0)
        # The refusal spent the drain slot; let one interval pass before the next send.
        self.server.pacer.last_ms = None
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


class FailedPullGate(unittest.TestCase):
    """The failed-pull start is polite at the send, not 40% when the entry is queued."""

    def setUp(self):
        self.c = _campaign(["--util-gate", "--pull-retry"])
        self.server = next(iter(self.c.servers.values()))
        self.peer = next(i for i in self.c.servers if i != self.server.index)
        self.key = (self.peer, 0)

    def tearDown(self):
        self.c.close()

    def test_a_start_between_25_and_40_is_refused_then_retried(self):
        _set_channel(self.c, self.server.index, 30.0)
        before = self.c.counters.enum_retries
        self.c._queue_failed_pull(self.server, self.peer, 0)
        self.assertNotIn(self.key, self.server.failed_pulls)
        self.assertEqual(self.c.counters.enum_retries, before)
        self.assertEqual(
            self.c.gate_refusals[self.server.index]["sr:enum_request"]["channel"], 1
        )
        self.assertEqual(self.c.gate_retries, 1)

        _set_channel(self.c, self.server.index, 10.0)
        self.c.mesh.run(self.c.mesh.now + UG.DRAIN_RETRY_MS + 1.0)
        self.assertIn(self.key, self.server.failed_pulls)
        self.assertEqual(self.server.failed_pulls[self.key]["attempts"], 1)
        self.assertEqual(self.c.counters.enum_retries, before + 1)


class GateOffCounters(unittest.TestCase):
    """A listen-only archive counted its adverts before 1.56.0 and still does with the gate off."""

    def test_listen_only_archive_counts_a_refused_advert_with_the_gate_off(self):
        c = bench._campaign(
            "enum",
            "SHORT_FAST",
            1.0,
            3,
            60,
            extra=[
                "--window-hours",
                "24",
                "--object-time",
                "stamped",
                "--listen-only-archives",
                "1",
            ],
        )
        try:
            self.assertFalse(c.util_gate)
            bench._preload(c, 1)
            node = next(iter(c.listen_only))
            server = c.servers[node]
            before = (
                c.counters.adverts,
                c.counters.advert_bytes,
                c.counters.advert_bytes_d22,
                c.counters.whole_window_adverts,
            )
            c._advertise_whole_window(server)
            after = (
                c.counters.adverts,
                c.counters.advert_bytes,
                c.counters.advert_bytes_d22,
                c.counters.whole_window_adverts,
            )
            self.assertEqual(after[0], before[0] + 1)
            self.assertGreater(after[1] - before[1], 0)
            self.assertGreater(after[2] - before[2], 0)
            self.assertEqual(after[3], before[3] + 1)
        finally:
            c.close()


class ArchiveClosedShare(unittest.TestCase):
    def test_the_archive_share_is_reported_beside_all_nodes(self):
        view = {"nodes": 5, "archives": [0, 1]}
        samples = {
            "chutil": [[50.0, 50.0], [50.0, 50.0], [0.0, 0.0], [0.0, 0.0], [0.0, 0.0]],
            "tx": [[0.0, 0.0] for _ in range(5)],
            "tx_ms": [0.0] * 5,
            "sfpp_tx_ms": [0.0] * 5,
            "duty_blocked": [0] * 5,
            "duty_cycle_percent": 100.0,
        }
        summary = SC.node_cost(view, samples)["summary"]
        self.assertAlmostEqual(summary["polite_closed_mean"], 0.4)
        self.assertAlmostEqual(summary["polite_closed_archive_mean"], 1.0)
        self.assertAlmostEqual(summary["send_closed_mean"], 0.4)
        self.assertAlmostEqual(summary["send_closed_archive_mean"], 1.0)


class GatePairing(unittest.TestCase):
    """M19 pairs a gated arm with the same seed's ungated run, not with itself."""

    def _result(self, gate, seed=1):
        return {
            "sim_version": "1.56.1",
            "scenario": "T2",
            "preset": "NARROW_SLOW",
            "seed": seed,
            "region": "EU_N_868",
            "hours": 24.0,
            "preload_buckets": 8,
            "n": 10,
            "arm": "enum",
            "provide_transport": "broadcast",
            "util_gate": gate,
            "inputs": {
                "topology_file": {"path": "/t", "sha256": "a", "bytes": 1},
                "replay_texts": {"path": "/r", "sha256": "b", "bytes": 2},
            },
            "roles": {"archives": [0]},
            "scorecard": {
                "archive_coverage": {
                    "held": {
                        "mean": 0.80 if gate else 0.77,
                        "p10": 0.78 if gate else 0.75,
                    },
                    "ceiling": 0.90 if gate else 0.88,
                },
                "session_catchup": [
                    {
                        "tau_50_s": 500.0 if gate else 400.0,
                        "tau_90_s": 500.0 if gate else 400.0,
                        "tau_100_s": 700.0 if gate else 600.0,
                    }
                ],
                "repair_lag": {
                    "packet": {"p90_s": 200.0 if gate else 100.0},
                    "session": {"p90_s": 0.0},
                },
                "airtime": {"per_node": {"sfpp_s": [100.0 if gate else 90.0]}},
                "node_cost": {
                    "summary": {
                        "polite_closed_archive_mean": 0.2 if gate else 0.0,
                        "send_closed_archive_mean": 0.05 if gate else 0.0,
                    }
                },
            },
        }

    def test_the_arms_do_not_pool_and_the_paired_change_is_computed(self):
        with tempfile.TemporaryDirectory() as directory:
            for name, gate in (("gated", True), ("ungated", False)):
                with open(f"{directory}/{name}.json", "w", encoding="utf-8") as handle:
                    json.dump(self._result(gate), handle)
            groups = SC.paired_groups(directory)
            self.assertEqual(len(groups), 2)
            gated = next(
                group for group in groups.values()
                if group["on"][0]["result"]["util_gate"]
            )
            self.assertIsNotNone(gated["gate_controls"][1])
            summary = SC.paired_summary(groups)
            self.assertEqual(len(summary), 2)
            label = next(name for name, rows in summary.items() if rows["gate"])
            effect = summary[label]["gate_effect"]
            self.assertAlmostEqual(effect["m15_held_mean"]["mean"], 0.03)
            self.assertAlmostEqual(effect["m13_tau90_s"]["mean"], 100.0)
            self.assertAlmostEqual(effect["m16_packet_p90_s"]["mean"], 100.0)
            self.assertAlmostEqual(effect["m3_sfpp_s"]["mean"], 10.0)
            self.assertAlmostEqual(
                effect["m19_polite_closed_archive"]["mean"], 0.2
            )


if __name__ == "__main__":
    unittest.main()


class RetryCadence(unittest.TestCase):
    """A refused send is retried one drain interval later, not a hardcoded 20 s."""

    def test_the_retry_follows_the_pacer_interval(self):
        c = _campaign(["--util-gate", "--pacer-interval-s", "5"])
        try:
            server = next(iter(c.servers.values()))
            now = c.mesh.now
            c._gate_retry(lambda: None, server)
            self.assertEqual(c.gate_retries, 1)
            self.assertEqual(c.mesh._queue[0][0], now + 5_000.0)
        finally:
            c.close()

    def test_the_default_is_still_twenty_seconds(self):
        c = _campaign(["--util-gate"])
        try:
            server = next(iter(c.servers.values()))
            now = c.mesh.now
            c._gate_retry(lambda: None, server)
            self.assertEqual(c.mesh._queue[0][0], now + UG.DRAIN_RETRY_MS)
        finally:
            c.close()


class GateAtTheSend(unittest.TestCase):
    """A frame accepted when it is queued is still refused when the channel fills before it goes."""

    def setUp(self):
        self.c = _campaign(["--util-gate", "--pacer-interval-s", "20"])
        self.server = next(iter(self.c.servers.values()))
        self.node = self.server.index

    def tearDown(self):
        self.c.close()

    def test_a_paced_frame_is_gated_when_it_leaves_not_when_it_is_queued(self):
        # Open when the frame is queued, closed by the time it leaves one interval later.
        _set_channel(self.c, self.node, 5.0)
        _set_air(self.c, self.node, 0.0)
        self.server.pacer.last_ms = self.c.mesh.now + 20_000.0
        before = self.c.mesh.sr_tx_airtime_ms_by_node[self.node]
        self.c._send_served(
            self.server, "sr:item_frame", {"src": self.node}, 80
        )
        self.c.mesh.at(
            self.c.mesh.now + 10_000.0,
            lambda: _set_air(self.c, self.node, 6.0),
        )
        self.c.mesh.run(self.c.mesh.now + 20_001.0)
        self.assertEqual(
            self.c.mesh.sr_tx_airtime_ms_by_node[self.node], before
        )
        self.assertGreaterEqual(
            self.c.gate_refusals[self.node]["sr:item_frame"]["air"], 1
        )


class RangeArmDeferral(unittest.TestCase):
    """A refused range-arm request is deferred, not dropped."""

    def test_a_refused_probe_is_retried_at_the_drain(self):
        c = _campaign(["--util-gate", "--range-arm", "B"])
        try:
            server = next(iter(c.servers.values()))
            node = server.index
            _set_channel(c, node, 45.0)
            state = {
                "node": node,
                "t0": 0.0,
                "t1": 3_600_000.0,
                "probes": [next(i for i in c.servers if i != node)],
                "probe_idx": 0,
                "outstanding": None,
                "queue": [],
                "target": None,
                "retried": False,
                "probe_c": 4,
            }
            c.range_state[node] = state
            before = c.counters.range_requests
            c._range_probe_next(state)
            self.assertIsNone(state["outstanding"])
            self.assertEqual(c.counters.range_requests, before)
            _set_channel(c, node, 10.0)
            c.mesh.run(c.mesh.now + UG.DRAIN_RETRY_MS + 1.0)
            self.assertIsNotNone(state["outstanding"])
            self.assertEqual(c.counters.range_requests, before + 1)
        finally:
            c.close()


class EnumSingleRetry(unittest.TestCase):
    """A refused enum item request is left to the gate retry, not registered for a second one."""

    def test_a_refused_item_request_does_not_register_the_normal_retry(self):
        c = _campaign(["--util-gate"])
        try:
            server = next(iter(c.servers.values()))
            peer = next(i for i in c.servers if i != server.index)
            _set_channel(c, server.index, 45.0)
            c._recv_enum_provide(
                server,
                {
                    "src": peer,
                    "bucket": 0,
                    "ids": [1],
                    "hashes": [b"h" * 32],
                    "stamps": [None],
                    "salt": 0,
                },
            )
            self.assertNotIn((peer, 0), server.enum_pending_items)
            self.assertEqual(c.gate_retries, 1)
        finally:
            c.close()


class DutyOverride(unittest.TestCase):
    """--duty-cycle-percent is the firmware's override_duty_cycle: the air gate is bypassed."""

    def test_an_explicit_duty_percentage_bypasses_the_air_gate(self):
        c = _campaign(["--util-gate", "--duty-cycle-percent", "50"])
        try:
            server = next(iter(c.servers.values()))
            node = server.index
            _set_channel(c, node, 5.0)
            # 30% of the last hour is above half of 50%, but the override still lets it out.
            _set_air(c, node, 30.0)
            self.assertTrue(
                c._sr_send(
                    node,
                    "sr:advert",
                    {"src": node, "dst": None, "bucket": 0, "sketch": None,
                     "checksum": 0, "count": 0, "salt": 0, "members": set()},
                    18,
                    polite=True,
                )
            )
        finally:
            c.close()


class LedgerRefusedPull(unittest.TestCase):
    """A gate-refused ledger pull is released: the hole stays due and the attempt is not counted."""

    def test_a_refused_item_request_leaves_the_hole_open_and_due(self):
        c = _campaign(["--mvp"])
        try:
            server = next(iter(c.servers.values()))
            peer = next(i for i in c.servers if i != server.index)
            ledger = c._ledger_for(server.index)
            ledger.note_hole(c.root_hash, 7, peer, 0, c.mesh.now)
            _set_channel(c, server.index, 45.0)
            c._ledger_tick()
            hole = ledger.find(c.root_hash, 7)
            self.assertEqual(hole.state, "open")
            self.assertEqual(hole.attempts, 0)
            self.assertNotIn((server.index, 7), c.ledger_inflight)
            _set_channel(c, server.index, 10.0)
            c.mesh.run(c.mesh.now + c.ledger_tick_ms + 1.0)
            self.assertEqual(ledger.find(c.root_hash, 7).state, "in_flight")
            self.assertIn((server.index, 7), c.ledger_inflight)
        finally:
            c.close()
