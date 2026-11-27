"""Tests for buddy push: one buddy per archive, and only the buddy pushes after a silence."""

import unittest

from . import bench

HOUR = 3600_000.0
RETURNING, BUDDY, OTHER = 9, 6, 4


def _campaign(*flags):
    return bench._campaign(
        "enum",
        "SHORT_FAST",
        6.0,
        1,
        60,
        extra=["--advert-arm", "W", "--window-hours", "24", "--object-time", "stamped", *flags],
    )


class BuddyPush(unittest.TestCase):
    def _world(self, *flags, objects=3):
        c = _campaign("--buddy-push", *flags)
        c.mesh.now = 10 * HOUR
        made = []
        for n in range(objects):
            obj = c.generator._make_object(0, c.mesh.new_packet_id(), 10)
            obj.stamp_ms = HOUR + n * 1000
            c.generator.objects[obj.message_hash] = obj
            for holder in (BUDDY, OTHER):
                c.servers[holder].held[obj.message_hash] = n + 1
                c.servers[holder].bucket[obj.message_hash] = 0
            made.append(obj.message_hash)
        c.pushed, c.pulled = [], []
        c._send_object = lambda server, peer, h, **kw: c.pushed.append((server.index, peer, h))
        c._send_item_request = lambda server, peer, bucket, ids, **kw: c.pulled.append((server.index, ids))
        return c, made

    def _advert(self, c, capacity=48):
        t0, t1 = c._window_bounds()
        summary = c._range_summary(c.servers[RETURNING], t0, t1, capacity)
        return {"src": RETURNING, "c": capacity, "count": summary.count,
                "checksum": summary.checksum, "sketch": summary}

    def _hear(self, c, capacity=48):
        for holder in (OTHER, BUDDY):
            c.buddy_heard[(holder, RETURNING)] = 0.0
            c._recv_whole_window_advert(c.servers[holder], self._advert(c, capacity))

    def test_only_the_buddy_pushes(self):
        c, made = self._world()
        try:
            self.assertEqual(c._buddy_of(RETURNING), BUDDY)
            self._hear(c)
            self.assertEqual({(s, p) for s, p, _ in c.pushed}, {(BUDDY, RETURNING)})
            self.assertEqual({h for _, _, h in c.pushed}, set(made))
        finally:
            c.close()

    def test_the_push_stops_at_the_budget(self):
        c, _ = self._world("--push-budget", "2")
        try:
            self._hear(c)
            self.assertEqual(len(c.pushed), 2)
        finally:
            c.close()

    def test_a_gap_beyond_the_sketch_makes_the_buddy_open_a_push_exchange(self):
        c, _ = self._world(objects=8)
        try:
            sent = []
            c._range_send = lambda state, target, *args: sent.append((state["node"], state["push"]))
            self._hear(c, capacity=4)
            self.assertEqual(sorted(sent), [(OTHER, False), (BUDDY, True)])
        finally:
            c.close()

    def test_no_push_without_a_silence(self):
        c, _ = self._world()
        try:
            for holder in (OTHER, BUDDY):
                c.buddy_heard[(holder, RETURNING)] = c.mesh.now - 30_000.0
                c._recv_whole_window_advert(c.servers[holder], self._advert(c))
            self.assertEqual(c.pushed, [])
        finally:
            c.close()

    def test_an_unreachable_buddy_leaves_the_pull_as_it_was(self):
        # The same world, buddy push on and off, with no route to any archive.
        results = []
        for on in (True, False):
            c = _campaign(*(["--buddy-push"] if on else []))
            try:
                c.mesh.now = 10 * HOUR
                made = []
                for n in range(3):
                    obj = c.generator._make_object(0, c.mesh.new_packet_id(), 10)
                    obj.stamp_ms = HOUR + n * 1000
                    c.generator.objects[obj.message_hash] = obj
                    c.servers[BUDDY].held[obj.message_hash] = n + 1
                    c.servers[BUDDY].bucket[obj.message_hash] = 0
                    made.append(obj.message_hash)
                c._path = lambda a, b: None
                pushed, pulled = [], []
                c._send_object = lambda s, p, h, **kw: pushed.append(h)
                c._send_item_request = lambda s, p, b, ids, **kw: pulled.append((s.index, p, list(ids)))
                t0, t1 = c._window_bounds()
                summary = c._range_summary(c.servers[BUDDY], t0, t1, 48)
                c.buddy_heard[(RETURNING, BUDDY)] = 0.0
                c._recv_whole_window_advert(
                    c.servers[RETURNING],
                    {"src": BUDDY, "c": 48, "count": summary.count,
                     "checksum": summary.checksum, "sketch": summary},
                )
                results.append((pushed, pulled))
                if on:
                    self.assertIsNone(c._buddy_of(RETURNING))
            finally:
                c.close()
        self.assertEqual(results[0][0], [])
        self.assertTrue(results[0][1])
        self.assertEqual(results[0], results[1])

    def test_a_return_the_buddy_never_hears_counts_as_out_of_range(self):
        c, _ = self._world()
        try:
            c.buddy_note_return(RETURNING)
            self.assertEqual(c.buddy_report()["returns_out_of_range"], 1)
            c.mesh.now += 1000.0
            c._buddy_note_advert(c.servers[BUDDY], self._advert(c))
            self.assertEqual(c.buddy_report()["returns_out_of_range"], 0)
        finally:
            c.close()


