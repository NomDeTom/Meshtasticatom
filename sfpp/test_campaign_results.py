"""The campaign-results writer: roles, means, both deltas, and the schema guard."""

import json
import shutil
import tempfile
import unittest
from pathlib import Path

from . import campaign_runner as CR
from . import results_view as RV

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "sfpp" / "fixtures" / "results_view"


class Writer(unittest.TestCase):
    def _data(self):
        return RV.build_results(RV.load_campaign(FIXTURE))

    def test_the_schema_and_roles_are_the_fixture(self):
        data = self._data()
        self.assertEqual(data["schema"], RV.RESULTS_SCHEMA)
        self.assertEqual(data["roles"]["sfpp"], ["A"])
        self.assertEqual(data["roles"]["test"], ["B"])
        self.assertEqual(data["roles"]["no_sfpp"], ["N"])

    def test_each_cell_carries_means_cis_and_both_deltas(self):
        data = self._data()
        busy = data["cells"]["busy"]
        delivery = busy["metrics"]["delivery_ratio"]
        self.assertEqual(set(delivery["arms"]), {"N", "A", "B"})
        self.assertAlmostEqual(delivery["arms"]["N"]["mean"], 0.54, places=6)
        self.assertAlmostEqual(delivery["arms"]["A"]["mean"], 0.61, places=6)
        self.assertAlmostEqual(delivery["arms"]["B"]["mean"], 0.51, places=6)
        self.assertEqual(delivery["arms"]["A"]["n"], 2)
        self.assertAlmostEqual(delivery["arms"]["A"]["lo"], 0.48294, places=5)
        self.assertAlmostEqual(delivery["arms"]["A"]["hi"], 0.73706, places=5)
        self.assertAlmostEqual(delivery["test_vs_sfpp"]["B"]["mean"], -0.10, places=6)
        self.assertAlmostEqual(delivery["sfpp_vs_no_sfpp"]["mean"], 0.07, places=6)
        self.assertAlmostEqual(delivery["sfpp_vs_no_sfpp"]["lo"], -0.05706, places=5)
        self.assertEqual(delivery["test_vs_sfpp"]["B"]["better"], "higher")
        self.assertEqual(busy["decision"]["arm"], "B")

    def test_the_sfpp_only_metrics_delta_against_the_sfpp_baseline(self):
        data = self._data()
        busy = data["cells"]["busy"]
        for key, mean, lo, hi in (
            ("m13_tau90_s", -1.75, -11.2795, 7.7795),
            ("m16_p90_s", -1.75, -11.2795, 7.7795),
            ("m18_airtime_share", -0.055, -0.11853, 0.00853),
            ("sfpp_airtime_s", -5.5, -11.853, 0.853),
        ):
            row = busy["metrics"][key]
            self.assertAlmostEqual(row["test_vs_sfpp"]["B"]["mean"], mean, places=6)
            self.assertAlmostEqual(row["test_vs_sfpp"]["B"]["lo"], lo, places=5)
            self.assertAlmostEqual(row["test_vs_sfpp"]["B"]["hi"], hi, places=5)
            self.assertIsNone(row["sfpp_vs_no_sfpp"])
        self.assertEqual(busy["metrics"]["m13_tau90_s"]["test_vs_sfpp"]["B"]["better"], "lower")

    def test_the_writer_round_trips_and_the_validator_refuses_an_unknown_schema(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = RV.write_results(FIXTURE, Path(tmp) / "out")
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(RV.validate_results(data)["schema"], RV.RESULTS_SCHEMA)
            broken = dict(data, schema="something-else")
            with self.assertRaises(ValueError):
                RV.validate_results(broken)


class Browser(unittest.TestCase):
    def test_the_browser_is_one_static_page_that_reads_the_schema(self):
        text = (ROOT / "sfpp" / "results_browser.html").read_text(encoding="utf-8")
        self.assertIn(RV.RESULTS_SCHEMA, text)
        self.assertNotIn("http://", text)
        self.assertNotIn("https://", text)
        self.assertIn("FileReader", text)

    def test_the_fixture_the_browser_reads_passes_the_writer_validator(self):
        data = RV.build_results(RV.load_campaign(FIXTURE))
        self.assertEqual(RV.validate_results(data)["schema"], RV.RESULTS_SCHEMA)


class Roles(unittest.TestCase):
    def _spec(self, **extra):
        spec = {
            "name": "roles",
            "tool": "bench",
            "base": ["--scenario", "T2", "--arm", "enum"],
            "arms": {"off": [], "on": ["--retry-jitter"]},
            "cells": {"busy": []},
            "seeds": [1],
            "world": "none",
            "rule": {"baseline": "off", "decisions": [{"choose": "on", "when": {}}]},
        }
        spec.update(extra)
        return CR.normalize(spec)

    def test_a_rule_without_roles_is_refused(self):
        with self.assertRaises(CR.SpecError):
            CR.validate_roles(self._spec())

    def test_a_role_that_names_no_arm_is_refused(self):
        spec = self._spec(roles={"no_sfpp": "no-sfpp", "sfpp": "off", "test": ["missing"]})
        with self.assertRaises(CR.SpecError):
            CR.validate_roles(spec)

    def test_the_missing_baseline_arms_are_added(self):
        spec = self._spec(roles={"no_sfpp": "no-sfpp", "sfpp": "sfpp", "test": ["on"]})
        self.assertEqual(spec["arms"]["no-sfpp"], ["--baseline"])
        self.assertEqual(spec["arms"]["sfpp"], [])
        CR.validate_roles(spec)


class Display(unittest.TestCase):
    def test_the_cost_metrics_are_shown_below_the_rule_rows(self):
        metrics = RV.build_results(RV.load_campaign(FIXTURE))["cells"]["busy"]["metrics"]
        keys = list(metrics)
        for key in (
            "reach_per_text",
            "latency_p50_s",
            "latency_p90_s",
            "collisions",
            "channel_utilisation",
            "busiest_node_util_p90",
        ):
            self.assertIn(key, keys)
        self.assertLess(keys.index("delivery_ratio"), keys.index("collisions"))

    def test_the_hearing_shape_is_in_the_collated_view(self):
        metrics = RV.build_results(RV.load_campaign(FIXTURE))["cells"]["busy"]["metrics"]
        for key in (
            "hearing_heard_share",
            "hearing_receivers_mean",
            "hearing_receivers_p50",
            "hearing_receivers_p90",
            "hearing_hops_0_pct",
            "hearing_hops_7_pct",
            "hearing_snr_p10_db",
            "hearing_snr_p50_db",
            "hearing_snr_p90_db",
            "hearing_position_sends",
            "hearing_heard_share_on_air",
            "hearing_receivers_mean_on_air",
        ):
            self.assertIn(key, metrics)

    def test_the_gate_retry_bytes_tally_is_in_the_collated_view(self):
        metrics = RV.build_results(RV.load_campaign(FIXTURE))["cells"]["busy"]["metrics"]
        self.assertIn("delayed_then_close_bytes", metrics)

    def test_a_delta_display_is_not_clamped_to_the_metric_range(self):
        # With three seeds the CI is shown, which is where the clamping used to appear. A delta's
        # negative half is a real result, not a value outside a physical range.
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "results"
            shutil.copytree(FIXTURE, source)
            for path in sorted((source).glob("*/*.json")):
                if path.name in ("manifest.json", "spec.json", "summary.json"):
                    continue
                row = json.loads(path.read_text(encoding="utf-8"))
                row["seed"] = 3
                name = path.stem.replace("__s02", "__s03").replace("__s01", "__s03")
                path.with_name(name + ".json").write_text(json.dumps(row), encoding="utf-8")
            data = RV.build_results(RV.load_campaign(source))
            text = data["cells"]["busy"]["metrics"]["m13_tau90_s"]["test_display"]["B"]
            self.assertNotIn("clamped", text)
            self.assertTrue(text.startswith("-"), text)
