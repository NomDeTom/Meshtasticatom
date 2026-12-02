"""The hole ledger's rules, transcribed from SfppHoleLedger.{h,cpp} at 0f7d47855."""

import unittest

from .hole_ledger import (
    BASE_BACKOFF_MS,
    IN_FLIGHT,
    MAX_BACKOFF_MS,
    OPEN,
    QUARANTINED,
    HoleLedger,
    LedgerStore,
)

ROOT = b"root"


class HoleLedgerRules(unittest.TestCase):
    def _ledger(self, **kwargs):
        return HoleLedger(**kwargs)

    def test_backoff_doubles_from_thirty_seconds_to_the_two_hour_cap(self):
        led = self._ledger()
        led.note_hole(ROOT, 1, 10, 0, 0)
        now = 0
        delays = []
        for _ in range(12):
            due = led.next_due(now)
            self.assertIsNotNone(due)
            led.failed(ROOT, 1, now)
            hole = led.find(ROOT, 1)
            delays.append(hole.next_retry_ms - now)
            now = hole.next_retry_ms
        self.assertEqual(delays[0], BASE_BACKOFF_MS)
        self.assertEqual(delays[1], 2 * BASE_BACKOFF_MS)
        self.assertEqual(delays[2], 4 * BASE_BACKOFF_MS)
        self.assertEqual(delays[-1], MAX_BACKOFF_MS)
        self.assertTrue(all(a <= b for a, b in zip(delays, delays[1:])))

    def test_one_request_in_flight_per_hole(self):
        led = self._ledger()
        led.note_hole(ROOT, 1, 10, 0, 0)
        first = led.next_due(0)
        self.assertEqual(first["sid"], 1)
        self.assertIsNone(led.next_due(0))
        led.filled(ROOT, 1)
        self.assertEqual(led.size(), 0)

    def test_the_oldest_due_hole_is_served_first(self):
        led = self._ledger()
        led.note_hole(ROOT, 1, 10, 10, 0)
        led.note_hole(ROOT, 2, 10, 20, 0)
        self.assertEqual(led.next_due(0)["sid"], 2)
        self.assertEqual(led.next_due(0)["sid"], 1)

    def test_the_source_asked_least_is_chosen(self):
        led = self._ledger()
        led.note_hole(ROOT, 1, 10, 0, 0)
        led.note_hole(ROOT, 1, 20, 0, 0)
        self.assertEqual(led.next_due(0)["peer"], 10)
        led.failed(ROOT, 1, 0)
        self.assertEqual(led.next_due(BASE_BACKOFF_MS)["peer"], 20)

    def test_an_advert_adds_a_source_without_resetting_the_backoff(self):
        led = self._ledger()
        led.note_hole(ROOT, 1, 10, 0, 0)
        led.next_due(0)
        led.failed(ROOT, 1, 0)
        horizon = led.find(ROOT, 1).next_retry_ms
        led.note_hole(ROOT, 1, 20, 0, 10_000)
        self.assertEqual(led.find(ROOT, 1).next_retry_ms, horizon)
        self.assertIsNone(led.next_due(horizon - 1))
        self.assertIsNotNone(led.next_due(horizon))

    def test_a_hole_is_dropped_only_when_its_object_ages_past_the_window(self):
        led = self._ledger(max_backoff_ms=1000)
        led.note_hole(ROOT, 1, 10, 0, 0)
        now = 0
        for _ in range(20):
            led.next_due(now)
            led.failed(ROOT, 1, now)
            now = led.find(ROOT, 1).next_retry_ms
        self.assertIsNotNone(led.find(ROOT, 1))
        led.expire(60_000, 60)
        self.assertIsNotNone(led.find(ROOT, 1))
        led.expire(61_000, 60)
        self.assertIsNone(led.find(ROOT, 1))

    def test_all_sources_struck_quarantines_the_hole(self):
        led = self._ledger()
        led.note_hole(ROOT, 1, 10, 0, 0)
        led.note_hole(ROOT, 1, 20, 0, 0)
        led.strike(ROOT, 1, 10, 0)
        self.assertFalse(led.quarantined(ROOT, 1))
        led.strike(ROOT, 1, 20, 0)
        self.assertTrue(led.quarantined(ROOT, 1))
        self.assertEqual(led.find(ROOT, 1).state, QUARANTINED)
        self.assertIsNone(led.next_due(10**9))

    def test_a_new_source_revives_a_quarantined_hole_once(self):
        led = self._ledger()
        led.note_hole(ROOT, 1, 10, 0, 0)
        led.strike(ROOT, 1, 10, 0)
        self.assertTrue(led.quarantined(ROOT, 1))
        led.note_hole(ROOT, 1, 20, 0, 50_000)
        hole = led.find(ROOT, 1)
        self.assertEqual(hole.state, OPEN)
        self.assertTrue(hole.revived)
        self.assertEqual(hole.next_retry_ms, 50_000 + BASE_BACKOFF_MS)
        led.strike(ROOT, 1, 20, 100_000)
        self.assertTrue(led.quarantined(ROOT, 1))
        led.note_hole(ROOT, 1, 30, 0, 200_000)
        self.assertTrue(led.quarantined(ROOT, 1))

    def test_a_full_ledger_evicts_the_oldest_quarantined_hole_first(self):
        led = self._ledger(capacity=2)
        led.note_hole(ROOT, 1, 10, 10, 0)
        led.note_hole(ROOT, 2, 10, 20, 0)
        led.strike(ROOT, 1, 10, 0)
        led.strike(ROOT, 2, 10, 0)
        led.note_hole(ROOT, 3, 10, 0, 0)
        self.assertIsNotNone(led.find(ROOT, 1))
        self.assertIsNone(led.find(ROOT, 2))
        self.assertIsNotNone(led.find(ROOT, 3))


    def test_a_new_hole_can_be_delayed_without_moving_first_seen(self):
        led = self._ledger()
        led.note_hole(ROOT, 1, 10, 7, 1000, delay_ms=50_000)
        hole = led.find(ROOT, 1)
        self.assertEqual(hole.first_seen_ms, 1000)
        self.assertEqual(hole.next_retry_ms, 51_000)
        self.assertIsNone(led.next_due(50_999))
        self.assertIsNotNone(led.next_due(51_000))

    def test_has_holes_from_counts_open_and_in_flight_but_not_quarantined(self):
        led = self._ledger()
        led.note_hole(ROOT, 1, 10, 0, 0)
        self.assertTrue(led.has_holes_from(ROOT, 10))
        led.next_due(0)
        self.assertTrue(led.has_holes_from(ROOT, 10))
        led.strike(ROOT, 1, 10, 0)
        self.assertFalse(led.has_holes_from(ROOT, 10))

    def test_failed_strikes_a_source_after_two_attempts_while_another_remains(self):
        led = self._ledger()
        led.note_hole(ROOT, 1, 10, 0, 0)
        led.next_due(0)
        led.failed(ROOT, 1, 0)
        led.next_due(led.find(ROOT, 1).next_retry_ms)
        led.note_hole(ROOT, 1, 20, 0, 0)
        led.failed(ROOT, 1, 30_000)
        self.assertTrue(led.find(ROOT, 1).source(10)["struck"])
        self.assertFalse(led.find(ROOT, 1).source(20)["struck"])
    def test_a_listing_hole_is_an_ordinary_hole_with_short_id_zero(self):
        led = self._ledger()
        led.note_hole(ROOT, 0, 10, 0, 0)
        due = led.next_due(0)
        self.assertEqual((due["sid"], due["peer"]), (0, 10))
        led.filled(ROOT, 0)
        self.assertIsNone(led.find(ROOT, 0))


