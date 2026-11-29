"""Serve-once: the firmware's skip rule and the broadcast-once variant."""

import unittest

from . import bench

HOUR = 3600_000.0
SERVER, FIRST, SECOND = 4, 6, 9


def _campaign(*flags):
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
            "--provide-transport",
            "addressed",
            *flags,
        ],
    )


class ServeOnce(unittest.TestCase):
    def _world(self, *flags):
        c = _campaign(*flags)
        c.mesh.now = HOUR
        obj = c.generator._make_object(0, c.mesh.new_packet_id(), 10)
        obj.stamp_ms = HOUR
        c.generator.objects[obj.message_hash] = obj
        c.servers[SERVER].held[obj.message_hash] = 1
        c.servers[SERVER].bucket[obj.message_hash] = 0
        c._hashes_for = lambda server, sid, bucket, salt: [obj.message_hash]
        c.sent = []
        c._send_served = (
            lambda server, kind, payload, length, dst=None, hop_limit=None, requester=None: c.sent.append(
                (payload.get("hash"), dst)
            )
        )
        return c, obj.message_hash

    def _ask(self, c, requester, sid=1, ids=None):
        named = [sid] if ids is None else list(ids)
        c._recv_item_request(
            c.servers[SERVER], {"src": requester, "bucket": 0, "ids": named}, hops=1
        )

    def test_off_serves_every_requester(self):
        c, message_hash = self._world()
        try:
            self._ask(c, FIRST)
            self._ask(c, SECOND)
            self.assertEqual(c.sent, [(message_hash, FIRST), (message_hash, SECOND)])
            self.assertEqual(c.counters.serve_once_skipped, 0)
            self.assertEqual(c.counters.serve_once_broadcasts, 0)
        finally:
            c.close()

    def test_skip_blocks_a_different_requester_but_not_its_own(self):
        c, message_hash = self._world("--serve-once", "skip")
        try:
            self._ask(c, FIRST)
            self._ask(c, FIRST)
            self._ask(c, SECOND)
            self.assertEqual(
                c.sent, [(message_hash, FIRST), (message_hash, FIRST)]
            )
            self.assertEqual(c.counters.serve_once_skipped, 1)
            self.assertEqual(c.counters.serve_once_broadcasts, 0)
            c.mesh.now += 900_000.0 + 1.0
            self._ask(c, SECOND)
            self.assertEqual(c.sent[-1], (message_hash, SECOND))
        finally:
            c.close()

    def test_a_refused_requester_is_served_once_more_then_refused(self):
        c, message_hash = self._world("--serve-once", "skip")
        try:
            third = 0  # an ordinary node, not one of the three archives
            self._ask(c, FIRST)
            self._ask(c, SECOND)
            self.assertEqual(c.sent, [(message_hash, FIRST)])
            self.assertEqual(c.counters.serve_once_skipped, 1)
            # It asked again: it missed the overheard copy, so the archive serves it once more.
            self._ask(c, SECOND)
            self.assertEqual(c.sent[-1], (message_hash, SECOND))
            self.assertEqual(c.counters.serve_once_skipped, 1)
            # That retry was the one extra serve; a later ask is refused again, no new mark.
            before = len(c.sent)
            self._ask(c, SECOND)
            self.assertEqual(len(c.sent), before)
            self.assertEqual(c.counters.serve_once_skipped, 2)
            # A requester not yet refused is still refused once, then served once more.
            self._ask(c, third)
            self.assertEqual(len(c.sent), before)
            self._ask(c, third)
            self.assertEqual(c.sent[-1], (message_hash, third))
            before = len(c.sent)
            self._ask(c, third)
            self.assertEqual(len(c.sent), before)
        finally:
            c.close()

    def test_a_duplicate_id_in_one_request_does_not_spend_its_own_refusal(self):
        c, message_hash = self._world("--serve-once", "skip")
        try:
            self._ask(c, FIRST)
            self._ask(c, SECOND, ids=[1, 1])
            self.assertEqual(c.sent, [(message_hash, FIRST)])
            self.assertEqual(c.counters.serve_once_skipped, 1)
            self._ask(c, SECOND)
            self.assertEqual(c.sent[-1], (message_hash, SECOND))
        finally:
            c.close()

    def test_a_broadcast_serve_refuses_another_requester_only_once(self):
        c, message_hash = self._world(
            "--serve-once", "skip", "--provide-transport", "broadcast"
        )
        try:
            self._ask(c, FIRST)
            self._ask(c, SECOND)
            self.assertEqual(c.sent, [(message_hash, None)])
            self.assertEqual(c.counters.serve_once_skipped, 1)
            self._ask(c, SECOND)
            self.assertEqual(c.sent[-1], (message_hash, None))
            self.assertEqual(len(c.sent), 2)
            self._ask(c, SECOND)
            self.assertEqual(len(c.sent), 2)
        finally:
            c.close()

    def test_broadcast_once_answers_the_second_requester_to_everyone_then_blocks_all(self):
        c, message_hash = self._world("--serve-once", "broadcast-once")
        try:
            self._ask(c, FIRST)
            self.assertEqual(c.sent, [(message_hash, FIRST)])
            self._ask(c, SECOND)
            self.assertEqual(c.sent[-1], (message_hash, None))
            self.assertEqual(c.counters.serve_once_broadcasts, 1)
            before = len(c.sent)
            self._ask(c, SECOND)
            self._ask(c, FIRST)
            self.assertEqual(len(c.sent), before)
            self.assertEqual(c.counters.serve_once_skipped, 2)
        finally:
            c.close()

    def test_a_zero_cooldown_is_off(self):
        c, message_hash = self._world(
            "--serve-once", "skip", "--serve-cooldown-s", "0"
        )
        try:
            self._ask(c, FIRST)
            self._ask(c, SECOND)
            self.assertEqual(c.sent, [(message_hash, FIRST), (message_hash, SECOND)])
            self.assertEqual(c.counters.serve_once_skipped, 0)
        finally:
            c.close()

    def test_a_broadcast_transport_marks_the_serve_broadcast(self):
        c = _campaign("--serve-once", "skip", "--provide-transport", "broadcast")
        try:
            c.mesh.now = HOUR
            c._note_served(c.servers[SERVER], 1, 0, FIRST)
            self.assertTrue(c.recent_serves[SERVER][0]["broadcast"])
        finally:
            c.close()

    def test_the_result_carries_the_mode_and_counters(self):
        result = bench.scenario_t2(
            arm="enum",
            preset="SHORT_FAST",
            n=5,
            seed=1,
            hours=0.5,
            extra=[
                "--advert-arm",
                "W",
                "--window-hours",
                "24",
                "--provide-transport",
                "addressed",
                "--serve-once",
                "skip",
            ],
        )
        self.assertEqual(result["serve_once"]["mode"], "skip")
        self.assertEqual(result["serve_once"]["cooldown_s"], 900.0)
        self.assertIn("serve_once_skipped", result["sfpp"])
        self.assertIn("serve_once_broadcasts", result["sfpp"])


if __name__ == "__main__":
    unittest.main()
