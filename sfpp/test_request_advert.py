"""Request-advert and numbered-reply arms: defaults, switches and the reply fields."""

import unittest

from . import bench

OBSERVER, PEER = 4, 6


def _campaign(*flags):
    return bench._campaign(
        "enum",
        "SHORT_FAST",
        0.2,
        1,
        60,
        extra=["--mvp", "--hole-ledger", "--window-hours", "24", *flags],
    )


def _object(c, node, size=10):
    obj = c.generator._make_object(node, c.mesh.new_packet_id(), size)
    obj.has_reference = True
    c.generator.objects[obj.message_hash] = obj
    c.generator.class_order.setdefault("text", []).append(obj.message_hash)
    return obj


class RequestAdvert(unittest.TestCase):
    def test_the_arm_defaults_off_and_is_a_switch(self):
        c = _campaign()
        try:
            self.assertFalse(c.request_advert)
        finally:
            c.close()
        c = _campaign("--request-advert")
        try:
            self.assertTrue(c.request_advert)
        finally:
            c.close()

    def test_the_request_advert_is_a_serve_direct_range_request(self):
        c = _campaign("--request-advert")
        try:
            c.mesh.now = 1_000.0
            server = c.servers[OBSERVER]
            sent = []
            c._sr_send = lambda src, kind, payload, length, *a, **k: sent.append(
                (kind, payload)
            ) or True
            c._start_window_range(
                server, PEER, 0.0, 1_000.0, 4, serve_direct=True, request_id=7
            )
            self.assertEqual(sent[0][0], "sr:range_request")
            self.assertTrue(sent[0][1]["serve_direct"])
            self.assertEqual(sent[0][1]["request_id"], 7)
            self.assertEqual(c.counters.request_adverts, 1)
        finally:
            c.close()

    def test_the_request_advert_is_its_own_message(self):
        c = _campaign("--request-advert")
        try:
            c.mesh.now = 1_000.0
            sent = []
            c._sr_send = lambda src, kind, payload, length, *a, **k: sent.append(
                (kind, payload)
            ) or True
            c._send_request_advert(c.servers[OBSERVER], PEER, 0.0, 1_000.0, 27, 7)
            self.assertEqual(sent[0][0], "sr:request_advert")
            self.assertEqual(sent[0][1]["c"], 27)
            self.assertEqual(sent[0][1]["request_id"], 7)
            self.assertIn("sketch", sent[0][1])
            self.assertNotIn("serve_direct", sent[0][1])
            self.assertEqual(c.counters.request_adverts, 1)
        finally:
            c.close()

    def test_a_decodable_gap_is_served_directly(self):
        c = _campaign("--request-advert")
        try:
            c.mesh.now = 1_000.0
            server = c.servers[OBSERVER]
            peer = c.servers[PEER]
            both = [_object(c, OBSERVER) for _ in range(2)]
            for obj in both:
                c._archive_text(server, obj.message_hash, path="own")
            c._archive_text(peer, both[0].message_hash, path="own")
            t0, t1 = -1_000_000.0, 10_000.0
            summary = c._range_summary(peer, t0, t1, 4)
            sent = []
            c._send_object = lambda srv, p, h, **k: sent.append((h, k))
            c._recv_request_advert(
                server,
                {
                    "src": PEER,
                    "dst": OBSERVER,
                    "t0": -1000,
                    "t1": 10,
                    "c": 4,
                    "sketch": summary,
                    "request_id": 9,
                    "content_class": c.content_class,
                },
            )
            self.assertEqual(len(sent), 1)
            self.assertEqual(sent[0][1]["reply_total"], 1)
            self.assertEqual(sent[0][1]["request_id"], 9)
            self.assertEqual(c.counters.request_advert_serves, 1)
        finally:
            c.close()

    def test_a_gap_above_capacity_falls_back(self):
        c = _campaign("--request-advert")
        try:
            c.mesh.now = 1_000.0
            server = c.servers[OBSERVER]
            peer = c.servers[PEER]
            for _ in range(6):
                obj = _object(c, OBSERVER)
                c._archive_text(server, obj.message_hash, path="own")
            t0, t1 = -1_000_000.0, 10_000.0
            summary = c._range_summary(peer, t0, t1, 4)
            sent = []
            c._send_object = lambda srv, p, h, **k: sent.append((h, k))
            c._recv_request_advert(
                server,
                {
                    "src": PEER,
                    "dst": OBSERVER,
                    "t0": -1000,
                    "t1": 10,
                    "c": 4,
                    "sketch": summary,
                    "request_id": 9,
                    "content_class": c.content_class,
                },
            )
            self.assertEqual(sent, [])
            self.assertEqual(c.counters.request_advert_fallbacks, 1)
        finally:
            c.close()

    def test_off_the_same_range_request_carries_no_request_advert(self):
        c = _campaign()
        try:
            c.mesh.now = 1_000.0
            server = c.servers[OBSERVER]
            sent = []
            c._sr_send = lambda src, kind, payload, length, *a, **k: sent.append(
                (kind, payload)
            ) or True
            c._start_window_range(server, PEER, 0.0, 1_000.0, 4)
            self.assertNotIn("serve_direct", sent[0][1])
            self.assertEqual(c.counters.request_adverts, 0)
        finally:
            c.close()


