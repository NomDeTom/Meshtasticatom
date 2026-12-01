"""The firmware's 300 s comparison quantum and the one-quantum-either-side match.

Hand-computed from SfppExchange.cpp's windowAges and handleEnumAdvert.
"""

import unittest

from . import bench

NOW_MS = 3_010_000.0
WINDOW_MS = 86_400_000.0
MARGIN_MS = 300_000.0
OBJECT_A_MS = 2_000_000.0
OBJECT_B_MS = 2_800_000.0


def _campaign(*flags):
    return bench._campaign(
        "enum",
        "SHORT_FAST",
        0.1,
        1,
        60,
        extra=["--window-hours", "24", "--object-time", "stamped", *flags],
    )


class Bounds(unittest.TestCase):
    def setUp(self):
        self.c = _campaign("--mvp")
        self.c.mesh.now = NOW_MS

    def tearDown(self):
        self.c.close()

    def test_the_cut_is_anchored_to_the_last_three_hundred_seconds(self):
        # floor(3010 / 300) = 3000 s.
        self.assertEqual(
            self.c._window_bounds(), (-83_100_000.0, 2_700_000.0)
        )

    def test_a_shift_moves_the_cut_one_quantum(self):
        self.assertEqual(
            self.c._quantum_window_bounds(WINDOW_MS, MARGIN_MS, -1),
            (-83_400_000.0, 2_400_000.0),
        )
        self.assertEqual(
            self.c._quantum_window_bounds(WINDOW_MS, MARGIN_MS, 1),
            (-82_800_000.0, 3_000_000.0),
        )

    def test_a_window_at_or_below_the_margin_keeps_the_relative_bounds(self):
        self.assertEqual(
            self.c._quantum_window_bounds(MARGIN_MS, MARGIN_MS),
            (NOW_MS - MARGIN_MS, NOW_MS),
        )

    def test_without_the_preset_the_bounds_stay_relative(self):
        c = _campaign()
        c.mesh.now = NOW_MS
        try:
            self.assertEqual(
                c._window_bounds(),
                (NOW_MS - WINDOW_MS, NOW_MS - MARGIN_MS),
            )
        finally:
            c.close()


