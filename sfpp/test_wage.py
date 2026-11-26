"""Tests for whole-set reconciliation by declared elapsed-time windows."""

import unittest
from unittest import mock

from . import bench
from . import campaign as C


def _campaign(**flags):
    extra = ["--object-time", "stamped"]
    for key, value in flags.items():
        name = "--" + key.replace("_", "-")
        if value is True:
            extra.append(name)
        elif value is not None:
            extra += [name, str(value)]
    return bench._campaign("enum", "SHORT_FAST", 6.0, 1, 60, extra=extra)


class ByteAccounting(unittest.TestCase):
    def test_firmware_age_field_and_wage_minifloat_sizes(self):
        self.assertEqual(C.age_field_bytes(100), 3)
        self.assertEqual(C.age_field_bytes(345600), 5)
        self.assertEqual(C.AGE_MINIFLOAT_BYTES, 2)
        for age in (0, 17, 1020, 3600, 172800):
            self.assertLessEqual(
                abs(C.decode_age_minifloat(C.encode_age_minifloat(age)) - age),
                max(1, age // 1000),
            )

    def test_wdd_stamp_charge_is_unchanged_without_the_new_flags(self):
        c = _campaign(
            advert_arm="W",
            advert_window_capacity="adaptive",
            item_dedupe=True,
        )
        try:
            server = next(iter(c.servers.values()))
            obj = c.generator._make_object(
                server.index, c.mesh.new_packet_id(), 10
            )
            c.generator.objects[obj.message_hash] = obj
            before = c.counters.provide_bytes
            c._send_frame(
                server,
                server.index,
                obj.message_hash,
                100,
                0,
                1,
                b"abc",
                True,
            )
            self.assertEqual(c.counters.provide_bytes - before, 25 + 3 + 8)
        finally:
            c.close()

    def test_wdd_elapsed_uses_the_firmware_age_field_and_wage_two_bytes(self):
        base = dict(
            advert_arm="W",
            advert_window_capacity="adaptive",
            item_dedupe=True,
            retention_hours="48",
        )
        wdd = _campaign(elapsed_windows=True, window_hours=24, **base)
        wage = _campaign(
            elapsed_windows=True,
            wage=True,
            wage_window_hours=24,
            window_hours=24,
            **base,
        )
        try:
            sizes = []
            for c in (wdd, wage):
                server = next(iter(c.servers.values()))
                obj = c.generator._make_object(
                    server.index, c.mesh.new_packet_id(), 10
                )
                c.generator.objects[obj.message_hash] = obj
                before = c.counters.provide_bytes
                c._send_frame(
                    server,
                    server.index,
                    obj.message_hash,
                    345600,
                    0,
                    1,
                    b"",
                    True,
                )
                sizes.append(c.counters.provide_bytes - before)
            self.assertEqual(sizes[0], 25 + C.age_field_bytes(345600))
            self.assertEqual(sizes[1], 25 + 2)
            self.assertEqual(sizes[0] - sizes[1], 3)
        finally:
            wdd.close()
            wage.close()

    def test_wage_declares_three_more_advert_bytes(self):
        base = dict(
            advert_arm="W",
            advert_window_capacity="adaptive",
            item_dedupe=True,
            retention_hours="48",
        )
        lengths = []
        for c in (
            _campaign(elapsed_windows=True, window_hours=24, **base),
            _campaign(
                elapsed_windows=True,
                wage=True,
                wage_window_hours=24,
                window_hours=24,
                **base,
            ),
        ):
            try:
                c.mesh.now = 3600_000.0
                captured = []
                c._sr_send = (
                    lambda index, kind, payload, length, dst=None: captured.append(
                        length
                    )
                )
                server = next(iter(c.servers.values()))
                c._advertise_whole_window(server)
                lengths.append(captured[0])
            finally:
                c.close()
        self.assertEqual(lengths[1] - lengths[0], C.WAGE_SCOPE_EXTRA_BYTES)


class WageScope(unittest.TestCase):
    def _campaign(self):
        return _campaign(
            retention_hours="48",
            wage=True,
            wage_window_hours=24,
            window_hours=24,
            retention_rows="0",
        )

    def test_requests_drop_hashes_past_own_window(self):
        c = self._campaign()
        try:
            c.mesh.now = 48 * 3600_000.0
            server = next(iter(c.servers.values()))
            old = c.generator._make_object(server.index, c.mesh.new_packet_id(), 10)
            old.stamp_ms = int(c.mesh.now - 30 * 3600_000.0)
            recent = c.generator._make_object(
                server.index, c.mesh.new_packet_id(), 10
            )
            recent.stamp_ms = int(c.mesh.now - 3600_000.0)
            for obj in (old, recent):
                c.generator.objects[obj.message_hash] = obj
            self.assertEqual(c._item_hashes_to_request(server, [old.message_hash]), [])
            self.assertEqual(c.counters.requests_past_own_window, 1)
            self.assertEqual(
                c._item_hashes_to_request(server, [recent.message_hash]),
                [recent.message_hash],
            )
        finally:
            c.close()

    def test_serves_refuse_past_own_window_and_outside_scope(self):
        c = self._campaign()
        try:
            c.mesh.now = 48 * 3600_000.0
            server = next(iter(c.servers.values()))
            old = c.generator._make_object(server.index, c.mesh.new_packet_id(), 10)
            old.stamp_ms = int(c.mesh.now - 30 * 3600_000.0)
            fresh = c.generator._make_object(
                server.index, c.mesh.new_packet_id(), 10
            )
            fresh.stamp_ms = int(c.mesh.now - 3600_000.0)
            for obj in (old, fresh):
                c.generator.objects[obj.message_hash] = obj
            self.assertFalse(c._wage_may_serve(server, old.message_hash, {}))
            self.assertEqual(c.counters.serves_refused_own_window, 1)
            scope = {
                "t0": int((c.mesh.now - 2 * 3600_000.0) // 1000),
                "t1": int(c.mesh.now // 1000),
            }
            old_scope = {
                "t0": int((c.mesh.now - 40 * 3600_000.0) // 1000),
                "t1": int((c.mesh.now - 20 * 3600_000.0) // 1000),
            }
            self.assertTrue(c._wage_may_serve(server, fresh.message_hash, scope))
            self.assertFalse(c._wage_may_serve(server, fresh.message_hash, old_scope))
            self.assertEqual(c.counters.serves_refused_requester_scope, 1)
        finally:
            c.close()

    def test_accepts_drop_objects_past_own_window(self):
        c = self._campaign()
        try:
            c.mesh.now = 48 * 3600_000.0
            server = next(iter(c.servers.values()))
            old = c.generator._make_object(server.index, c.mesh.new_packet_id(), 10)
            c.generator.objects[old.message_hash] = old
            c._store_reassembled(server, old.message_hash, 30 * 3600)
            self.assertNotIn(old.message_hash, server.held)
            self.assertEqual(c.counters.accepts_past_own_window, 1)
        finally:
            c.close()

    def test_item_requests_carry_the_range_scope(self):
        c = self._campaign()
        try:
            c.mesh.now = 48 * 3600_000.0
            server = next(iter(c.servers.values()))
            target = next(other for other in c.servers.values() if other is not server)
            obj = c.generator._make_object(
                target.index, c.mesh.new_packet_id(), 10
            )
            obj.stamp_ms = int(c.mesh.now - 3600_000.0)
            c.generator.objects[obj.message_hash] = obj
            target.held[obj.message_hash] = 1
            target.bucket[obj.message_hash] = 0
            captured = []
            c._sr_send = (
                lambda index, kind, payload, length, dst=None: captured.append(
                    (kind, payload)
                )
            )
            c._range_request_items(
                {
                    "node": server.index,
                    "t0": c.mesh.now - 24 * 3600_000.0,
                    "t1": c.mesh.now - 300_000.0,
                },
                target.index,
                {c._sid(obj.message_hash)},
            )
            request = [payload for kind, payload in captured if kind == "sr:item_request"]
            self.assertTrue(request)
            self.assertIn("t0", request[0])
            self.assertIn("t1", request[0])
        finally:
            c.close()


class RetentionOnAdvert(unittest.TestCase):
    def test_an_elapsed_window_advert_evicts_rows_past_retention(self):
        c = _campaign(
            elapsed_windows=True,
            advert_arm="W",
            advert_window_capacity="adaptive",
            item_dedupe=True,
            retention_hours="1",
            window_hours="1",
            retention_rows="0",
        )
        try:
            c.mesh.now = 5 * 3600_000.0
            server = next(iter(c.servers.values()))
            obj = c.generator._make_object(server.index, c.mesh.new_packet_id(), 10)
            obj.stamp_ms = int(c.mesh.now - 2 * 3600_000.0)
            c.generator.objects[obj.message_hash] = obj
            server.held[obj.message_hash] = 1
            server.bucket[obj.message_hash] = 0
            server.insert_order.append(obj.message_hash)
            server.store.insert(obj, 1)
            c._sr_send = lambda *args, **kwargs: None
            c._advertise_whole_window(server)
            self.assertEqual(c.counters.retention_evicted, 1)
            self.assertNotIn(obj.message_hash, server.held)
        finally:
            c.close()


class Tombstones(unittest.TestCase):
    def _campaign(self, margin=300):
        return _campaign(
            retention_hours="24",
            window_hours="24",
            wage=True,
            wage_tomb=True,
            tomb_margin_s=margin,
            retention_rows="0",
        )

    def _tombstone(self, c, server, age_s=3600):
        obj = c.generator._make_object(server.index, c.mesh.new_packet_id(), 10)
        obj.stamp_ms = int(c.mesh.now - age_s * 1000)
        c.generator.objects[obj.message_hash] = obj
        server.tombstones[obj.message_hash] = c.mesh.now - 1000
        return obj

    def test_retention_records_a_tombstone(self):
        c = self._campaign()
        try:
            c.mesh.now = 30 * 3600_000.0
            server = next(iter(c.servers.values()))
            obj = c.generator._make_object(server.index, c.mesh.new_packet_id(), 10)
            obj.stamp_ms = int(c.mesh.now - 25 * 3600_000.0)
            c.generator.objects[obj.message_hash] = obj
            server.held[obj.message_hash] = 1
            server.bucket[obj.message_hash] = 0
            server.insert_order.append(obj.message_hash)
            server.store.insert(obj, 1)
            c._trim_server(server)
            self.assertIn(obj.message_hash, server.tombstones)
            self.assertIn(obj.message_hash, server.evicted_ids)
            self.assertEqual(c.counters.retention_evicted, 1)
        finally:
            c.close()

    def test_tombstones_count_as_held_in_the_window(self):
        c = self._campaign()
        try:
            c.mesh.now = 2 * 3600_000.0
            server = next(iter(c.servers.values()))
            obj = self._tombstone(c, server, age_s=3600)
            members = c._range_members(
                server,
                c.mesh.now - 24 * 3600_000.0,
                c.mesh.now - c.window_margin_ms,
            )
            self.assertIn(obj.message_hash, members)
            summary = c._range_summary(
                server,
                c.mesh.now - 24 * 3600_000.0,
                c.mesh.now - c.window_margin_ms,
                8,
            )
            self.assertEqual(summary.count, 1)
        finally:
            c.close()

    def test_tombstones_suppress_requests_and_resurrection(self):
        c = self._campaign()
        try:
            c.mesh.now = 2 * 3600_000.0
            server = next(iter(c.servers.values()))
            obj = self._tombstone(c, server, age_s=3600)
            self.assertEqual(c._item_hashes_to_request(server, [obj.message_hash]), [])
            self.assertEqual(c.counters.tomb_suppressed_requests, 1)
            c._store_reassembled(server, obj.message_hash, 3600)
            self.assertNotIn(obj.message_hash, server.held)
            self.assertEqual(c.counters.resurrection_suppressed, 1)
        finally:
            c.close()

    def test_tombstones_expire_after_the_margin(self):
        c = self._campaign(margin=300)
        try:
            c.mesh.now = 2 * 3600_000.0
            server = next(iter(c.servers.values()))
            obj = self._tombstone(c, server)
            c._expire_tombstones(server, c.mesh.now + 301_000.0)
            self.assertNotIn(obj.message_hash, server.tombstones)
            self.assertEqual(c.counters.tombstones_expired, 1)
        finally:
            c.close()

    def test_tombstone_map_is_bounded(self):
        c = self._campaign()
        try:
            server = next(iter(c.servers.values()))
            server.retention_rows = 0
            keys = [index.to_bytes(2, "little") * 8 for index in range(300)]
            for index, key in enumerate(keys):
                server.tombstones[key] = float(index)
            c._bound_tombstones(server)
            self.assertEqual(len(server.tombstones), 256)
            self.assertNotIn(keys[0], server.tombstones)
        finally:
            c.close()


class Joiner(unittest.TestCase):
    def test_preload_spans_the_window_and_the_liminal_band(self):
        c = _campaign(
            servers="4",
            retention_hours="24,48,72,24",
            wage=True,
            joiner_after_h="48",
            joiner_window_h="24",
        )
        try:
            index = c._joiner_index()
            self.assertIsNotNone(index)
            server = c.servers[index]
            self.assertEqual(server.retention_ms, 24 * 3600_000.0)
            self.assertEqual(server.window_ms, 24 * 3600_000.0)
            join_ms = 48 * 3600_000.0
            hashes = bench._preload_joiner(c, server, join_ms, 24, 6, 10)
            self.assertEqual(len(hashes["in"]), 5)
            self.assertEqual(len(hashes["past"]), 5)
            for h in hashes["in"]:
                when = c._object_time_ms(server, h)
                self.assertGreaterEqual(when, join_ms - 24 * 3600_000.0)
                self.assertLessEqual(when, join_ms - c.window_margin_ms)
            for h in hashes["past"]:
                when = c._object_time_ms(server, h)
                self.assertGreaterEqual(when, join_ms - 30 * 3600_000.0)
                self.assertLess(when, join_ms - 24 * 3600_000.0)
        finally:
            c.close()

    def test_a_late_archive_joins_and_reports_its_two_bands(self):
        result = bench.scenario_t2(
            arm="enum",
            preset="SHORT_FAST",
            n=2,
            seed=1,
            hours=1.0,
            cadence="production",
            preload_buckets=8,
            extra=[
                "--change-adverts",
                "--servers",
                "4",
                "--coordination",
                "leaderless",
                "--object-time",
                "stamped",
                "--retention-rows",
                "0",
                "--advert-arm",
                "W",
                "--advert-window-capacity",
                "adaptive",
                "--item-dedupe",
                "--elapsed-windows",
                "--wage",
                "--retention-hours",
                "24,48,72,24",
                "--joiner-after-h",
                "0.5",
                "--joiner-old-h",
                "0.4",
                "--joiner-past-w-h",
                "0.2",
                "--joiner-objects",
                "8",
                "--joiner-window-h",
                "0.4",
            ],
            joiner_after_h=0.5,
            joiner_old_h=0.4,
            joiner_past_w_h=0.2,
            joiner_objects=8,
            joiner_window_h=0.4,
        )
        self.assertIsNotNone(result["joiner"]["index"])
        self.assertEqual(result["joiner"]["objects_in_window"], 4)
        self.assertEqual(result["joiner"]["objects_past_window"], 4)
        self.assertTrue(result["joiner_old_reached_count"])
        self.assertIn("joiner_recovered_count", result)


class JoinerEdge(unittest.TestCase):
    def test_edge_preload_holds_packets_each_side_of_its_window(self):
        c = _campaign(
            servers="4",
            retention_hours="24,48,72",
            wage=True,
            joiner_after_h="48",
            joiner_window_h="24",
            joiner_retention_h="48",
        )
        try:
            index = c._joiner_index()
            self.assertIsNotNone(index)
            server = c.servers[index]
            self.assertEqual(server.window_ms, 24 * 3600_000.0)
            self.assertEqual(server.retention_ms, 48 * 3600_000.0)
            join_ms = 48 * 3600_000.0
            hashes = bench._preload_joiner(
                c, server, join_ms, 24, 1, 12, edge_h=1.0
            )
            self.assertEqual(len(hashes["in"]), 8)
            self.assertEqual(len(hashes["past"]), 4)
            inside_ages = []
            for h in hashes["in"]:
                age = join_ms - c._object_time_ms(server, h)
                self.assertGreaterEqual(age, c.window_margin_ms - 1)
                self.assertLessEqual(
                    age, 24 * 3600_000.0 - c.window_margin_ms + 1
                )
                self.assertIn(h, server.held)
                inside_ages.append(age)
            self.assertTrue(any(age >= 23 * 3600_000.0 for age in inside_ages))
            self.assertTrue(any(age < 23 * 3600_000.0 for age in inside_ages))
            for h in hashes["past"]:
                age = join_ms - c._object_time_ms(server, h)
                self.assertGreaterEqual(age, 24 * 3600_000.0 - 1)
                self.assertLessEqual(age, 25 * 3600_000.0 + 1)
                self.assertIn(h, server.held)
        finally:
            c.close()


class ContinuousText(unittest.TestCase):
    def test_text_span_spreads_injections_and_return_is_absolute(self):
        times = []
        real = bench._inject

        def spy(c, origin, length=60):
            times.append(c.mesh.now)
            return real(c, origin, length)

        with mock.patch.object(bench, "_inject", side_effect=spy):
            result = bench.scenario_t2(
                arm="enum",
                preset="SHORT_FAST",
                n=6,
                seed=1,
                hours=2.0,
                extra=["--object-time", "stamped"],
                text_span_h=2.0,
                return_at_h=1.5,
            )
        self.assertEqual(len(times), 6)
        self.assertAlmostEqual(times[0], 120_000.0)
        self.assertAlmostEqual(times[-1], 120_000.0 + 2 * 3600_000.0)
        self.assertEqual(result["returned_s"], 1.5 * 3600.0)


class AgeNoise(unittest.TestCase):
    def test_noise_is_stable_per_object_and_archive(self):
        c = _campaign(stamp_noise_s="300", retention_hours="72")
        try:
            c.mesh.now = 48 * 3600_000.0
            server = next(iter(c.servers.values()))
            other = next(s for s in c.servers.values() if s is not server)
            obj = c.generator._make_object(server.index, c.mesh.new_packet_id(), 10)
            obj.stamp_ms = 24 * 3600_000
            c.generator.objects[obj.message_hash] = obj
            first = c._object_time_ms(server, obj.message_hash)
            second = c._object_time_ms(server, obj.message_hash)
            elsewhere = c._object_time_ms(other, obj.message_hash)
            self.assertEqual(first, second)
            self.assertNotEqual(first, elsewhere)
            for value in (first, elsewhere):
                self.assertLessEqual(abs(value - obj.stamp_ms), 300_000.0)
        finally:
            c.close()


if __name__ == "__main__":
    unittest.main()
