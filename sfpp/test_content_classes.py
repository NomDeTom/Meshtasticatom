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
