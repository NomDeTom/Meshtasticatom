"""An addressed SF++ reply takes the reply-hop arm's limit, as the firmware does."""

import unittest

from . import bench


def _campaign(arm):
    return bench._campaign(
        "enum", "SHORT_FAST", 0.1, 1, 60,
        extra=["--mvp", "--reply-hop-limit", arm],
    )


class AddressedReplyHop(unittest.TestCase):
    def test_request_plus_one_sizes_an_addressed_reply(self):
        c = _campaign("request-plus-1")
        try:
            server = next(iter(c.servers.values()))
            obj = c.generator._make_object(0, c.mesh.new_packet_id(), 60)
            c.generator.objects[obj.message_hash] = obj
            sent = []
            c._send_served = lambda *args, **kwargs: sent.append(kwargs.get("hop_limit"))
            c._send_frame(server, 1, obj.message_hash, 0.0, 0, 1, b"x", True, reply_hops=2)
            self.assertEqual(sent[-1], 3)
            self.assertGreaterEqual(c.counters.reply_hop_limited_frames, 1)
        finally:
            c.close()

    def test_fixed_keeps_the_operator_limit(self):
        c = _campaign("fixed")
        try:
            server = next(iter(c.servers.values()))
            obj = c.generator._make_object(0, c.mesh.new_packet_id(), 60)
            c.generator.objects[obj.message_hash] = obj
            sent = []
            c._send_served = lambda *args, **kwargs: sent.append(kwargs.get("hop_limit"))
            c._send_frame(server, 1, obj.message_hash, 0.0, 0, 1, b"x", True, reply_hops=2)
            self.assertIsNone(sent[-1])
            self.assertEqual(c.counters.reply_hop_limited_frames, 0)
        finally:
            c.close()
