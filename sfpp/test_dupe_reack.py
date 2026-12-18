"""A repeated addressed want_ack message is re-ACKed when its ACK is not queued."""

import random
import unittest

from . import mesh as M
from . import traffic as T


def _mesh(mode="firmware"):
    conf = M.make_config(preset="MEDIUM_FAST", region="US")
    return M.build(conf, 3, 3000.0, random.Random(5), min_dist=10.0,
                   dupe_reack=mode)


def _want_ack(mesh):
    p = mesh.originate(
        0, T.TEXT_MESSAGE_APP, 20, kind="text",
        destination=2, want_ack=True, payload=b"x",
    )
    assert p is not None
    return p


class DupeReack(unittest.TestCase):
    def test_repeated_addressed_message_reacks_after_lost_first_ack(self):
        mesh = _mesh("firmware")
        p = _want_ack(mesh)
        mesh.now = 1000.0
        mesh._receive(2, p, -80.0)
        self.assertEqual(mesh.stats["acks_sent"], 1)
        acks = [e for e in mesh.nodes[2].queue
                if e.packet.kind == "ack" and e.packet.request_id == p.id]
        self.assertEqual(len(acks), 1)
        mesh._cancel_sending(2, acks[0].packet.id)
        mesh.now = 6500.0
        mesh._receive(2, p, -80.0)
        self.assertEqual(mesh.stats["acks_sent"], 2)
        self.assertEqual(
            len([e for e in mesh.nodes[2].queue
                 if e.packet.kind == "ack" and e.packet.request_id == p.id]),
            1,
        )

    def test_does_not_enqueue_a_second_ack_while_the_first_is_queued(self):
        mesh = _mesh("firmware")
        p = _want_ack(mesh)
        mesh.now = 1000.0
        mesh._receive(2, p, -80.0)
        mesh.now = 6500.0
        mesh._receive(2, p, -80.0)
        self.assertEqual(mesh.stats["acks_sent"], 1)
        self.assertEqual(
            len([e for e in mesh.nodes[2].queue
                 if e.packet.kind == "ack" and e.packet.request_id == p.id]),
            1,
        )

    def test_default_off_does_not_reack(self):
        mesh = _mesh("off")
        p = _want_ack(mesh)
        mesh.now = 1000.0
        mesh._receive(2, p, -80.0)
        ack = next(e for e in mesh.nodes[2].queue if e.packet.kind == "ack")
        mesh._cancel_sending(2, ack.packet.id)
        mesh.now = 6500.0
        mesh._receive(2, p, -80.0)
        self.assertEqual(mesh.stats["acks_sent"], 1)


if __name__ == "__main__":
    unittest.main()
