"""Payload-free replay texts are not received texts and are labelled separately."""

import types
import unittest

from . import campaign as C
from . import mesh as M


class Dummy:
    _on_text = C.Campaign._on_text
    _note_class_reception = C.Campaign._note_class_reception

    def __init__(self, mode="ignore"):
        self.heard_text = {0: set()}
        self.live_text = {0: set()}
        self.generator = types.SimpleNamespace(objects={})
        self.servers = {}
        self.observers = {}
        self.payload_free_texts = mode
        self.payload_free_text_deliveries = 0
        self.payload_free_text_receptions = 0
        self.collisions = []
        self.held = []
        self.archives = []

    def _note_collision(self, h):
        self.collisions.append(h)

    def _note_client_held(self, n, h):
        pass

    def _note_held(self, n, h, path, when=None):
        self.held.append((n, h, path))

    def _archive_text(self, server, h, **k):
        self.archives.append((server, h))


def _text_packet(ident=1, payload=None):
    return M.Packet(ident, 0, 1, 32, kind="text", payload=payload)


def _node(index=0):
    return types.SimpleNamespace(index=index)


class ReplayTextPayload(unittest.TestCase):
    def test_payload_free_text_is_ignored_and_labelled(self):
        c = Dummy()
        c._on_text(_node(), _text_packet())
        self.assertNotIn(None, c.heard_text[0])
        self.assertNotIn(None, c.live_text[0])
        self.assertEqual(c.payload_free_text_deliveries, 1)
        self.assertEqual(c.held, [])
        self.assertEqual(c.collisions, [])

    def test_payload_free_class_reception_is_labeled_not_counted(self):
        c = Dummy()
        c.heard_by_class = {}
        c.observer_by_class = {}
        c.heard_provenance = {}
        c._target_observers = set()
        c._archive_indexes = lambda: set()
        c.warmup_ms = 0
        c.bin_ms = 0
        c.hop_stats = {}
        c.hops_away_hist = {0: {}}
        c.payload_free_text_seen = set()
        c._payload_free_text_count = 0
        c.mesh = types.SimpleNamespace(nodes=[types.SimpleNamespace(role=M.CLIENT)], hop_limit_for=lambda i: 3)
        c._note_class_reception(_node(), _text_packet(), -80.0)
        self.assertEqual(c.heard_by_class, {})
        self.assertEqual(c.payload_free_text_receptions, 1)

    def test_a_real_payload_is_still_received(self):
        c = Dummy()
        h = b"h" * 16
        c._on_text(_node(), _text_packet(payload=h))
        self.assertIn(h, c.heard_text[0])
        self.assertIn(h, c.live_text[0])
        self.assertEqual(c.payload_free_text_deliveries, 0)

    def test_legacy_keeps_none_reception(self):
        c = Dummy(mode="legacy")
        c._on_text(_node(), _text_packet())
        self.assertIn(None, c.heard_text[0])

    def test_cli_flag_defaults_to_ignore_and_accepts_legacy(self):
        parser = C.build_parser(length_defaults="legacy")
        opts = parser.parse_args(["--payload-free-texts", "legacy"])
        self.assertEqual(opts.payload_free_texts, "legacy")
        self.assertEqual(parser.parse_args([]).payload_free_texts, "ignore")


if __name__ == "__main__":
    unittest.main()
