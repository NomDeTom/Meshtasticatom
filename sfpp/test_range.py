"""Tests for the Q2e range set, capacity, splitting, widening and bystander."""

import unittest

from . import bench
from . import campaign as C


class RangeSet(unittest.TestCase):
    def _campaign(self, **extra):
        args = ["--object-time", "stamped", "--window-hours", "24"]
        for key, value in extra.items():
            args += [key, str(value)]
        return bench._campaign("enum", "SHORT_FAST", 6.0, 1, 60, extra=args)

    def test_range_members_are_inclusive(self):
        c = self._campaign()
        try:
            c.mesh.now = 10_000_000.0
            server = next(iter(c.servers.values()))
            a = c.generator._make_object(0, c.mesh.new_packet_id(), 10)
            b = c.generator._make_object(0, c.mesh.new_packet_id(), 10)
            a.stamp_ms, b.stamp_ms = 1_000_000, 2_000_000
            c.generator.objects[a.message_hash] = a
            c.generator.objects[b.message_hash] = b
            server.held[a.message_hash] = 1
            server.held[b.message_hash] = 2
            server.bucket[a.message_hash] = 0
            server.bucket[b.message_hash] = 0
            self.assertEqual(
                c._range_members(server, 1_000_000, 2_000_000),
                {a.message_hash, b.message_hash},
            )
            self.assertEqual(c._range_members(server, 1_000_001, 1_999_999), set())
        finally:
            c.close()

    def test_t0_is_clamped_to_the_service_window(self):
        c = self._campaign()
        try:
            c.mesh.now = 48 * 3600_000.0
            server = next(iter(c.servers.values()))
            c.range_absence_stamp[server.index] = c.mesh.now - 40 * 3600_000.0
            t0, t1 = c._range_bounds(server.index)
            self.assertEqual(t1, c.mesh.now)
            self.assertEqual(t0, c.mesh.now - 24 * 3600_000.0)
        finally:
            c.close()

    def test_adaptive_capacity_clamps_at_eight_and_forty_eight(self):
        c = self._campaign(**{"--range-capacity": "adaptive"})
        try:
            c.mesh.now = 1_000_000.0
            server = next(iter(c.servers.values()))
            state = {"node": server.index, "t0": 0, "t1": c.mesh.now}
            self.assertEqual(c._range_capacity(state, 1), 8)
            self.assertEqual(c._range_capacity(state, 20), 30)
            self.assertEqual(c._range_capacity(state, 100), 48)
        finally:
            c.close()

    def test_the_request_and_reply_fit_one_frame_at_c48(self):
        self.assertLessEqual(36 + 4 * 48, 233)
        self.assertLessEqual(40 + 4 * 48, 233)


