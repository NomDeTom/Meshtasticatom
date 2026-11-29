"""The advert's pacing class and the requester's declared-pacing progress deadline.

Hand-computed from SfppExchange.cpp's advertiseWindow/pullDeadlineMs and SketchWire's pacing code.
"""

import unittest

from . import bench
from .campaign import drain_to_pacing_code, pacing_code_to_drain_ms

NOW_MS = 3_010_000.0


def _campaign(*flags):
    return bench._campaign(
        "enum",
        "SHORT_FAST",
        0.1,
        1,
        60,
        extra=["--window-hours", "24", "--object-time", "stamped", *flags],
    )


class Codes(unittest.TestCase):
    def test_the_class_is_the_nearest_at_or_above_the_drain(self):
        self.assertEqual(drain_to_pacing_code(2_000), 1)
        self.assertEqual(drain_to_pacing_code(20_000), 5)
        self.assertEqual(drain_to_pacing_code(32_000), 5)
        self.assertEqual(drain_to_pacing_code(32_001), 6)
        self.assertEqual(drain_to_pacing_code(128_000), 7)
        self.assertEqual(drain_to_pacing_code(200_000), 7)

    def test_the_class_reads_back_to_its_drain(self):
        self.assertEqual(pacing_code_to_drain_ms(0), 0)
        self.assertEqual(pacing_code_to_drain_ms(1), 2_000)
        self.assertEqual(pacing_code_to_drain_ms(5), 32_000)
        self.assertEqual(pacing_code_to_drain_ms(7), 128_000)


class Advert(unittest.TestCase):
    def setUp(self):
        self.c = _campaign("--mvp", "--advert-arm", "W")
        self.c.mesh.now = NOW_MS
        self.server = next(iter(self.c.servers.values()))
        obj = self.c.generator._make_object(0, self.c.mesh.new_packet_id(), 10)
        obj.stamp_ms = NOW_MS
        self.c.generator.objects[obj.message_hash] = obj
        self.server.held[obj.message_hash] = 1
        self.server.bucket[obj.message_hash] = 0
        self.sent = []
        self.c._advert_send = (
            lambda server, payload, length, polite=False: self.sent.append(
                dict(payload)
            )
            or True
        )

    def tearDown(self):
        self.c.close()

    def test_the_advert_declares_the_serve_interval_one_requester_sees(self):
        self.c._advertise_whole_window(self.server)
        self.assertEqual(self.sent[-1]["pacing"], 5)  # 20 s -> 32 s class
        # A requester already queued doubles the round-robin drain to 40 s, so class 6.
        self.c._queue_served_frame(
            self.server, 999, "sr:item_frame", {"src": self.server.index}, 80, 999, None
        )
        self.c._advertise_whole_window(self.server)
        self.assertEqual(self.sent[-1]["pacing"], 6)


class Deadline(unittest.TestCase):
    def setUp(self):
        self.c = _campaign("--mvp", "--advert-arm", "W")
        self.server = next(iter(self.c.servers.values()))
        self.peer = next(i for i in self.c.servers if i != self.server.index)

    def tearDown(self):
        self.c.close()

    def test_the_deadline_uses_the_slower_of_own_drain_and_the_declared_class(self):
        # Own drain 20 s, declared class 6 (64 s): 2 x (3 + 1) x 64 + 30 = 542 s.
        self.c.peer_pacing[(self.server.index, self.peer)] = 6
        self.assertEqual(
            self.c._ledger_progress_ms(3, self.server, self.peer), 542_000.0
        )
        # Without a declared class: 2 x 4 x 20 + 30 = 190 s.
        self.assertEqual(
            self.c._ledger_progress_ms(3, self.server, 999), 190_000.0
        )

    def test_each_frame_extends_the_deadline_at_the_declared_pace(self):
        self.c.peer_pacing[(self.server.index, self.peer)] = 6
        self.c.ledger_inflight[(self.server.index, 7)] = {
            "peer": self.peer,
            "deadline_ms": 0.0,
            "ids": 3,
        }
        self.c.mesh.now = 1_000.0
        self.c._ledger_extend(self.server.index, self.peer)
        self.assertEqual(
            self.c.ledger_inflight[(self.server.index, 7)]["deadline_ms"],
            1_000.0 + 542_000.0,
        )

    def test_without_the_preset_the_old_deadline_is_kept(self):
        c = _campaign("--advert-arm", "W")
        try:
            self.assertEqual(c._ledger_progress_ms(0), 50_000.0)
            self.assertEqual(c._ledger_progress_ms(3), 110_000.0)
        finally:
            c.close()


class Receive(unittest.TestCase):
    def test_an_advert_records_the_peer_pacing_class(self):
        c = _campaign("--mvp", "--advert-arm", "W")
        c.mesh.now = NOW_MS
        try:
            server = next(iter(c.servers.values()))
            peer = next(i for i in c.servers if i != server.index)
            t0, t1 = c._window_bounds()
            local = c._range_summary(server, t0, t1, 48)
            c._recv_whole_window_advert(
                server,
                {
                    "src": peer,
                    "whole_window": True,
                    "count": local.count,
                    "checksum": local.checksum,
                    "c": 48,
                    "sketch": local.sketch(),
                    "pacing": 6,
                    "t0": int(t0 // 1000.0),
                    "t1": int(t1 // 1000.0),
                },
            )
            self.assertEqual(c.peer_pacing[(server.index, peer)], 6)
        finally:
            c.close()


if __name__ == "__main__":
    unittest.main()
