"""The firmware's serve budget: 30 frames in 10 min, shared round-robin with a fair share.

Hand-computed from SfppServe.cpp's serveBudgetAvailable and drainOneEnumFrame.
"""

import json
import unittest

from . import bench
from . import campaign_runner as CR
from .campaign import PER_PEER_SERVE_FRAMES, SERVE_WINDOW_FRAMES, SERVE_WINDOW_MS


def _campaign(*flags):
    return bench._campaign(
        "enum",
        "SHORT_FAST",
        0.1,
        1,
        60,
        extra=["--window-hours", "24", "--mvp", *flags],
    )


class Budget(unittest.TestCase):
    def setUp(self):
        self.c = _campaign()
        self.server = next(iter(self.c.servers.values()))
        self.c._tx_allowed = lambda *args, **kwargs: True
        self.sent = []

        def emit(src, kind, payload, length, dst=None, hop_limit=None, **kwargs):
            self.sent.append((kind, dst))
            return True

        self.c._emit_sr = emit
        self.c.mesh.now = 0.0

    def tearDown(self):
        self.c.close()

    def _enqueue(self, requester, count=1):
        for _ in range(count):
            self.c._queue_served_frame(
                self.server,
                requester,
                "sr:item_frame",
                {"src": self.server.index, "dst": requester},
                80,
                requester,
                None,
            )

    def _drain(self, now):
        self.c.mesh.now = now
        self.server.serve_drain_scheduled = False
        self.c._drain_serve_frame(self.server)

    def test_a_requester_gets_the_round_robin_or_its_fair_share_whichever_is_slower(self):
        self.assertEqual(self.c._per_requester_interval_ms(self.server), 20_000.0)
        self._enqueue(100)
        # Two requesters: 20 s x 2 = 40 s; fair share 15, so 600 s / 15 = 40 s.
        self.assertEqual(self.c._per_requester_interval_ms(self.server), 40_000.0)
        self._enqueue(200)
        # Three requesters: 20 s x 3 = 60 s; fair share 10, so 600 s / 10 = 60 s.
        self.assertEqual(self.c._per_requester_interval_ms(self.server), 60_000.0)

    def test_the_drain_round_robins_and_caps_each_requester_at_its_fair_share(self):
        self._enqueue(100, 20)
        self._enqueue(200, 20)
        for step in range(30):
            self._drain(step * 20_000.0)
        self.assertEqual(
            [dst for _, dst in self.sent], [100, 200] * 15
        )
        self.assertEqual(self.server.enum_serve_sent[100], 15)
        self.assertEqual(self.server.enum_serve_sent[200], 15)
        # A new 10-minute window gives each requester its share again.
        self._drain(600_000.0)
        self.assertEqual(self.sent[-1][1], 100)
        self.assertEqual(self.server.enum_serve_sent[100], 1)

    def test_thirty_frames_is_the_archive_ceiling_in_ten_minutes(self):
        self._enqueue(100, 40)
        for step in range(30):
            self._drain(step * 20_000.0)
        self.assertEqual(len(self.sent), 30)
        self.assertEqual(len(self.server.pacer.times), 30)
        # At 590 s the frame sent at 0 s is still inside the rolling window.
        self._drain(590_000.0)
        self.assertEqual(len(self.sent), 30)
        self.assertEqual(self.server.pacer.next_ready(590_000.0), 600_000.0)
        # At 600 s it has aged out, so one more may go.
        self._drain(600_000.0)
        self.assertEqual(len(self.sent), 31)

    def test_the_switch_lets_a_lone_requester_use_the_whole_window(self):
        self.c.opts.per_peer_serve_budget = True
        self._enqueue(100, 30)
        for step in range(30):
            self._drain(step * 20_000.0)
        self.assertEqual(len(self.sent), SERVE_WINDOW_FRAMES)
        self.assertEqual(self.c.counters.serve_peer_capped, 0)

    def test_the_switch_cuts_back_a_peer_when_a_second_requester_waits(self):
        self.c.opts.per_peer_serve_budget = True
        self._enqueue(100, 30)
        for step in range(18):
            self._drain(step * 20_000.0)
        self.assertEqual([dst for _, dst in self.sent].count(100), 18)
        self._enqueue(200, 5)
        for step in range(18, 23):  # stop once the second requester's five are served
            self._drain(step * 20_000.0)
        self.assertEqual([dst for _, dst in self.sent].count(100), 18)
        self.assertEqual([dst for _, dst in self.sent].count(200), 5)
        self.assertGreater(self.c.counters.serve_peer_capped, 0)

    def test_the_deficit_holds_a_peer_ahead_of_a_late_requester(self):
        self.c.opts.serve_deficit_burst = 1
        self._enqueue(100, 30)
        for step in range(5):
            self._drain(step * 20_000.0)
        self.assertEqual([dst for _, dst in self.sent].count(100), 5)
        self._enqueue(200, 5)
        for step in range(5, 10):
            self._drain(step * 20_000.0)
        tail = [dst for _, dst in self.sent][5:10]
        self.assertEqual(tail[:4], [200, 200, 200, 200])
        self.assertEqual(tail[4], 100)
        self.assertGreater(self.c.counters.serve_fair_deferred, 0)

    def test_an_empty_queue_keeps_the_item_count_until_the_window_rolls(self):
        self.c.opts.serve_deficit_burst = 1
        self._enqueue(100, 5)
        for step in range(5):
            self._drain(step * 20_000.0)
        self.assertEqual(self.server.enum_serve_items_sent.get(100), 5)
        self._drain(100_000.0)  # the queue is empty and removed ...
        self.assertEqual(self.server.enum_serve_items_sent.get(100), 5)  # ... but its share stays
        self._enqueue(100, 1)
        self._drain(120_000.0)
        self.assertEqual(self.server.enum_serve_items_sent.get(100), 6)

    def test_a_lone_requester_is_not_held_by_the_deficit(self):
        self.c.opts.serve_deficit_burst = 1
        self._enqueue(100, 30)
        for step in range(30):
            self._drain(step * 20_000.0)
        self.assertEqual(len(self.sent), SERVE_WINDOW_FRAMES)
        self.assertEqual(self.c.counters.serve_fair_deferred, 0)

    def test_a_refused_frame_spends_neither_the_budget_nor_the_fair_share(self):
        self.c._tx_allowed = lambda *args, **kwargs: False
        self._enqueue(100)
        self._drain(0.0)
        self.assertEqual(self.sent, [])
        self.assertEqual(len(self.server.enum_tx_queues[100]), 1)
        self.assertEqual(self.server.enum_serve_sent.get(100, 0), 0)
        self.assertEqual(self.server.pacer.times, [])
        # The refusal spent the drain slot, so the retry waits one interval.
        self.c._tx_allowed = lambda *args, **kwargs: True
        self._drain(0.0)
        self.assertEqual(self.sent, [])
        self._drain(20_000.0)
        self.assertEqual([dst for _, dst in self.sent], [100])
        self.assertEqual(len(self.server.pacer.times), 1)

    def test_a_requester_that_empties_is_added_back_for_later_frames(self):
        self._enqueue(100)
        self._enqueue(200)
        self._drain(0.0)
        self._drain(20_000.0)
        self.assertEqual([dst for _, dst in self.sent], [100, 200])
        # Both queues are empty, so the drain removes them from the order.
        self._drain(40_000.0)
        self.assertEqual(self.server.enum_queue_order, [])
        self._enqueue(100)
        self._drain(60_000.0)
        self.assertEqual(self.sent[-1], ("sr:item_frame", 100))

    def test_an_on_demand_pull_does_not_spend_the_serve_window(self):
        c = _campaign("--advert-arm", "W")
        try:
            server = next(iter(c.servers.values()))
            peer = next(i for i in c.servers if i != server.index)
            c._sr_send = lambda *args, **kwargs: True
            c._tx_allowed = lambda *args, **kwargs: True
            before = list(server.pacer.times)
            c._start_enum_pull(server, peer, 0, on_demand=True)
            self.assertEqual(server.pacer.times, before)
        finally:
            c.close()

    def test_the_queue_and_budget_stay_off_without_the_preset(self):
        c = bench._campaign(
            "enum",
            "SHORT_FAST",
            0.1,
            1,
            60,
            extra=["--window-hours", "24"],
        )
        try:
            server = next(iter(c.servers.values()))
            self.assertEqual(server.pacer.max_frames, 0)
            self.assertEqual(server.enum_tx_queues, {})
        finally:
            c.close()


