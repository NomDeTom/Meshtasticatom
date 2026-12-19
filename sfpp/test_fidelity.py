"""Replay identities must reach origin observers and retries without inventing messages."""
import random
import unittest

from . import campaign, replay, traffic
from .test_stationary_demand import _chain
from .test_replay_text_payload import Dummy, _node, _text_packet


class Fidelity(unittest.TestCase):
    def setUp(self):
        self.mesh = _chain("CLIENT")
        self.g = traffic.Generator(self.mesh, random.Random(1), b"x"*16)
        self.g.replay_text_identity = True
        self.row = dict(src=0, portnum=1, length=24, sampling_ref="example")
        self.origins = []
        self.mesh.on_originate = lambda _, p: self.origins.append((p.payload, p.payload in self.g.objects))

    def test_identity_precedes_observer(self):
        for i, tag in enumerate(({}, {"proxy": True}, {"tail": True})):
            replay.emit(self.g, dict(self.row, **tag), replay_row=i)
        self.assertEqual(self.origins, [(h, True) for h in self.g.text_order])
        self.assertEqual(len(set(self.g.text_order)), 3)

    def test_clone_refusal_and_warmup(self):
        replay.emit(self.g, self.row, invisible=True)
        self.mesh.nodes[0].online = False
        replay.emit(self.g, self.row, replay_row=1)
        self.assertFalse(self.g.objects)
        self.mesh.nodes[0].online = True
        self.g.warmup_until_ms = 100
        replay.emit(self.g, self.row, replay_row=2)
        self.assertEqual(len(self.g.objects), 1)
        self.assertFalse(self.g.text_order)
        self.assertFalse(self.g.originated.get("text"))

    def test_packet_only_is_not_application_delivery(self):
        c = Dummy("count")
        c._on_text(_node(), _text_packet())
        self.assertFalse(c.heard_text[0])
        self.assertEqual(c.payload_free_text_deliveries, 1)

    def test_flags(self):
        opts = campaign.build_parser().parse_args(["--payload-free-texts", "count", "--replay-text-identity", "on"])
        self.assertEqual(opts.replay_text_identity, "on")

    def test_retry_snapshot_has_payload(self):
        replay.emit(self.g, dict(self.row, want_ack=True, dst=2), replay_row=0)
        saved, = self.mesh.nodes[0].reliable.values()
        self.assertEqual(saved["packet"].payload, self.g.text_order[0])

    def test_identity_changes_application_only(self):
        import tempfile
        from .test_origin_accounting import _replay_campaign
        results = []
        with tempfile.TemporaryDirectory() as directory:
            for identity in (False, True):
                c = _replay_campaign(directory, [
                    dict(self.row, t=1000.1+i, sampling_ref=str(i), **tag)
                    for i, tag in enumerate(({}, {"proxy": True}, {"tail": True}))], hours=.002)
                c.payload_free_texts = "count"
                c.generator.corrected_counts = True
                c.generator.replay_text_identity = identity
                cls = next(cls for cls in traffic.DEFAULT_MIX if cls.name == "text")
                c.generator._schedule_one(0, cls, 3500)
                report = c.run()
                pop = report["traffic"]["text_packets"]
                self.assertEqual(pop["generated"]["offers"], 1)
                self.assertEqual(pop["replayed"]["offers"], 3)
                self.assertEqual(pop["combined"]["receipts"], report["by_class"]["text"]["receptions"])
                self.assertEqual(report["traffic"]["text_objects"], 4 if identity else 1)
                self.assertFalse(any(None in seen for seen in c.heard_text.values()))
                results.append((pop, report["traffic"]["airtime_ms"], report["observer_packets"]))
        self.assertEqual(*results)