class Match(unittest.TestCase):
    def _world(self):
        c = _campaign("--mvp", "--advert-arm", "W")
        c.mesh.now = NOW_MS
        server = next(iter(c.servers.values()))
        for index, stamp in enumerate((OBJECT_A_MS, OBJECT_B_MS)):
            obj = c.generator._make_object(0, c.mesh.new_packet_id(), 10)
            obj.stamp_ms = stamp
            c.generator.objects[obj.message_hash] = obj
            server.held[obj.message_hash] = index + 1
            server.bucket[obj.message_hash] = 0
        return c, server

    def _payload(self, c, server, shift):
        peer = next(i for i in c.servers if i != server.index)
        t0, t1 = c._quantum_window_bounds(
            c.window_ms, c.window_margin_ms, shift
        )
        local = c._range_summary(server, t0, t1, 48)
        return {
            "src": peer,
            "whole_window": True,
            "count": local.count,
            "checksum": local.checksum,
            "c": 48,
            "sketch": local.sketch(),
            "t0": int(t0 // 1000.0),
            "t1": int(t1 // 1000.0),
        }

    def test_an_advert_matches_one_quantum_ahead_without_a_pull(self):
        c, server = self._world()
        try:
            payload = self._payload(c, server, 1)
            self.assertEqual(payload["count"], 2)
            c._recv_whole_window_advert(server, payload)
            self.assertIsNone(c.hole_ledgers.get(server.index))
            self.assertEqual(c.counters.whole_window_failures, 0)
        finally:
            c.close()

    def test_the_nearest_shift_is_the_one_decoded(self):
        c, server = self._world()
        try:
            payload = self._payload(c, server, 0)
            payload["checksum"] = 0xDEAD
            t0, t1, local, matched, _shift, _window = c._match_quantum_advert(
                server, payload, 48
            )
            self.assertFalse(matched)
            self.assertEqual(
                (t0, t1),
                c._quantum_window_bounds(c.window_ms, c.window_margin_ms, 0),
            )
            self.assertEqual(local.count, 1)
        finally:
            c.close()

    def test_the_relative_bounds_would_not_have_matched(self):
        c, server = self._world()
        try:
            payload = self._payload(c, server, 1)
            old = (NOW_MS - WINDOW_MS, NOW_MS - MARGIN_MS)
            local = c._range_summary(server, old[0], old[1], 48)
            self.assertNotEqual(
                (local.count, local.checksum),
                (payload["count"], payload["checksum"]),
            )
        finally:
            c.close()


if __name__ == "__main__":
    unittest.main()


class PeerAndSharedCandidates(unittest.TestCase):
    """SfppExchange.cpp:204-232 tests ownW, peerW and sharedW, each one quantum either side."""

    def setUp(self):
        self.c = _campaign("--mvp", "--advert-arm", "W")
        self.c.mesh.now = NOW_MS
        self.server = next(iter(self.c.servers.values()))
        self.peer = next(i for i in self.c.servers if i != self.server.index)
        # One object inside both windows, one inside the own window only.
        for index, offset_h in enumerate((6, 18)):
            obj = self.c.generator._make_object(
                0, self.c.mesh.new_packet_id(), 10
            )
            obj.stamp_ms = NOW_MS - offset_h * 3600_000.0
            self.c.generator.objects[obj.message_hash] = obj
            self.server.held[obj.message_hash] = index + 1
            self.server.bucket[obj.message_hash] = 0

    def tearDown(self):
        self.c.close()

    def _peer_payload(self, window_ms, shift=0):
        t0, t1 = self.c._quantum_window_bounds(
            window_ms, MARGIN_MS, shift
        )
        local = self.c._range_summary(self.server, t0, t1, 48)
        return {
            "src": self.peer,
            "whole_window": True,
            "count": local.count,
            "checksum": local.checksum,
            "c": 48,
            "sketch": local.sketch(),
            "t0": int(t0 // 1000.0),
            "t1": int(t1 // 1000.0),
            "window_ms": int(window_ms),
        }

    def test_a_peer_window_match_returns_that_candidates_far_edge(self):
        peer_window = 12 * 3600_000.0
        payload = self._peer_payload(peer_window)
        self.assertEqual(payload["count"], 1)
        (
            t0,
            t1,
            local,
            matched,
            shift,
            window,
        ) = self.c._match_quantum_advert(self.server, payload, 48)
        self.assertTrue(matched)
        self.assertEqual(shift, 0)
        self.assertEqual(window, peer_window)
        self.assertEqual(local.count, 1)
        self.assertEqual(
            (t0, t1),
            self.c._quantum_window_bounds(peer_window, MARGIN_MS, 0),
        )
        # The own 24 h window contains the second, older object.
        own_t0, own_t1 = self.c._quantum_window_bounds(
            self.c.window_ms, MARGIN_MS, 0
        )
        self.assertEqual(
            self.c._range_summary(self.server, own_t0, own_t1, 48).count, 2
        )

    def test_a_matched_advert_records_the_matched_window_for_the_settle(self):
        peer_window = 12 * 3600_000.0
        self.c._recv_whole_window_advert(
            self.server, self._peer_payload(peer_window)
        )
        recorded = self.c.peer_advert[(self.server.index, self.peer)]
        self.assertEqual(recorded["window_ms"], peer_window)
        self.assertEqual(recorded["shift"], 0)


class DecodeWindow(unittest.TestCase):
    """SfppExchange.cpp:235-244: decodeShift is the peer window's, and a wider peer window lists."""

    def setUp(self):
        self.c = _campaign("--mvp", "--hole-ledger", "--advert-arm", "W")
        self.c.mesh.now = NOW_MS
        self.server = next(iter(self.c.servers.values()))

    def tearDown(self):
        self.c.close()

    def _payload(self, window_ms, count=5, checksum=123):
        return {
            "count": count,
            "checksum": checksum,
            "window_ms": int(window_ms),
            "sketch": None,
        }

    def test_a_wider_peer_window_is_not_decoded(self):
        peer = 48 * 3600_000.0
        t0, t1, local, matched, shift, window = self.c._match_quantum_advert(
            self.server, self._payload(peer), 48
        )
        self.assertIsNone(local)
        self.assertFalse(matched)
        self.assertEqual(window, peer)
        self.assertEqual(shift, 0)

    def test_a_narrower_peer_window_decodes_on_the_peer_bounds(self):
        peer = 12 * 3600_000.0
        t0, t1, local, matched, shift, window = self.c._match_quantum_advert(
            self.server, self._payload(peer), 48
        )
        self.assertIsNotNone(local)
        self.assertFalse(matched)
        self.assertEqual(window, peer)
        self.assertEqual(
            (t0, t1),
            self.c._quantum_window_bounds(peer, MARGIN_MS, shift),
        )