class ServeBudgetSummary(unittest.TestCase):
    def test_metrics_of_surfaces_serve_peer_capped(self):
        metrics = CR.metrics_of({"sfpp": {"serve_peer_capped": 3}})
        self.assertEqual(metrics["serve_peer_capped"], 3)
        metrics = CR.metrics_of({"counters": {"serve_peer_capped": 4}})
        self.assertEqual(metrics["serve_peer_capped"], 4)

    def test_the_spec_rule_passes_on_the_on_counter(self):
        with open("sfpp/campaigns/serve-peer-budget.json", encoding="utf-8") as handle:
            spec = CR.normalize(json.load(handle))
        base = {
            "m13_tau90_s": 100.0,
            "m16_p90_s": 100.0,
            "m18_airtime_share": 0.5,
            "serve_peer_capped": 0,
        }
        on = dict(base, serve_peer_capped=2)
        decisions = CR.apply_rule(
            spec["rule"], {"busy": {"off": base, "serve-peer-budget": on}}
        )
        self.assertEqual(decisions[0]["decision"], "serve-peer-budget")
        decisions = CR.apply_rule(
            spec["rule"], {"busy": {"off": base, "serve-peer-budget": base}}
        )
        self.assertEqual(decisions[0]["decision"], "off")


if __name__ == "__main__":
    unittest.main()