class RangeExchange(unittest.TestCase):
    def _campaign(self):
        return bench._campaign(
            "enum",
            "SHORT_FAST",
            6.0,
            1,
            60,
            extra=[
                "--range-arm",
                "A",
                "--range-capacity",
                "adaptive",
                "--object-time",
                "stamped",
                "--window-hours",
                "24",
            ],
        )

    def test_widening_moves_to_the_next_cached_archive(self):
        c = self._campaign()
        try:
            sent = []
            c._range_send = lambda state, target, *args: sent.append(target)
            state = {
                "node": 0,
                "t0": 0,
                "t1": 1,
                "probes": [1, 2],
                "probe_idx": 0,
                "outstanding": None,
                "queue": [],
                "target": None,
                "retried": False,
                "probe_c": 4,
            }
            c._range_probe_next(state)
            self.assertEqual(sent, [1])
            c._range_probe_next(state)
            self.assertEqual(sent, [1, 2])
        finally:
            c.close()

    def test_a_failed_second_attempt_splits_the_range(self):
        c = self._campaign()
        try:
            sent = []
            c._range_send = lambda state, target, *args: sent.append(target)
            state = {
                "node": 0,
                "t0": 0,
                "t1": 1000,
                "probes": [1],
                "probe_idx": 1,
                "outstanding": None,
                "queue": [],
                "target": 1,
                "retried": True,
            }
            outstanding = {
                "target": 1,
                "t0": 0,
                "t1": 1000,
                "c": 4,
                "depth": 0,
                "remote_count": 10,
            }
            c._range_fail(state, outstanding, "over_capacity")
            self.assertEqual(c.counters.range_splits, 1)
            self.assertEqual(c.range_depth_max, 1)
            self.assertEqual(len(state["queue"]), 1)
            self.assertEqual(sent, [1])
        finally:
            c.close()

    def test_a_passive_bystander_sends_no_request_of_any_kind(self):
        c = bench._campaign(
            "enum",
            "SHORT_FAST",
            6.0,
            1,
            60,
            extra=["--servers", "3", "--range-arm", "A"],
        )
        try:
            passive = next(iter(c.servers))
            c.passive_bystanders.add(passive)
            for kind in ("sr:range_request", "sr:enum_request", "sr:item_request"):
                c._sr_send(passive, kind, {"src": passive}, 20)
            self.assertEqual(c.counters.bystander_requests, 0)
            self.assertEqual(c.mesh.sr_tx_bytes_by_node[passive], 0)
            c.start_range_catchup(passive)
            self.assertEqual(c.counters.range_requests, 0)
        finally:
            c.close()

    def test_a_whole_window_failure_starts_the_range_split(self):
        c = bench._campaign(
            "enum",
            "SHORT_FAST",
            6.0,
            1,
            60,
            extra=["--advert-arm", "W", "--window-hours", "24"],
        )
        try:
            sent = []
            c._range_send = lambda state, target, *args: sent.append((target, args[2]))
            server = next(iter(c.servers.values()))
            peer = next(i for i in c.servers if i != server.index)
            c.mesh.now = 10_000_000.0
            c._recv_whole_window_advert(
                server,
                {
                    "src": peer,
                    "c": 48,
                    "count": 1,
                    "checksum": 99,
                    "sketch": None,
                },
            )
            self.assertEqual(c.counters.whole_window_failures, 1)
            self.assertEqual(sent, [(peer, 4)])
            self.assertIn(server.index, c.range_state)
        finally:
            c.close()

    def test_a_count_above_the_capacity_skips_the_decode(self):
        c = bench._campaign(
            "enum",
            "SHORT_FAST",
            6.0,
            1,
            60,
            extra=["--advert-arm", "W", "--window-hours", "24"],
        )
        try:
            sent = []
            c._range_send = lambda state, target, *args: sent.append((target, args[2]))
            server = next(iter(c.servers.values()))
            peer = next(i for i in c.servers if i != server.index)
            c.mesh.now = 10_000_000.0
            c._recv_whole_window_advert(
                server,
                {
                    "src": peer,
                    "c": 4,
                    "count": 99,
                    "checksum": 99,
                    "sketch": None,
                },
            )
            self.assertEqual(c.counters.whole_window_skips, 1)
            self.assertEqual(c.counters.whole_window_failures, 0)
            self.assertEqual(sent, [(peer, 4)])
        finally:
            c.close()

    def test_the_adaptive_advert_capacity_clamps_on_writes(self):
        c = bench._campaign(
            "enum",
            "SHORT_FAST",
            6.0,
            1,
            60,
            extra=["--advert-arm", "W", "--advert-window-capacity", "adaptive"],
        )
        try:
            server = next(iter(c.servers.values()))
            server.write_count = 0
            server.last_advert_write_count = 0
            server.write_count += 1
            self.assertEqual(c._whole_window_capacity(server), 4)
            server.write_count += 20
            self.assertEqual(c._whole_window_capacity(server), 30)
            server.write_count += 100
            self.assertEqual(c._whole_window_capacity(server), 48)
        finally:
            c.close()

    def test_item_dedupe_allows_one_inflight_request_per_hash(self):
        c = bench._campaign(
            "enum",
            "SHORT_FAST",
            6.0,
            1,
            60,
            extra=["--item-dedupe"],
        )
        try:
            server = next(iter(c.servers.values()))
            h1, h2 = b"h1" * 8, b"h2" * 8
            first = c._item_hashes_to_request(server, [h1, h2])
            self.assertEqual(first, [h1, h2])
            c._mark_item_requested(server, first)
            self.assertEqual(c._item_hashes_to_request(server, [h1, h2]), [])
            self.assertEqual(c.counters.duplicate_item_requests, 2)
        finally:
            c.close()

    def test_item_dedupe_skips_held_and_requested_hashes(self):
        c = bench._campaign(
            "enum",
            "SHORT_FAST",
            6.0,
            1,
            60,
            extra=["--item-dedupe"],
        )
        try:
            server = next(iter(c.servers.values()))
            held, inflight, wanted = b"held" * 4, b"wait" * 4, b"new" * 4
            server.held[held] = 1
            server.item_request_inflight[inflight] = c.mesh.now + 10_000
            self.assertEqual(
                c._item_hashes_to_request(server, [held, inflight, wanted]),
                [wanted],
            )
        finally:
            c.close()

    def test_result_fields_are_present(self):
        result = bench.scenario_t2(
            arm="enum",
            preset="SHORT_FAST",
            n=2,
            seed=2,
            hours=3.0,
            behind=1,
            return_after_h=1.0,
            preload_buckets=8,
            extra=[
                "--servers",
                "4",
                "--coordination",
                "leaderless",
                "--object-time",
                "stamped",
                "--retention-hours",
                "48",
                "--window-hours",
                "24",
                "--range-arm",
                "A",
                "--range-capacity",
                "32",
            ],
        )
        for key in (
            "range_requests",
            "range_replies",
            "range_splits",
            "range_depth_max",
            "range_decode_failures",
            "range_fallbacks",
            "range_largest_c",
            "range_target",
            "range_partial_first",
            "bystander_recovered",
            "bystander_requests",
        ):
            self.assertIn(key, result)


