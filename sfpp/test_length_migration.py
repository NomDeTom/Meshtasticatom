import json
from pathlib import Path
import unittest
from unittest.mock import patch

from sfpp import bench, campaign as C, replay


class MigrationModes(unittest.TestCase):
    def test_capture_is_the_default(self):
        opts = C.build_parser().parse_args([])
        self.assertEqual(opts.length_defaults, "capture")
        self.assertTrue(opts.paired_demand)
        self.assertEqual(opts.length_model, "empirical")
        self.assertEqual(opts.replay_text_identity, "on")
        self.assertEqual(opts.payload_free_texts, "count")
        self.assertTrue(opts.firmware_lengths)

    def test_named_legacy_preserves_prior_switches(self):
        opts = C.build_parser().parse_args(["--length-defaults","legacy"])
        self.assertFalse(getattr(opts,"paired_demand",False))
        self.assertEqual(getattr(opts,"length_model","normal"),"normal")
        self.assertEqual(opts.payload_free_texts,"ignore")
        self.assertFalse(opts.firmware_lengths)
        self.assertIsNone(opts.hidden_dm_model)

    def test_payload_free_text_default_follows_selected_mode(self):
        for mode, expected in (("legacy", "ignore"), ("capture", "count")):
            with self.subTest(mode=mode), patch.object(C, "LENGTH_DEFAULTS_MODE", mode):
                parser = C.build_parser()
                self.assertEqual(parser.parse_args([]).payload_free_texts, expected)
                self.assertEqual(parser.parse_args(["--length-defaults", "legacy"]).payload_free_texts, "ignore")
                self.assertEqual(parser.parse_args(["--length-defaults", "capture"]).payload_free_texts, "count")
                self.assertEqual(parser.parse_args(["--payload-free-texts", "legacy"]).payload_free_texts, "legacy")

    def test_capture_mode_explicit_overrides(self):
        opts = C.build_parser().parse_args(["--length-defaults","capture",
                                           "--length-model","normal",
                                           "--payload-free-texts","ignore",
                                           "--no-hidden-dm-model"])
        self.assertTrue(opts.paired_demand)
        self.assertEqual(opts.length_model,"normal")
        self.assertEqual(opts.payload_free_texts,"ignore")
        self.assertIsNone(opts.hidden_dm_model)
        self.assertTrue(opts.firmware_lengths)

    def test_capture_mode_resolves_known_replay_and_mask(self):
        root = Path(__file__).resolve().parent
        spec = json.loads((root/"campaigns/v44m-fidelity-paired.json").read_bytes())
        args = spec["base"]+spec["cells"]["v44m-r1"]+spec["arms"]["packet-m150-control"]
        args += ["--length-defaults","capture"]
        # Remove the explicit control length switches to exercise the capture defaults.
        for flag in ("--length-model","--replay-text-identity"):
            if flag in args:
                i=args.index(flag);del args[i:i+2]
        opts=C.build_parser().parse_args(args)
        C.resolve_capture_inputs(opts,"westcoast-v4-4-relays-measured")
        self.assertEqual(opts.length_model,"empirical")
        self.assertTrue(str(opts.replay).endswith("fidelity-v2/v4-4-pooled-6h-all44-slot1-pplen.json"))
        self.assertTrue(opts.hidden_dm_model.endswith("hidden-dm-v44.json"))
        self.assertFalse(Path(opts.replay).is_absolute())
        self.assertFalse(Path(opts.hidden_dm_model).is_absolute())
        doc=replay.load(opts.replay)
        self.assertTrue(all("sampling_ref" in r for r in doc["packets"]))
        self.assertEqual(C.check_run_coverage(6,0,doc["window"])["measured_h"],6)
        campaign = C.Campaign(opts, 7)
        self.addCleanup(campaign.close)
        self.assertIsNotNone(campaign.length_hash)
        self.assertIsNotNone(campaign.hidden_dm_model)

    def test_capture_rejects_unbound_profile(self):
        opts=C.build_parser().parse_args(["--length-defaults","capture","--traffic-profile","neutral"])
        with self.assertRaises(ValueError):
            C.resolve_capture_inputs(opts,"neutral")

    def test_bench_names_legacy_mode(self):
        opts = bench.build_parser().parse_args(["--scenario", "T2", "--length-defaults", "legacy"])
        self.assertEqual(opts.length_defaults, "legacy")

    def test_legacy_accepts_rows_without_sampling_refs(self):
        opts = C.build_parser().parse_args(["--length-defaults", "legacy"])
        C.validate_capture_replay(opts, {"packets": [{}]})
        opts = C.build_parser().parse_args(["--length-defaults", "capture"])
        with self.assertRaises(ValueError):
            C.validate_capture_replay(opts, {"packets": [{}]})

    def test_bound_model_accepts_position_share_variant(self):
        root = Path(__file__).resolve().parent
        path = root / "fidelity-v2/westcoast-v4-4-length-model.json"
        data = path.read_bytes()
        profile = C.T.profile_document("westcoast-v4-4-relays-measured")
        C.validate_length_model(json.loads(data), data, profile, profile["name"], 275,
                                root / "worlds/275_westcoast-v4-4/topology-dedup.json")