class BuddyRules(unittest.TestCase):
    def _loss_world(self):
        c = _campaign("--buddy-push", "--buddy-rule", "loss")
        # 4-6 is clean both ways; every pair involving 9 loses every other advert.
        for seq in range(1, 11):
            for a, b in ((4, 6), (6, 4)):
                c._buddy_note_advert(c.servers[a], {"src": b, "seq": seq})
            for a, b in ((4, 9), (9, 4), (6, 9), (9, 6)):
                c._buddy_note_advert(c.servers[a], {"src": b, "seq": 2 * seq})
        c.mesh.now = 2 * HOUR
        return c

    def test_nearest_is_the_same_on_two_runs_and_mutual_where_it_can_be(self):
        tables = []
        for _ in range(2):
            c = _campaign("--buddy-push")
            try:
                tables.append(dict(c._buddy_assign()))
            finally:
                c.close()
        self.assertEqual(tables[0], tables[1])
        mutual = [a for a, b in tables[0].items() if tables[0].get(b) == a]
        self.assertGreaterEqual(len(mutual), 2)
        self.assertEqual(sorted(tables[0]), [4, 6, 9])

    def test_loss_pairs_the_clean_link_and_is_the_same_on_two_runs(self):
        tables = []
        for _ in range(2):
            c = self._loss_world()
            try:
                tables.append(dict(c._buddy_assign()))
                self.assertGreater(c.buddy_loss[(4, 9)][0], 0.3)
                self.assertLess(c.buddy_loss[(4, 6)][0], 0.01)
            finally:
                c.close()
        self.assertEqual(tables[0], tables[1])
        self.assertEqual(tables[0][4], 6)
        self.assertEqual(tables[0][6], 4)

    def test_the_loss_rule_charges_one_byte_per_advert_and_nearest_none(self):
        sizes = {}
        for rule in ("nearest", "loss"):
            c = _campaign("--buddy-push", "--buddy-rule", rule)
            try:
                c._advertise_whole_window(c.servers[4])
                sizes[rule] = c.counters.advert_bytes
            finally:
                c.close()
        self.assertEqual(sizes["loss"] - sizes["nearest"], 1)


class BuddyResult(unittest.TestCase):
    def test_the_result_carries_the_push_and_duplicate_counters(self):
        result = bench.scenario_t2(
            arm="enum", preset="SHORT_FAST", n=3, seed=1, hours=0.3,
            extra=["--advert-arm", "W", "--window-hours", "24", "--buddy-push"],
        )
        for key in ("duplicate_item_frames", "buddy_triggers", "buddy_push_exchanges", "buddy_push_objects"):
            self.assertIn(key, result["sfpp"])
        self.assertEqual(result["buddy_push"]["rule"], "nearest")


if __name__ == "__main__":
    unittest.main()
