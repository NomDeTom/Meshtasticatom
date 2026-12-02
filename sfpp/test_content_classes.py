"""Content classes at the firmware's current behaviour: text only.

Hand-computed from SfppExchange's contentClass guards and SketchWire's absent-field encoding.
Anything the plan describes that this firmware does not do (archiving other classes, advertising a
class by setting or request) is deliberately not modelled here.
"""

import unittest

from . import bench

NOW_MS = 3_010_000.0
CONTENT_CLASS_TEXT = 1


def _campaign(*flags):
    return bench._campaign(
        "enum",
        "SHORT_FAST",
        0.1,
        1,
        60,
        extra=["--window-hours", "24", "--object-time", "stamped", "--mvp", *flags],
    )


class Advert(unittest.TestCase):
    def setUp(self):
        self.c = _campaign("--advert-arm", "W")
        self.c.mesh.now = NOW_MS
        self.server = next(iter(self.c.servers.values()))
        self.peer = next(i for i in self.c.servers if i != self.server.index)

    def tearDown(self):
        self.c.close()

    def _advert(self, content_class=CONTENT_CLASS_TEXT, archived_classes=1):
        t0, t1 = self.c._window_bounds()
        capacity = 4
        summary = self.c._range_summary(self.server, t0, t1, capacity)
        return {
            "src": self.peer,
            "whole_window": True,
            "t0": int(t0 // 1000.0),
            "t1": int(t1 // 1000.0),
            "c": capacity,
            "count": summary.count,
            "checksum": summary.checksum,
            "sketch": summary,
            "content_class": content_class,
            "archived_classes": archived_classes,
        }

    def test_an_advert_for_another_class_is_ignored(self):
        self.c._recv_whole_window_advert(self.server, self._advert(content_class=3))
        self.assertNotIn((self.server.index, self.peer), self.c.peer_advert)

    def test_a_text_advert_is_taken_and_its_class_mask_cached(self):
        self.c._recv_whole_window_advert(self.server, self._advert())
        self.assertIn((self.server.index, self.peer), self.c.peer_advert)
        self.assertEqual(
            self.server.peer_archived_classes[self.peer], 1
        )


class Requests(unittest.TestCase):
    def setUp(self):
        self.c = _campaign()
        self.c.mesh.now = NOW_MS
        self.server = next(iter(self.c.servers.values()))
        self.peer = next(i for i in self.c.servers if i != self.server.index)
        obj = self.c.generator._make_object(0, self.c.mesh.new_packet_id(), 10)
        self.c.generator.objects[obj.message_hash] = obj
        self.server.held[obj.message_hash] = 1
        self.server.bucket[obj.message_hash] = 0
        self.message_hash = obj.message_hash
        self.sent = []
        self.c._send_served = lambda *args, **kwargs: self.sent.append(args)
        self.c._send_object = lambda *args, **kwargs: self.sent.append(args)

    def tearDown(self):
        self.c.close()

    def test_an_enum_request_for_another_class_is_ignored(self):
        self.c._recv_enum_request(
            self.server,
            {"src": self.peer, "bucket": 0, "content_class": 3},
        )
        self.assertEqual(self.sent, [])

    def test_an_item_request_for_another_class_is_ignored(self):
        self.c._recv_item_request(
            self.server,
            {"src": self.peer, "bucket": 0, "ids": [self.c._sid(self.message_hash)],
             "content_class": 3},
        )
        self.assertEqual(self.sent, [])

    def test_an_item_frame_carrying_an_advert_only_field_is_refused(self):
        key = self.c._frame_key(b"x" * 16)
        self.c._offer_frame(
            0,
            {
                "src": self.peer,
                "hash": b"x" * 16,
                "part": b"z",
                "index": 0,
                "total": 1,
                "meta": {},
                "archived_classes": 1,
            },
        )
        self.assertNotIn(key, self.c.frame_slots.get(0, {}))


if __name__ == "__main__":
    unittest.main()


class AdvertRequestAndNotHeld(unittest.TestCase):
    """The two receive paths this firmware guards on the text class (SfppExchange.cpp:650,784)."""

    def setUp(self):
        self.c = _campaign("--advert-arm", "W", "--hole-ledger")
        self.c.mesh.now = NOW_MS
        self.server = next(iter(self.c.servers.values()))
        self.peer = next(i for i in self.c.servers if i != self.server.index)

    def tearDown(self):
        self.c.close()

    def _answer(self, request):
        scheduled = []
        original = self.c.mesh.at
        self.c.mesh.at = lambda when, fn: scheduled.append(fn)
        try:
            self.c._recv_advert_request(self.server, request)
        finally:
            self.c.mesh.at = original
        return scheduled

    def test_an_advert_request_for_another_class_is_ignored(self):
        scheduled = self._answer(
            {"src": self.peer, "dst": None, "content_class": 2}
        )
        self.assertEqual(scheduled, [])
        self.assertIsNone(self.server.last_advert_answer_ms)

    def test_a_text_advert_request_is_answered_once_per_cooldown(self):
        scheduled = self._answer(
            {"src": self.peer, "dst": None, "content_class": CONTENT_CLASS_TEXT}
        )
        self.assertEqual(len(scheduled), 1)
        before = self.c.counters.whole_window_adverts
        scheduled[0]()
        self.assertEqual(self.c.counters.whole_window_adverts, before + 1)
        again = self._answer(
            {"src": self.peer, "dst": None, "content_class": CONTENT_CLASS_TEXT}
        )
        self.assertEqual(again, [])

    def test_a_not_held_for_another_class_is_ignored(self):
        ledger = self.c._ledger_for(self.server.index)
        ledger.note_hole(self.c.root_hash, 7, self.peer, 0, self.c.mesh.now)
        self.c._recv_not_held(
            self.server,
            {
                "src": self.peer,
                "dst": self.server.index,
                "content_class": 2,
                "ids": [7],
            },
        )
        self.assertFalse(
            ledger.find(self.c.root_hash, 7).source(self.peer)["struck"]
        )

    def test_a_text_not_held_strikes_only_the_ids_it_names(self):
        ledger = self.c._ledger_for(self.server.index)
        for sid in (7, 8):
            ledger.note_hole(
                self.c.root_hash, sid, self.peer, 0, self.c.mesh.now
            )
        self.c.ledger_inflight[(self.server.index, 7)] = {
            "peer": self.peer,
            "deadline_ms": self.c.mesh.now + 60_000.0,
            "ids": 2,
            "pull": None,
        }
        self.c._recv_not_held(
            self.server,
            {
                "src": self.peer,
                "dst": self.server.index,
                "content_class": CONTENT_CLASS_TEXT,
                "ids": [7],
            },
        )
        self.assertTrue(
            ledger.find(self.c.root_hash, 7).source(self.peer)["struck"]
        )
        self.assertFalse(
            ledger.find(self.c.root_hash, 8).source(self.peer)["struck"]
        )


class SecondClass(unittest.TestCase):
    """The volume run's arm: one more class in the archive beside text."""

    def test_the_arm_holds_text_and_position_and_the_advert_declares_both(self):
        c = _campaign("--archive-class", "position")
        try:
            c.mesh.now = NOW_MS
            server = next(iter(c.servers.values()))
            text = c.generator._make_object(
                server.index, c.mesh.new_packet_id(), 10, kind="text"
            )
            position = c.generator._make_object(
                server.index, c.mesh.new_packet_id(), 10, kind="position"
            )
            for obj in (text, position):
                c.generator.objects[obj.message_hash] = obj
                c.generator.class_order.setdefault(obj.kind, []).append(
                    obj.message_hash
                )
                c._archive_text(server, obj.message_hash, path="own")
            self.assertIn(text.message_hash, server.held)
            self.assertIn(position.message_hash, server.held)
            self.assertEqual(c.archived_mask, 3)
        finally:
            c.close()

    def test_the_second_class_keeps_its_rate_when_text_is_replayed(self):
        # The replay sets text_scale to zero to suppress synthetic text; the class arm is measured.
        c = _campaign("--archive-class", "position")
        try:
            c.generator.text_scale = 0.0
            c.generator.schedule(1_200_000.0)
            c.mesh.run(1_200_000.0)
            self.assertGreater(c.generator.originated["position"], 0)
            self.assertEqual(c.generator.originated["text"], 0)
        finally:
            c.close()

    def test_a_queued_text_frame_is_served_before_a_position_frame(self):
        c = _campaign("--archive-class", "position")
        try:
            c.mesh.now = NOW_MS
            server = next(iter(c.servers.values()))
            requester = next(i for i in c.servers if i != server.index)
            sent = []
            c._emit_sr = lambda *args, **kwargs: sent.append(args[2])
            c._queue_served_frame(
                server, requester, "sr:item_frame",
                {"src": server.index, "dst": requester, "content_class": 3},
                10, requester, None,
            )
            c._queue_served_frame(
                server, requester, "sr:item_frame",
                {"src": server.index, "dst": requester},
                10, requester, None,
            )
            c._drain_serve_frame(server)
            self.assertEqual(sent[0].get("content_class"), None)
        finally:
            c.close()
