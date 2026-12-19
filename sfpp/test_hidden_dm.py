import random
import unittest

from sfpp import mesh as M, traffic as T


def mesh():
    return M.build(M.make_config(), 4, 1000, random.Random(7))


class HiddenTransactions(unittest.TestCase):
    def test_fixed_intent_when_key_state_changes(self):
        networks = [mesh(), mesh()]
        generators = []
        cls = T.Class("hidden_dm", 1, 1, 48, 0, 1.0, directed=True, invisible=True)
        for m in networks:
            generator = T.Generator(m, random.Random(7), b"root", mix=(cls,), seed=7)
            generator.configure_hidden_dm({"size_weights": {"48": 1}})
            generators.append(generator)
        for generator in generators:
            generator._schedule_one(0, cls, 100)
        self.assertEqual(generators[0].mesh.transactions.intent_hash(),
                         generators[1].mesh.transactions.intent_hash())
        self.assertEqual(generators[0].mesh.transactions.records,
                         generators[1].mesh.transactions.records)
        target = next(iter(networks[0].transactions.records.values()))["target"]
        networks[0].note_heard(0, target).has_key = True
        for m in networks:
            m.run(100)
        self.assertEqual(networks[0].transactions.report(0)["composed"], 1)
        self.assertEqual(networks[1].transactions.report(0)["refusals"], {"no_key": 1})
        self.assertEqual(networks[0].transactions.intent_hash(), networks[1].transactions.intent_hash())

    def test_explicit_and_implicit_outcomes(self):
        m = mesh()
        m.enable_transactions()
        m.note_heard(0, 1).has_key = True
        packet = m.originate(0, 1, 40, destination=1, want_ack=True, pki=True)
        m._handle_dupe(0, packet, False)
        ack = M.Packet(100, 1, 5, 13, kind="ack", destination=0, request_id=packet.id)
        m._sniff_ack_or_reply(0, ack)
        result = m.transactions.report(0)
        self.assertEqual(result["composed"], 1)
        self.assertEqual(result["implicit_ack"], 1)
        self.assertEqual(result["explicit_success"], 1)
        self.assertEqual(result["combined_success"], 1)

    def test_nak_is_not_success(self):
        m = mesh()
        m.enable_transactions()
        packet = m.originate(0, 1, 40, destination=1, want_ack=True)
        nak = M.Packet(101, 1, 5, 13, kind="nak", destination=0, request_id=packet.id)
        m._sniff_ack_or_reply(0, nak)
        result = m.transactions.report(0)
        self.assertEqual(result["combined_success"], 0)
        self.assertEqual(result["naks"], {"PKI_UNKNOWN_PUBKEY": 1})

    def test_intent_outcomes_keep_offline_target(self):
        m = mesh()
        cls = T.Class("hidden_dm", 1, 1, 48, 0, 1.0, directed=True, invisible=True)
        g = T.Generator(m, random.Random(7), b"root", mix=(cls,), seed=7)
        g.configure_hidden_dm({"size_weights": {"48": 1}})
        g._schedule_one(0, cls, 100)
        row = next(iter(m.transactions.records.values()))
        target = row["target"]
        m.nodes[target].online = False
        m.note_heard(0, target).has_key = True
        m.run(100)
        self.assertEqual(row["target"], target)
        self.assertEqual(m.transactions.report(0)["unavailable_recipient"], 1)
        self.assertEqual(m.transactions.report(0)["composed"], 1)
        self.assertEqual(m.transactions.report(0)["right_censored"], 1)

    def test_retry_exhaustion_and_late_confirmation(self):
        m = mesh()
        m.enable_transactions()
        packet = m.originate(0, 1, 40, destination=1, want_ack=True)
        m.nodes[0].reliable[packet.id]["left"] = 0
        m._do_retransmission(0, packet.id)
        ack = M.Packet(103, 1, 5, 13, kind="ack", destination=0, request_id=packet.id)
        m._sniff_ack_or_reply(0, ack)
        report = m.transactions.report(0)
        self.assertEqual(report["retry_exhausted"], 1)
        self.assertEqual(report["late_explicit"], 1)
        self.assertEqual(report["combined_success"], 0)
        self.assertEqual(report["right_censored"], 0)

    def test_model_replaces_routing_only_when_enabled(self):
        m = mesh()
        routing = T.Class("routing", 5, 1, 29, 0, 1.0, directed=True)
        model = dict(schema="sfpp-hidden-dm-v1", nodes_count=4,
                     size_weights={"48": 1}, dm_per_hour=2,
                     residual_per_hour={"nak_no_channel": 1})
        mix = T.hidden_dm_mix((routing,), model, m.nodes)
        self.assertEqual({c.name for c in mix}, {"hidden_dm", "routing_residual_nak_no_channel"})
        self.assertEqual(sum(dict(mix[0].node_rates).values()), 2)

    def test_campaign_loads_matching_model(self):
        import hashlib
        import json
        from pathlib import Path
        import tempfile
        from sfpp import campaign as C

        profile = T.profile_document("neutral")
        digest = hashlib.sha256(json.dumps(profile, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/"model.json"
            path.write_text(json.dumps(dict(schema="sfpp-hidden-dm-v1", nodes_count=4,
                                            profile_sha256=digest, size_weights={"48": 1},
                                            dm_per_hour=2, residual_per_hour={"ack": 1})))
            opts = C.build_parser(length_defaults="legacy").parse_args([
                "--nodes", "4", "--area", "1000", "--min-dist", "10", "--servers", "1",
                "--protocol", "none", "--hours", ".001", "--no-charts", "--traffic-profile",
                "neutral", "--paired-demand", "--firmware-lengths", "--dm-per-hour", "0.1",
                "--hidden-dm-model", str(path)])
            c = C.Campaign(opts, 7)
            self.addCleanup(c.close)
            self.assertIsNotNone(c.mesh.transactions)
            self.assertIsNotNone(c.generator.hidden_sizes)
            self.assertIn("hidden_dm", {cls.name for cls in c.generator.mix})
            dm = next(cls for cls in c.generator.mix if cls.name == "dm")
            c.generator._schedule_one(0, dm, 100)
            row = next(iter(c.mesh.transactions.records.values()))
            self.assertTrue(row["paired"])
            self.assertFalse(row["hidden"])
