"""The time-sliced range listing arm and C3's doomed-decode guard."""

import unittest

from . import bench
from . import campaign as C
from .sketchindex import BucketSummary


def _campaign(*extra):
    return bench._campaign(
        "enum",
        "SHORT_FAST",
        0.2,
        1,
        60,
        extra=["--hole-ledger", "--object-time", "stamped", *extra],
    )


class Slices(unittest.TestCase):
    def test_slices_cover_the_whole_interval(self):
        slices = C.range_listing_slices(1000, 5000, 4)
        self.assertEqual(slices[0][0], 1000)
        self.assertEqual(slices[-1][1], 5000)
        self.assertTrue(all(a[1] == b[0] for a, b in zip(slices, slices[1:])))

    def test_one_slice_is_allowed(self):
        self.assertEqual(C.range_listing_slices(0, 10, 1), [(0.0, 10.0)])


class RangeListing(unittest.TestCase):
    def test_off_by_default_and_on_counts_each_slice(self):
        c = _campaign()
        try:
            self.assertFalse(c.range_listing)
            server = next(iter(c.servers.values()))
            peer = next(i for i in c.servers if i != server.index)
            sent = []
            noted = []
            c._sr_send = lambda *args, **kwargs: sent.append(args[0]) or True
            c._ledger_note_difference = (
                lambda server, peer, ids, t0, t1: noted.append((t0, t1, list(ids)))
            )
            c.range_listing = True
            c.range_listing_slices = 4
            c._range_listing_repair(server, peer, 0.0, 4000.0, 48)
            self.assertEqual(c.counters.range_listings_sent, 4)
            self.assertEqual(len(sent), 4)
        finally:
            c.close()

    def test_switches_are_parsed(self):
        c = _campaign("--range-listing", "--doomed-decode-guard")
        try:
            self.assertTrue(c.range_listing)
            self.assertTrue(c.doomed_decode_guard)
        finally:
            c.close()


class RangeListingExchange(unittest.TestCase):
    def _world(self):
        c = _campaign()
        c.mesh.now = 2_000_000.0
        requester = next(iter(c.servers.values()))
        peer = next(i for i in c.servers if i != requester.index)
        obj = c.generator._make_object(0, c.mesh.new_packet_id(), 10)
        obj.stamp_ms = c.mesh.now - 1000.0
        c.generator.objects[obj.message_hash] = obj
        peer_server = c.servers[peer]
        peer_server.held[obj.message_hash] = 1
        peer_server.bucket[obj.message_hash] = 0
        return c, requester, peer_server, obj

    def test_a_dropped_answer_starts_no_hole(self):
        c, requester, peer_server, obj = self._world()
        try:
            c.range_listing = True
            c.range_listing_slices = 1
            c._sr_send = lambda *args, **kwargs: True
            c._range_listing_repair(
                requester, peer_server.index, 0.0, c.mesh.now, 48
            )
            self.assertEqual(c.counters.range_listings_sent, 1)
            self.assertEqual(c._ledger_for(requester.index).size(), 0)
        finally:
            c.close()

    def test_a_received_page_starts_the_hole(self):
        c, requester, peer_server, obj = self._world()
        try:
            c.range_listing = True
            c.range_listing_slices = 1
            sent = []
            c._sr_send = (
                lambda src, kind, payload, length, **kwargs: sent.append(
                    (kind, payload)
                )
                or True
            )
            c._range_listing_repair(
                requester, peer_server.index, 0.0, c.mesh.now, 48
            )
            self.assertEqual(len(sent), 1)
            kind, request = sent[0]
            self.assertEqual(kind, "sr:range_listing")
            replies = []
            c._send_served = (
                lambda server, kind, payload, length, **kwargs: replies.append(
                    payload
                )
            )
            c._recv_range_listing_request(peer_server, request)
            self.assertEqual(len(replies), 1)
            c._recv_range_listing_reply(requester, replies[0])
            hole = c._ledger_for(requester.index).find(
                c.root_hash, c._sid(obj.message_hash)
            )
            self.assertIsNotNone(hole)
            self.assertIsNotNone(hole.source(peer_server.index))
        finally:
            c.close()


class DoomedGuard(unittest.TestCase):
    def test_the_guard_needs_an_earlier_equal_count_failure(self):
        self.assertFalse(C.doomed_decode(10, 10, 8, 0, False))
        self.assertTrue(C.doomed_decode(10, 10, 8, 0, True))
        self.assertTrue(C.doomed_decode(20, 20, 8, 12, False))

    def test_the_counter_fires_for_a_known_equal_count_over_capacity(self):
        c = _campaign("--doomed-decode-guard")
        try:
            server = next(iter(c.servers.values()))
            peer = next(i for i in c.servers if i != server.index)
            local = BucketSummary(8)
            payload = {"count": local.count, "checksum": 1, "sketch": None}
            c.window_decode_failed.add((server.index, peer))
            before = c.counters.doomed_decode_skips
            c._ledger_from_whole_window(server, peer, payload, local, 8, 0.0, 1.0)
            self.assertEqual(c.counters.doomed_decode_skips, before + 1)
        finally:
            c.close()
