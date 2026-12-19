"""Corrected model flags are the defaults; legacy names select the old behaviour."""

import unittest

from . import campaign as C
from . import mesh as M
from . import traffic as T

DEFAULTS = {
    "busy_union": "exact",
    "capture_lock": "consistent",
    "position_dedup_order": "firmware",
    "interval_units": "firmware",
    "prune_overlap": "firmware",
    "retry_defer_queued": "firmware",
    "dupe_reack": "firmware",
    "payload_free_texts": "ignore",
    "availability_key": "fixed",
}
LEGACY = {
    "busy_union": "legacy",
    "capture_lock": "legacy",
    "position_dedup_order": "legacy",
    "interval_units": "legacy",
    "prune_overlap": "legacy",
    "retry_defer_queued": "legacy",
    "dupe_reack": "legacy",
    "payload_free_texts": "legacy",
}


class CorrectedDefaults(unittest.TestCase):
    def test_parser_defaults_are_the_corrected_modes(self):
        opts = C.build_parser(length_defaults="legacy").parse_args([])
        for name, value in DEFAULTS.items():
            self.assertEqual(getattr(opts, name), value, name)

    def test_legacy_values_parse_and_build_the_old_behaviour(self):
        argv = []
        for name, value in LEGACY.items():
            argv += ["--" + name.replace("_", "-"), value]
        opts = C.build_parser(length_defaults="legacy").parse_args(argv)
        for name, value in LEGACY.items():
            self.assertEqual(getattr(opts, name), value, name)
        conf = M.make_config(preset="MEDIUM_FAST", region="US")
        import random
        mesh = M.build(conf, 3, 3000.0, random.Random(1), min_dist=10.0)
        self.assertEqual(mesh.busy_union, "exact")
        self.assertEqual(mesh.capture_lock, "consistent")
        self.assertEqual(mesh.position_dedup_order, "firmware")
        self.assertEqual(mesh.prune_overlap, "firmware")
        self.assertEqual(mesh.retry_defer_queued, "firmware")
        self.assertEqual(mesh.dupe_reack, "firmware")
        legacy_mesh = M.build(
            conf, 3, 3000.0, random.Random(1), min_dist=10.0,
            busy_union="legacy", capture_lock="legacy",
            position_dedup_order="legacy", prune_overlap="legacy",
            retry_defer_queued="legacy", dupe_reack="legacy",
        )
        self.assertEqual(legacy_mesh.busy_union, "legacy")
        self.assertEqual(legacy_mesh.capture_lock, "legacy")
        gen = T.Generator(legacy_mesh, random.Random(1), b"x" * 32)
        self.assertEqual(gen.interval_units, "firmware")
        legacy_gen = T.Generator(
            legacy_mesh, random.Random(1), b"x" * 32, interval_units="legacy")
        self.assertEqual(legacy_gen.interval_units, "legacy")

    def test_run_metadata_records_every_resolved_flag(self):
        opts = C.build_parser(length_defaults="legacy").parse_args([
            "--nodes", "4", "--hours", "0.05", "--topology", "uniform",
            "--protocol", "none", "--traffic-profile", "neutral",
            "--no-charts", "--allow-dirty",
        ])
        report = C.run_once(opts, seed=1)
        for name, value in DEFAULTS.items():
            self.assertEqual(report["opts"].get(name), value, name)

    def test_run_metadata_records_legacy_values(self):
        argv = [
            "--nodes", "4", "--hours", "0.05", "--topology", "uniform",
            "--protocol", "none", "--traffic-profile", "neutral",
            "--no-charts", "--allow-dirty",
        ]
        for name, value in LEGACY.items():
            argv += ["--" + name.replace("_", "-"), value]
        report = C.run_once(C.build_parser(length_defaults="legacy").parse_args(argv), seed=1)
        for name, value in LEGACY.items():
            self.assertEqual(report["opts"].get(name), value, name)


if __name__ == "__main__":
    unittest.main()
