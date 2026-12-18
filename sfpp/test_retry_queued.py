"""A retry whose original is still queued defers without spending an attempt."""

import random
import unittest

from . import mesh as M
from . import traffic as T


def _mesh(mode="firmware"):
    conf = M.make_config(preset="MEDIUM_FAST", region="US")
    return M.build(
        conf, 3, 3000.0, random.Random(5), min_dist=10.0,
        retry_defer_queued=mode,
    )


def _originate(mesh):
    p = mesh.originate(
        0, T.TEXT_MESSAGE_APP, 20, kind="text",
        destination=2, want_ack=True, payload=b"x",
    )
    self_check = mesh.nodes[0].reliable[p.id]
    retry_t = [t for (t, _seq, _fn, tok) in mesh._queue if tok is self_check["token"]][0]
    return p, retry_t


class RetryQueued(unittest.TestCase):
    def test_defer_without_consuming_an_attempt_while_original_is_queued(self):
        mesh = _mesh("firmware")
        p, retry_t = _originate(mesh)
        self.assertEqual([(e.packet.id, e.sent) for e in mesh.nodes[0].queue],
                         [(p.id, False)])
        left_before = mesh.nodes[0].reliable[p.id]["left"]
        mesh.now = retry_t
        mesh._do_retransmission(0, p.id)
        self.assertEqual([(e.packet.id, e.sent) for e in mesh.nodes[0].queue],
                         [(p.id, False)])
        self.assertEqual(mesh.nodes[0].reliable[p.id]["left"], left_before)
        self.assertEqual(mesh.stats["reliable_retx"], 0)
        self.assertEqual(mesh.nodes[0].reliable[p.id]["initial"], left_before)

    def test_retry_consumes_an_attempt_once_the_queue_is_clear(self):
        mesh = _mesh("firmware")
        p, retry_t = _originate(mesh)
        mesh.nodes[0].queue.clear()
        mesh.now = retry_t
        mesh._do_retransmission(0, p.id)
        self.assertEqual(mesh.nodes[0].reliable[p.id]["left"], 3)
        self.assertEqual(mesh.stats["reliable_retx"], 1)
        self.assertEqual(len(mesh.nodes[0].queue), 1)

    def test_default_off_keeps_the_duplicate_queue_entry(self):
        mesh = _mesh("off")
        p, retry_t = _originate(mesh)
        mesh.now = retry_t
        mesh._do_retransmission(0, p.id)
        self.assertEqual(len(mesh.nodes[0].queue), 2)
        self.assertEqual(mesh.nodes[0].reliable[p.id]["left"], 3)
        self.assertEqual(mesh.stats["reliable_retx"], 1)


if __name__ == "__main__":
    unittest.main()
