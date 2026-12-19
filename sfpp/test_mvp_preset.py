"""The MVP preset: one switch for the mechanics the firmware ships, and what it set."""

import json
import os
import tempfile
import unittest

from . import bench
from .campaign import Campaign, build_parser


def _campaign(*flags):
    return bench._campaign(
        "enum",
        "SHORT_FAST",
        1.0,
        3,
        60,
        extra=["--window-hours", "24", "--object-time", "stamped", *flags],
    )


class Preset(unittest.TestCase):
    def test_the_switch_turns_on_each_shipped_mechanic(self):
        c = _campaign("--mvp")
        try:
            self.assertTrue(c.hole_ledger)
            self.assertEqual(c.serve_once, "skip")
            self.assertAlmostEqual(c.serve_cooldown_ms, 900_000.0)
            self.assertAlmostEqual(c.listing_cooldown_ms, 900_000.0)
            self.assertTrue(c.advert_window_capacity_adaptive)
            self.assertTrue(c.window_aware_capacity)
            self.assertEqual(c.opts.provide_transport, "addressed")
            self.assertEqual(c.dm_transport, "flood")
            self.assertTrue(c.util_gate)
        finally:
            c.close()

    def test_an_explicit_broadcast_transport_survives_the_preset(self):
        # The preset's transport is the default the firmware ships; an arm that asks for
        # broadcast to price it must not be silently rewritten to addressed.
        c = _campaign("--mvp", "--provide-transport", "broadcast")
        try:
            self.assertEqual(c.opts.provide_transport, "broadcast")
        finally:
            c.close()

    def test_the_result_records_what_the_preset_meant(self):
        c = _campaign("--mvp")
        try:
            report = c.run()
            self.assertEqual(
                report["mvp"],
                {
                    "hole_ledger": True,
                    "serve_once": "skip",
                    "serve_cooldown_s": 900.0,
                    "listing_cooldown_s": 900.0,
                    "window_aware_capacity": True,
                    "known_over_capacity_skip": True,
                    "provide_transport": "addressed",
                    "dm_transport": "flood",
                    "util_gate": True,
                    "pacer_interval_s": 20.0,
                    "pacer_window_s": 600.0,
                    "pacer_max_frames": 30,
                    "serve_fair_share": True,
                    "serve_round_robin": True,
                    "window_quantum_s": 300,
                    "declared_pacing": True,
                    "advert_retry_s": 60,
                    "peer_request_budget": 12,
                    "peer_request_window_s": 600,
                    "strike_decay_s": 3600,
                    "peer_loss": True,
                    "server_ranking": True,
                    "quarantine_settle": True,
                    "hold_unattested": True,
                    "frame_body_max": 166,
                    "legacy_only_paths": [
                        "per-bucket members and (peer, bucket) exchanges",
                        "per-bucket short-ID salt path",
                        "archive_dms",
                        "dm_sent",
                    ],
                    "signature_overhead_bytes": 3,
                },
            )
        finally:
            c.close()

    def test_off_by_default(self):
        opts = build_parser(length_defaults="legacy").parse_args(
            ["--nodes", "8", "--area", "1000", "--servers", "1",
             "--protocol", "enum", "--hours", "0.2", "--no-charts",
             "--traffic-profile", "neutral"]
        )
        c = Campaign(opts, 5)
        try:
            self.assertFalse(c.mvp)
            self.assertFalse(c.hole_ledger)
            self.assertFalse(c.window_aware_capacity)
            self.assertEqual(c.serve_once, "off")
            self.assertEqual(c.opts.provide_transport, "dm")
            self.assertIsNone(c._mvp_report())
        finally:
            c.close()


class Runner(unittest.TestCase):
    def test_the_bench_runner_passes_the_preset_through(self):
        with tempfile.TemporaryDirectory() as directory:
            out = os.path.join(directory, "mvp.json")
            bench.main(
                [
                    "--scenario", "T2", "--arm", "enum", "--preset", "SHORT_FAST",
                    "--n", "1", "--hours", "0.05", "--seed", "2", "--mvp",
                    "--allow-dirty", "--out", out,
                ]
            )
            with open(out, encoding="utf-8") as handle:
                result = json.load(handle)
        self.assertEqual(result["mvp"]["provide_transport"], "addressed")
        self.assertTrue(result["mvp"]["util_gate"])
        self.assertIn("hole_ledger", result)


class WindowCapacity(unittest.TestCase):
    """max(writes, min(window count, 48)), clamped to 4..48, as advertCapacity does."""

    def setUp(self):
        self.c = _campaign("--mvp")
        self.server = next(iter(self.c.servers.values()))

    def tearDown(self):
        self.c.close()

    def _capacity(self, writes, count):
        self.server.write_count = writes
        self.server.last_advert_write_count = 0
        return self.c._whole_window_capacity(self.server, window_count=count)

    def test_the_window_count_carries_a_larger_difference(self):
        self.assertEqual(self._capacity(10, 30), 30)
        self.assertEqual(self._capacity(10, 100), 48)
        self.assertEqual(self._capacity(10, 5), 10)

    def test_the_floor_and_the_sketch_cap(self):
        self.assertEqual(self._capacity(1, 0), 4)
        self.assertEqual(self._capacity(60, 10), 48)

    def test_the_writes_still_count(self):
        self.assertEqual(self._capacity(20, 14), 20)


if __name__ == "__main__":
    unittest.main()
