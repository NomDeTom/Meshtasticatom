"""The reply hop limit arms at the rule step 2 measures: hops used + 1 or + 2, capped at Hops.

Hand-computed from RoutingModule::getHopLimitForResponse and the plan's step 3: a request with
hop_start 0 is answered at hop 0, otherwise min(Hops, hops used + margin).
"""

import unittest

from . import bench

ARCHIVES = (4, 6, 9)


def _campaign(*flags):
    return bench._campaign(
        "enum",
        "SHORT_FAST",
        1.0,
        1,
        60,
        extra=["--mvp", *flags],
    )


class ReplyHopLimitRule(unittest.TestCase):
    def _limit(self, arm, hops, hop_start=None):
        c = _campaign("--reply-hop-limit", arm)
        try:
            return c._reply_hop_limit(
                c.servers[ARCHIVES[0]], hops, hop_start
            )
        finally:
            c.close()

    def test_fixed_is_the_operator_limit(self):
        self.assertIsNone(self._limit("fixed", 2, 3))

    def test_plus_one_and_plus_two_add_a_margin(self):
        self.assertEqual(self._limit("request-plus-1", 1, 3), 2)
        self.assertEqual(self._limit("request-plus-2", 1, 3), 3)
        self.assertEqual(self._limit("request-plus-2", 0, 3), 2)

    def test_the_operator_hop_limit_caps_every_arm(self):
        self.assertEqual(self._limit("request-plus-1", 2, 3), 3)
        self.assertEqual(self._limit("request-plus-2", 2, 3), 3)
        self.assertEqual(self._limit("request-plus-1", 3, 3), 3)
        self.assertEqual(self._limit("request-plus-2", 3, 3), 3)

    def test_a_zero_hop_request_is_answered_at_zero(self):
        self.assertEqual(self._limit("request-plus-1", 0, 0), 0)
        self.assertEqual(self._limit("request-plus-2", 0, 0), 0)

    def _served_limit(self, arm, hops, hop_start):
        c = _campaign("--reply-hop-limit", arm)
        try:
            server = c.servers[ARCHIVES[0]]
            obj = c.generator._make_object(0, c.mesh.new_packet_id(), 10)
            c.generator.objects[obj.message_hash] = obj
            seen = []
            c._send_served = lambda *args, **kwargs: seen.append(
                kwargs.get("hop_limit")
            )
            c._send_frame(
                server,
                ARCHIVES[1],
                obj.message_hash,
                10,
                0,
                1,
                b"x",
                True,
                reply_hops=hops,
                reply_hop_start=hop_start,
            )
            self.assertEqual(len(seen), 1)
            self.assertEqual(c.reply_hop_limit_counts, {seen[0]: 1})
            return seen[0]
        finally:
            c.close()

    def test_a_plus_one_reply_over_a_one_hop_request_goes_out_at_two(self):
        # An addressed (MVP) reply must carry the arm's limit, not the operator default.
        self.assertEqual(self._served_limit("request-plus-1", 1, 3), 2)

    def test_a_fixed_reply_over_a_one_hop_request_goes_out_at_three(self):
        self.assertEqual(self._served_limit("fixed", 1, 3), 3)

    def test_an_item_request_carries_hops_and_hop_start_to_the_serve(self):
        c = _campaign("--reply-hop-limit", "request-plus-2")
        try:
            seen = []
            c._send_object = (
                lambda server, peer, message_hash, **kwargs: seen.append(
                    (kwargs.get("reply_hops"), kwargs.get("reply_hop_start"))
                )
            )
            c._hashes_for = lambda server, sid, bucket, salt: [b"h" * 32]
            c._recv_item_request(
                c.servers[ARCHIVES[0]],
                {"src": ARCHIVES[1], "bucket": 0, "ids": [1]},
                hops=1,
                hop_start=3,
            )
            self.assertEqual(seen, [(1, 3)])
        finally:
            c.close()


if __name__ == "__main__":
    unittest.main()