class LossAwareShrink(unittest.TestCase):
    def _campaign(self, shrink):
        extra = [
            "--advert-arm",
            "W",
            "--advert-window-capacity",
            "adaptive",
            "--item-dedupe",
        ]
        if shrink:
            extra.append("--shrink-on-loss")
        return bench._campaign("enum", "SHORT_FAST", 6.0, 1, 60, extra=extra)

    def test_a_lossy_window_steps_down_one_level_and_then_waits(self):
        c = self._campaign(True)
        try:
            server = next(iter(c.servers.values()))
            server.shrink_fail_total = 2
            server.shrink_heard_total = 10
            c._shrink_tick(server)
            self.assertEqual(server.shrink_level, 1)
            self.assertEqual(c.shrink_step_downs, 1)
            server.shrink_fail_total = 4
            c._shrink_tick(server)
            self.assertEqual(server.shrink_level, 1)
            self.assertEqual(c.shrink_step_downs, 1)
        finally:
            c.close()

    def test_the_level_floors_at_cap_eight_and_body_sixty_four(self):
        c = self._campaign(True)
        try:
            server = next(iter(c.servers.values()))
            server.shrink_level = len(C.SHRINK_LEVELS) - 1
            server.shrink_fail_total = 100
            server.shrink_heard_total = 10
            c._shrink_tick(server)
            self.assertEqual(server.shrink_level, len(C.SHRINK_LEVELS) - 1)
            self.assertEqual(c._shrink_cap(server), 8)
            self.assertEqual(c._shrink_body_max(server), 64)
        finally:
            c.close()

    def test_eight_clean_intervals_step_up_one_level_per_four(self):
        c = self._campaign(True)
        try:
            server = next(iter(c.servers.values()))
            server.shrink_level = 2
            server.shrink_last_step = -100
            for _ in range(8):
                c._shrink_tick(server)
            self.assertEqual(server.shrink_level, 1)
            self.assertEqual(c.shrink_step_ups, 1)
            c._shrink_tick(server)
            self.assertEqual(server.shrink_level, 1)
        finally:
            c.close()

    def test_a_decode_failure_holds_the_step_up(self):
        c = self._campaign(True)
        try:
            server = next(iter(c.servers.values()))
            server.shrink_level = 2
            server.shrink_last_step = -100
            for _ in range(7):
                c._shrink_tick(server)
            server.shrink_decode_total = 1
            c._shrink_tick(server)
            self.assertEqual(server.shrink_level, 2)
            self.assertEqual(c.shrink_step_ups, 0)
        finally:
            c.close()

    def test_flag_off_is_wdd(self):
        c = self._campaign(False)
        try:
            server = next(iter(c.servers.values()))
            server.shrink_fail_total = 100
            server.shrink_heard_total = 10
            c._shrink_tick(server)
            self.assertFalse(c.shrink_on_loss)
            self.assertEqual(server.shrink_level, 0)
            self.assertEqual(c._shrink_cap(server), 48)
            self.assertEqual(c._shrink_body_max(server), 168)
            obj = c.generator._make_object(0, c.mesh.new_packet_id(), 300)
            self.assertEqual(
                c._split_object(obj),
                c._split_object(obj, C.FRAME_BODY_MAX),
            )
        finally:
            c.close()

    def test_level_three_sends_item_frame_bodies_at_most_sixty_four(self):
        c = self._campaign(True)
        try:
            server = next(iter(c.servers.values()))
            server.shrink_level = len(C.SHRINK_LEVELS) - 1
            peer = next(i for i in c.servers if i != server.index)
            obj = c.generator._make_object(0, c.mesh.new_packet_id(), 100)
            c.generator.objects[obj.message_hash] = obj
            frames = c._split_object(obj, c._shrink_body_max(server))
            self.assertIsNotNone(frames)
            self.assertLessEqual(max(len(part) for _, _, part, _ in frames), 64)
            before = len(c.frame_sizes)
            c._send_object(server, peer, obj.message_hash)
            sent = c.frame_sizes[before:]
            self.assertTrue(sent)
            self.assertLessEqual(max(sent), 64)
        finally:
            c.close()

    def test_level_three_caps_the_advert_capacity_at_eight(self):
        c = self._campaign(True)
        try:
            server = next(iter(c.servers.values()))
            server.shrink_level = len(C.SHRINK_LEVELS) - 1
            server.write_count = 100
            server.last_advert_write_count = 0
            self.assertLessEqual(c._whole_window_capacity(server), 8)
        finally:
            c.close()

    def test_a_loss_heavy_cell_steps_down(self):
        extra = [
            "--advert-arm",
            "W",
            "--advert-window-capacity",
            "adaptive",
            "--item-dedupe",
            "--shrink-on-loss",
            "--window-hours",
            "24",
            "--window-margin-s",
            "300",
            "--extra-loss",
            "0.20",
        ]
        c = bench._campaign(
            "enum", "SHORT_FAST", 2.0, 1, 60, extra=extra
        )
        try:
            c.run()
            self.assertGreater(c.shrink_step_downs, 0)
            self.assertGreater(
                max(server.shrink_level for server in c.servers.values()), 0
            )
        finally:
            c.close()

    def test_the_loss_hook_is_inert_with_the_flag_off(self):
        c = self._campaign(False)
        try:
            server = next(iter(c.servers.values()))
            before = (
                server.shrink_fail_total,
                server.shrink_decode_total,
                server.shrink_level,
            )
            c._on_sr_loss(server.index, 0, "sr:advert")
            self.assertEqual(
                before,
                (
                    server.shrink_fail_total,
                    server.shrink_decode_total,
                    server.shrink_level,
                ),
            )
        finally:
            c.close()

    def test_retry_counters_reach_the_result_json(self):
        extra = [
            "--advert-arm",
            "W",
            "--advert-window-capacity",
            "adaptive",
            "--item-dedupe",
            "--shrink-on-loss",
            "--window-hours",
            "24",
        ]
        c = bench._campaign("enum", "SHORT_FAST", 0.5, 1, 60, extra=extra)
        result = bench._result(c, "T2", "enum", "SHORT_FAST")
        self.assertIn("item_retries", result["sfpp"])
        self.assertIn("enum_retries", result["sfpp"])


if __name__ == "__main__":
    unittest.main()