class RequestAdvertCapacity(unittest.TestCase):
    def test_the_request_advert_uses_the_gap_capacity(self):
        c = _campaign("--request-advert")
        try:
            c.mesh.now = 1_000.0
            sent = []
            c._sr_send = lambda src, kind, payload, length, *a, **k: sent.append(
                (kind, payload)
            ) or True
            c._start_window_range(
                c.servers[OBSERVER], PEER, 0.0, 1_000.0, 27,
                serve_direct=True, request_id=1,
            )
            self.assertEqual(sent[0][0], "sr:range_request")
            self.assertEqual(sent[0][1]["c"], 27)
            self.assertTrue(sent[0][1]["serve_direct"])
        finally:
            c.close()

    def test_the_listing_hole_sizes_from_the_count_gap(self):
        c = _campaign("--request-advert")
        try:
            c.mesh.now = 1_000.0
            c.ledger_listing_ids[(OBSERVER, 0)] = 25
            c._ledger_for(OBSERVER)
            sizes = []
            c._send_request_advert = (
                lambda srv, peer, t0, t1, capacity, request_id: sizes.append(capacity) or True
            )
            c._ledger_pull_begin = lambda *a, **k: None
            c._ledger_track = lambda *a, **k: None
            c._ledger_send_listing(c.servers[OBSERVER], 0, PEER)
            self.assertEqual(sizes, [27])
        finally:
            c.close()

    def test_the_listing_hole_interval_is_reused(self):
        c = _campaign("--request-advert")
        try:
            c.mesh.now = 1_000.0
            c.ledger_listing_ids[(OBSERVER, 0)] = 25
            c.ledger_listing_bounds[(OBSERVER, 0)] = (-5000.0, 500.0)
            c._ledger_for(OBSERVER)
            captured = []
            c._send_request_advert = (
                lambda srv, peer, t0, t1, capacity, request_id: captured.append((t0, t1, capacity)) or True
            )
            c._ledger_pull_begin = lambda *a, **k: None
            c._ledger_track = lambda *a, **k: None
            c._ledger_send_listing(c.servers[OBSERVER], 0, PEER)
            self.assertEqual(captured[0][:2], (-5000.0, 500.0))
        finally:
            c.close()

    def test_the_q2e_probe_stays_at_four(self):
        c = _campaign()
        try:
            c.mesh.now = 1_000.0
            sent = []
            c._sr_send = lambda src, kind, payload, length, *a, **k: sent.append(
                (kind, payload)
            ) or True
            c._start_window_range(c.servers[OBSERVER], PEER, 0.0, 1_000.0, 27)
            self.assertEqual(sent[0][1]["c"], 4)
            self.assertNotIn("serve_direct", sent[0][1])
        finally:
            c.close()


class ReplySeq(unittest.TestCase):
    def test_off_the_item_frames_carry_no_numbering(self):
        c = _campaign()
        try:
            c.mesh.now = 1_000.0
            server = c.servers[OBSERVER]
            obj = _object(c, OBSERVER)
            c._archive_text(server, obj.message_hash, path="own")
            sent = []
            c._send_served = lambda srv, kind, payload, *a, **k: sent.append(
                (kind, payload)
            )
            sid = c._sid(obj.message_hash)
            c._recv_item_request(
                server, {"src": PEER, "bucket": 0, "ids": [sid], "request_id": 3}
            )
            item = [payload for kind, payload in sent if kind == "sr:item_frame"]
            self.assertTrue(item)
            self.assertNotIn("request_id", item[-1])
            self.assertNotIn("reply_seq", item[-1])
        finally:
            c.close()

    def test_the_reply_carries_request_id_and_x_of_y(self):
        c = _campaign("--reply-seq")
        try:
            c.mesh.now = 1_000.0
            server = c.servers[OBSERVER]
            obj = _object(c, OBSERVER)
            c._archive_text(server, obj.message_hash, path="own")
            sid = c._sid(obj.message_hash)
            sent = []
            c._send_served = lambda srv, kind, payload, *a, **k: sent.append(
                (kind, payload)
            )
            c._recv_item_request(
                server,
                {"src": PEER, "ids": [sid], "request_id": 3, "window": True},
            )
            frame = sent[0][1]
            self.assertEqual(frame["request_id"], 3)
            self.assertEqual(frame["reply_seq"], 0 | (1 << 8))
        finally:
            c.close()

    def test_a_skipped_id_is_counted_in_reply_withheld(self):
        c = _campaign("--reply-seq")
        try:
            c.mesh.now = 1_000.0
            server = c.servers[OBSERVER]
            c._serve_once_decision = lambda *a, **k: "skip"
            sent = []
            c._send_served = lambda srv, kind, payload, *a, **k: sent.append(
                (kind, payload)
            )
            c._recv_item_request(
                server, {"src": PEER, "ids": [7], "request_id": 4, "window": True}
            )
            self.assertEqual(c.counters.serve_once_skipped, 1)
            self.assertEqual(sent, [])
        finally:
            c.close()


if __name__ == "__main__":
    unittest.main()