if __name__ == "__main__":
    unittest.main()


HOUR = 3600_000.0
OBSERVER, PEER, OTHER = 4, 6, 9


def _campaign(*flags):
    from . import bench

    return bench._campaign(
        "enum",
        "SHORT_FAST",
        6.0,
        1,
        60,
        extra=[
            "--advert-arm",
            "W",
            "--window-hours",
            "24",
            "--object-time",
            "stamped",
            "--hole-ledger",
            *flags,
        ],
    )


class HoleLedgerInTheCampaign(unittest.TestCase):
    def _world(self, objects=3):
        from . import bench

        c = _campaign()
        c.mesh.now = 10 * HOUR
        made = []
        for n in range(objects):
            obj = c.generator._make_object(0, c.mesh.new_packet_id(), 10)
            obj.stamp_ms = HOUR + n * 1000
            c.generator.objects[obj.message_hash] = obj
            c.servers[PEER].held[obj.message_hash] = n + 1
            c.servers[PEER].bucket[obj.message_hash] = 0
            made.append(obj.message_hash)
        return c, made

    def _advert(self, c, capacity=48, with_sketch=True):
        t0, t1 = c._window_bounds()
        summary = c._range_summary(c.servers[PEER], t0, t1, capacity)
        return {
            "src": PEER,
            "dst": None,
            "whole_window": True,
            "t0": int(t0 // 1000.0),
            "t1": int(t1 // 1000.0),
            "c": capacity,
            "count": summary.count,
            "checksum": summary.checksum,
            "sketch": summary if with_sketch else None,
        }

    def test_an_advert_only_notes_holes_and_the_tick_sends(self):
        c, made = self._world()
        try:
            c._recv_whole_window_advert(c.servers[OBSERVER], self._advert(c))
            ledger = c.hole_ledgers[OBSERVER]
            self.assertEqual(ledger.size(), len(made))
            self.assertEqual(c.counters.item_requests, 0)
            sent = []
            c._send_item_request = (
                lambda server, peer, bucket, ids, **kwargs: sent.append(
                    (server.index, peer, list(ids))
                )
            )
            c._ledger_tick()
            self.assertEqual(len(sent), 1)
            self.assertEqual(sent[0][0], OBSERVER)
            self.assertEqual(sent[0][1], PEER)
            self.assertEqual(len(sent[0][2]), len(made))
            self.assertTrue(
                all(
                    hole.state == "in_flight"
                    for hole in c.hole_ledgers[OBSERVER].holes
                )
            )
        finally:
            c.close()

    def test_an_undecodable_mismatch_notes_a_listing_hole(self):
        c, _ = self._world(objects=10)
        try:
            c._recv_whole_window_advert(
                c.servers[OBSERVER], self._advert(c, with_sketch=False)
            )
            ledger = c.hole_ledgers[OBSERVER]
            self.assertIsNotNone(ledger.find(c.root_hash, 0))
            self.assertEqual(c.counters.item_requests, 0)
            self.assertEqual(c.counters.range_requests, 0)
        finally:
            c.close()

    def test_a_filled_object_closes_its_hole(self):
        c, made = self._world(objects=1)
        try:
            c._recv_whole_window_advert(c.servers[OBSERVER], self._advert(c))
            ledger = c.hole_ledgers[OBSERVER]
            self.assertEqual(ledger.size(), 1)
            c._ledger_filled(OBSERVER, made[0])
            self.assertEqual(ledger.size(), 0)
        finally:
            c.close()

    def test_a_hash_mismatch_strikes_the_source(self):
        c, made = self._world(objects=1)
        try:
            c._recv_whole_window_advert(c.servers[OBSERVER], self._advert(c))
            ledger = c.hole_ledgers[OBSERVER]
            hole = ledger.find_by_hash(made[0])
            self.assertIsNotNone(hole)
            c._ledger_strike_mismatch(
                OBSERVER, {"hash": made[0], "src": PEER}
            )
            self.assertTrue(hole.source(PEER)["struck"])
            self.assertTrue(ledger.quarantined(c.root_hash, hole.sid))
        finally:
            c.close()

    def test_a_small_run_with_the_ledger_records_its_state(self):
        from . import bench

        result = bench.scenario_t2(
            arm="enum",
            preset="SHORT_FAST",
            n=3,
            seed=1,
            hours=0.3,
            preload_buckets=1,
            extra=[
                "--advert-arm",
                "W",
                "--window-hours",
                "24",
                "--object-time",
                "stamped",
                "--hole-ledger",
            ],
        )
        self.assertIn("hole_ledger", result)
        self.assertTrue(result["hole_ledger"])


    def test_the_progress_deadline_is_two_times_ids_plus_one_drain_plus_thirty(self):
        c, _ = self._world()
        try:
            self.assertEqual(c._ledger_progress_ms(0), 50_000.0)
            self.assertEqual(c._ledger_progress_ms(3), 110_000.0)
        finally:
            c.close()

    def test_the_mvp_defaults_turn_on_with_the_ledger(self):
        c, _ = self._world()
        try:
            self.assertEqual(c.serve_once, "skip")
            self.assertTrue(c.advert_window_capacity_adaptive)
            self.assertEqual(c.listing_cooldown_ms, 900_000.0)
            self.assertEqual(c.frame_ids_per_request, 40)
        finally:
            c.close()

    def test_an_undecodable_mismatch_skips_a_peer_already_an_open_source(self):
        c, _ = self._world(objects=1)
        try:
            c._recv_whole_window_advert(c.servers[OBSERVER], self._advert(c))
            ledger = c.hole_ledgers[OBSERVER]
            self.assertEqual(ledger.size(), 1)
            c._ledger_note_listing(c.servers[OBSERVER], PEER, ids=3)
            self.assertIsNone(ledger.find(c.root_hash, 0))
        finally:
            c.close()

    def test_our_own_listing_has_no_delay_and_an_overheard_one_waits(self):
        c, made = self._world(objects=1)
        try:
            c._ledger_note_listing(c.servers[OBSERVER], PEER, ids=3)
            hole = c.hole_ledgers[OBSERVER].find(c.root_hash, 0)
            self.assertEqual(hole.next_retry_ms, c.mesh.now)
        finally:
            c.close()
        c, made = self._world(objects=1)
        try:
            t0, t1 = c._window_bounds()
            summary = c._range_summary(c.servers[PEER], t0, t1, 48)
            c._recv_range_reply(
                c.servers[OBSERVER],
                {
                    "src": PEER,
                    "dst": None,
                    "requester": OTHER,
                    "t0": int(t0 // 1000.0),
                    "t1": int(t1 // 1000.0),
                    "c": 48,
                    "sketch": summary,
                },
            )
            hole = c.hole_ledgers[OBSERVER].find_by_hash(made[0])
            self.assertIsNotNone(hole)
            self.assertEqual(
                hole.next_retry_ms, c.mesh.now + c._ledger_progress_ms(1)
            )
        finally:
            c.close()

    def test_a_frame_extends_an_in_flight_deadline_and_the_deadline_fails_it(self):
        c, made = self._world(objects=1)
        try:
            c._recv_whole_window_advert(c.servers[OBSERVER], self._advert(c))
            ledger = c.hole_ledgers[OBSERVER]
            c._send_item_request = lambda *args, **kwargs: None
            c._ledger_tick()
            hole = ledger.find_by_hash(made[0])
            first = c.ledger_inflight[(OBSERVER, hole.sid)]["deadline_ms"]
            c.mesh.now = first - 1.0
            c._ledger_extend(OBSERVER, PEER)
            extended = c.ledger_inflight[(OBSERVER, hole.sid)]["deadline_ms"]
            self.assertGreater(extended, first)
            c._ledger_deadline(OBSERVER, hole.sid, PEER)
            self.assertEqual(hole.state, "in_flight")
            c.mesh.now = extended + 1.0
            c._ledger_deadline(OBSERVER, hole.sid, PEER)
            self.assertEqual(hole.state, "open")
            self.assertEqual(
                hole.next_retry_ms, c.mesh.now + ledger.backoff_ms(hole.attempts)
            )
        finally:
            c.close()

    def test_a_source_that_fails_twice_is_struck_while_another_remains(self):
        c, made = self._world(objects=1)
        try:
            c._recv_whole_window_advert(c.servers[OBSERVER], self._advert(c))
            ledger = c.hole_ledgers[OBSERVER]
            hole = ledger.find_by_hash(made[0])
            c._send_item_request = lambda *args, **kwargs: None
            c._ledger_tick()
            c.mesh.now = c.ledger_inflight[(OBSERVER, hole.sid)]["deadline_ms"]
            c._ledger_deadline(OBSERVER, hole.sid, PEER)
            c.mesh.now = hole.next_retry_ms
            c._ledger_tick()
            ledger.note_hole(c.root_hash, hole.sid, OTHER, 0, c.mesh.now)
            c.mesh.now = c.ledger_inflight[(OBSERVER, hole.sid)]["deadline_ms"]
            c._ledger_deadline(OBSERVER, hole.sid, PEER)
            self.assertTrue(hole.source(PEER)["struck"])
        finally:
            c.close()

    def test_a_refusal_without_an_active_pull_strikes_nothing(self):
        c, made = self._world(objects=1)
        try:
            c._recv_whole_window_advert(c.servers[OBSERVER], self._advert(c))
            ledger = c.hole_ledgers[OBSERVER]
            hole = ledger.find_by_hash(made[0])
            c.ledger_inflight.clear()
            c._ledger_strike_frame(OBSERVER, PEER, OBSERVER, made[0])
            self.assertFalse(hole.source(PEER)["struck"])
        finally:
            c.close()



    def test_a_known_over_capacity_difference_goes_straight_to_a_listing(self):
        c, _ = self._world(objects=10)
        try:
            for n in range(10):
                obj = c.generator._make_object(0, c.mesh.new_packet_id(), 10)
                obj.stamp_ms = HOUR + (n + 100) * 1000
                c.generator.objects[obj.message_hash] = obj
                c.servers[OBSERVER].held[obj.message_hash] = n + 1
                c.servers[OBSERVER].bucket[obj.message_hash] = 0
            c.ledger_peer_difference[(OBSERVER, PEER)] = 5
            c._recv_whole_window_advert(
                c.servers[OBSERVER], self._advert(c, capacity=4)
            )
            self.assertGreaterEqual(c.counters.whole_window_skips, 1)
            self.assertIsNotNone(
                c.hole_ledgers[OBSERVER].find(c.root_hash, 0)
            )
        finally:
            c.close()

    def test_a_non_broadcast_object_strikes_only_the_frames_id(self):
        from . import traffic as T

        c, _ = self._world(objects=0)
        c.mvp = True
        try:
            named_obj = c.generator._make_object(
                0, c.mesh.new_packet_id(), 10, destination=1234
            )
            other_obj = c.generator._make_object(
                0, c.mesh.new_packet_id(), 10, destination=5678
            )
            ledger = c._ledger_for(OBSERVER)
            for obj in (named_obj, other_obj):
                c.generator.objects[obj.message_hash] = obj
                sid = c._sid(obj.message_hash)
                ledger.note_hole(c.root_hash, sid, PEER, 0, c.mesh.now)
                ledger.note_hash(c.root_hash, sid, obj.message_hash)
                c.ledger_inflight[(OBSERVER, sid)] = {
                    "peer": PEER,
                    "deadline_ms": c.mesh.now + 60_000,
                    "ids": 1,
                    "pull": None,
                }
            index, total, part, meta = c._split_object(
                named_obj, c.frame_body_max
            )[0]
            full = T.message_hash_of(
                part,
                named_obj.destination,
                named_obj.sender,
                named_obj.packet_id,
            )
            self.assertEqual(full, named_obj.message_hash)
            c._offer_frame(
                OBSERVER,
                {
                    "src": PEER,
                    "dst": OBSERVER,
                    "hash": full,
                    "index": index,
                    "total": total,
                    "part": part,
                    "meta": meta,
                    "encap_to": named_obj.destination,
                    "encap_from": named_obj.sender,
                    "packet_id": named_obj.packet_id,
                    "bucket": 0,
                },
            )
            self.assertEqual(c.counters.frame_filing_refused, 1)
            named = ledger.find_by_hash(named_obj.message_hash)
            other = ledger.find_by_hash(other_obj.message_hash)
            self.assertTrue(named.source(PEER)["struck"])
            self.assertFalse(other.source(PEER)["struck"])
        finally:
            c.close()

    def test_a_collision_probe_with_a_different_checksum_quarantines_the_listing(self):
        c, _ = self._world(objects=1)
        try:
            c._ledger_note_listing(c.servers[OBSERVER], PEER, ids=2)
            ledger = c.hole_ledgers[OBSERVER]
            c._range_send = lambda *args, **kwargs: None
            c._range_continue = lambda *args, **kwargs: None
            c._range_fallback = lambda *args, **kwargs: None
            c._range_fail(
                {
                    "node": OBSERVER,
                    "retried": True,
                    "queue": [],
                    "outstanding": None,
                    "target": None,
                    "probes": [PEER],
                    "probe_idx": 1,
                },
                {
                    "target": PEER,
                    "probe": True,
                    "t0": 0.0,
                    "t1": 1.0,
                    "depth": 0,
                    "c": 48,
                },
                "checksum",
            )
            self.assertTrue(ledger.quarantined(c.root_hash, 0))
        finally:
            c.close()

    def test_an_overheard_listing_delays_its_holes_one_exchange_timeout(self):
        c, _ = self._world(objects=1)
        try:
            t0, t1 = c._window_bounds()
            c._ledger_note_difference(
                c.servers[OBSERVER],
                PEER,
                {123},
                t0,
                t1,
                delay_ms=c.window_exchange_idle_ms,
            )
            hole = c.hole_ledgers[OBSERVER].find(c.root_hash, 123)
            self.assertIsNotNone(hole)
            self.assertEqual(
                hole.next_retry_ms, c.mesh.now + c.window_exchange_idle_ms
            )
        finally:
            c.close()

    def test_a_quarantined_difference_adds_nothing(self):
        c, made = self._world(objects=1)
        try:
            c._recv_whole_window_advert(c.servers[OBSERVER], self._advert(c))
            ledger = c.hole_ledgers[OBSERVER]
            hole = ledger.find_by_hash(made[0])
            ledger.strike(c.root_hash, hole.sid, PEER, c.mesh.now)
            self.assertTrue(ledger.quarantined(c.root_hash, hole.sid))
            c._ledger_note_difference(
                c.servers[OBSERVER],
                PEER,
                {hole.sid},
                c._window_bounds()[0],
                c._window_bounds()[1],
            )
            self.assertEqual(ledger.size(), 1)
        finally:
            c.close()


if __name__ == "__main__":
    unittest.main()


class WindowScopedItemRequests(HoleLedgerInTheCampaign):
    """A ledger pull is over the whole window, so its item request names no bucket."""

    def test_a_ledger_item_request_is_window_scoped(self):
        c, _ = self._world(objects=1)
        try:
            seen = {}
            c._send_item_request = (
                lambda server, peer, bucket, ids, **kwargs: seen.update(
                    bucket=bucket, ids=list(ids), **kwargs
                )
                or list(ids)
            )
            c._ledger_send_items(c.servers[OBSERVER], PEER, [7])
            self.assertEqual(seen["bucket"], 0)
            self.assertTrue((seen.get("extra") or {}).get("window"))
        finally:
            c.close()


class HoleLedgerPersistence(unittest.TestCase):
    """Fix 20: a hole and its sources persist on good time and return on a clockless boot."""

    def test_a_hole_and_its_sources_persist_and_restore(self):
        store = LedgerStore()
        led = HoleLedger(mvp=True)
        led.attach_store(store, now_mono_ms=1_000, now_wall_s=500_000)
        led.note_hole(ROOT, 7, 10, 5, 1_000)
        led.note_hole(ROOT, 7, 20, 5, 1_000)
        self.assertEqual(store.saves, 2)
        restarted = HoleLedger(mvp=True)
        restarted.attach_store(store, now_mono_ms=61_000, now_wall_s=500_060)
        hole = restarted.find(ROOT, 7)
        self.assertIsNotNone(hole)
        self.assertEqual([row["peer"] for row in hole.sources], [10, 20])
        self.assertEqual(hole.age_at_seen_s, 5)
        self.assertEqual(hole.first_seen_ms, 1_000)
        self.assertEqual(hole.age_s(61_000), 65)

    def test_a_failed_transaction_rolls_back_the_source(self):
        store = LedgerStore()
        led = HoleLedger(mvp=True)
        led.attach_store(store, now_mono_ms=1_000, now_wall_s=500_000)
        led.note_hole(ROOT, 7, 10, 0, 1_000)
        store.fail_save = True
        led.note_hole(ROOT, 7, 20, 0, 1_000)
        self.assertEqual(len(led.find(ROOT, 7).sources), 2)
        restarted = HoleLedger(mvp=True)
        restarted.attach_store(store, now_mono_ms=1_000, now_wall_s=500_000)
        self.assertEqual(
            [row["peer"] for row in restarted.find(ROOT, 7).sources], [10]
        )

    def test_a_clockless_archive_never_writes_a_hole(self):
        store = LedgerStore()
        led = HoleLedger(mvp=True)
        led.attach_store(
            store, now_mono_ms=0, now_wall_s=0, time_basis="age"
        )
        led.note_hole(ROOT, 7, 10, 0, 0)
        self.assertEqual(store.rows, {})
        self.assertEqual(store.saves, 0)

    def test_a_clockless_boot_restores_from_the_last_epoch(self):
        store = LedgerStore()
        led = HoleLedger(mvp=True)
        led.attach_store(store, now_mono_ms=0, now_wall_s=1_000_000)
        led.note_hole(ROOT, 7, 10, 5, 0)
        restarted = HoleLedger(mvp=True)
        restarted.attach_store(
            store,
            now_mono_ms=50_000,
            now_wall_s=0,
            time_basis="age",
            now_uptime_s=50,
        )
        hole = restarted.find(ROOT, 7)
        self.assertIsNotNone(hole)
        self.assertEqual(hole.first_seen_ms, 0)
        self.assertEqual(hole.age_s(50_000), 55)

    def test_without_an_epoch_a_clockless_boot_starts_empty(self):
        store = LedgerStore()
        led = HoleLedger(mvp=True)
        led.attach_store(store, now_mono_ms=0, now_wall_s=1_000_000)
        led.note_hole(ROOT, 7, 10, 0, 0)
        store.last_epoch = 0
        restarted = HoleLedger(mvp=True)
        restarted.attach_store(
            store,
            now_mono_ms=50_000,
            now_wall_s=0,
            time_basis="age",
            now_uptime_s=50,
        )
        self.assertEqual(restarted.size(), 0)

    def test_a_first_seen_stamp_from_the_future_is_clamped_to_this_boot(self):
        store = LedgerStore()
        led = HoleLedger(mvp=True)
        led.attach_store(store, now_mono_ms=1_000, now_wall_s=1_000)
        led.note_hole(ROOT, 7, 10, 9, 1_000)
        restarted = HoleLedger(mvp=True)
        restarted.attach_store(store, now_mono_ms=400, now_wall_s=999)
        hole = restarted.find(ROOT, 7)
        self.assertEqual(hole.first_seen_ms, 400)
        self.assertEqual(hole.age_s(400), 9)

    def test_an_in_flight_hole_restores_open(self):
        store = LedgerStore()
        led = HoleLedger(mvp=True)
        led.attach_store(store, now_mono_ms=1_000, now_wall_s=500_000)
        led.note_hole(ROOT, 7, 10, 0, 1_000)
        self.assertEqual(led.next_due(1_000)["sid"], 7)
        self.assertEqual(led.find(ROOT, 7).state, IN_FLIGHT)
        restarted = HoleLedger(mvp=True)
        restarted.attach_store(store, now_mono_ms=1_000, now_wall_s=500_000)
        hole = restarted.find(ROOT, 7)
        self.assertEqual(hole.state, OPEN)
        self.assertIsNone(hole.in_flight_peer)


class SourceCap(unittest.TestCase):
    def test_a_hole_keeps_at_most_eight_sources(self):
        led = HoleLedger()
        for peer in range(10):
            led.note_hole(ROOT, 1, peer, 0, 0)
        self.assertEqual(len(led.find(ROOT, 1).sources), 8)


class RetryJitter(unittest.TestCase):
    def _jittered(self, seed, base=1000, maximum=8000):
        import random

        return HoleLedger(
            base_backoff_ms=base,
            max_backoff_ms=maximum,
            retry_jitter=True,
            jitter_rng=random.Random(seed),
        )

    def test_off_by_default_keeps_the_deterministic_doubling(self):
        led = HoleLedger(base_backoff_ms=1000, max_backoff_ms=4000)
        self.assertFalse(led.retry_jitter)
        self.assertEqual([led.backoff_ms(n) for n in (1, 2, 3, 4)], [1000, 2000, 4000, 4000])

    def test_jitter_is_bounded_at_every_attempt_and_seed(self):
        for seed in range(1, 12):
            led = self._jittered(seed, 1000, 4000)
            for attempts in range(1, 20):
                delay = led.backoff_ms(attempts)
                self.assertGreaterEqual(delay, 1000)
                self.assertLessEqual(delay, 4000)

    def test_different_seeds_draw_different_retries(self):
        one = self._jittered(1, 1000, 8000).backoff_ms(2)
        two = self._jittered(2, 1000, 8000).backoff_ms(2)
        self.assertNotEqual(one, two)

    def test_same_seed_is_deterministic(self):
        first = [self._jittered(7).backoff_ms(2) for _ in range(3)]
        self.assertEqual(first, [self._jittered(7).backoff_ms(2) for _ in range(3)])

    def test_failed_and_strike_paths_draw_from_the_same_jitter_stream(self):
        for operation in ("failed", "strike", "revival"):
            values = []
            for seed in (1, 2):
                led = self._jittered(seed, 1000, 4000)
                led.note_hole(ROOT, 1, 10, 0, 0)
                led.note_hole(ROOT, 1, 20, 0, 0)
                led.next_due(0)
                led.find(ROOT, 1).attempts = 2
                if operation == "failed":
                    led.failed(ROOT, 1, 0)
                elif operation == "strike":
                    led.strike(ROOT, 1, 10, 0)
                else:
                    led.strike(ROOT, 1, 10, 0)
                    led.strike(ROOT, 1, 20, 0)
                    led.note_hole(ROOT, 1, 30, 0, 0)
                values.append(led.find(ROOT, 1).next_retry_ms)
            self.assertNotEqual(values[0], values[1], operation)
