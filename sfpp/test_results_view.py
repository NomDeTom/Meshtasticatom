"""The campaign results writer: one deterministic campaign-results.json from a fixed directory."""

import json
import shutil
import tempfile
import unittest
from pathlib import Path

from . import results_view as RV

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "sfpp" / "fixtures" / "results_view"


class Writer(unittest.TestCase):
    def test_write_produces_the_results_file_not_a_page(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out"
            path, figures = RV.write(FIXTURE, out)
            self.assertEqual(path.name, "campaign-results.json")
            self.assertEqual(path, out / "campaign-results.json")
            self.assertEqual(figures, [])
            self.assertFalse((out / "view.html").exists())
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(data["schema"], RV.RESULTS_SCHEMA)

    def test_a_no_rule_campaign_still_emits_the_calibration_metrics(self):
        """The calibration specs carry no rule; the utilisation/router tail must still travel."""
        keys = RV._rule_metrics({"rule": None})
        for key in (
            "node_util_p50",
            "node_util_max",
            "node_util_over_25_share",
            "router_util_p50",
            "router_util_p90",
            "router_util_over_25_share",
            "router_node_util_over_25_p90",
            "router_node_util_over_25_max",
        ):
            self.assertIn(key, keys)
            self.assertIn(key, RV.METRIC)

    def test_regenerating_gives_the_same_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            first, _ = RV.write(FIXTURE, Path(tmp) / "one")
            second, _ = RV.write(FIXTURE, Path(tmp) / "two")
            self.assertEqual(first.read_bytes(), second.read_bytes())

    def test_the_command_writes_the_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out"
            self.assertEqual(RV.main([str(FIXTURE), "--out", str(out)]), 0)
            self.assertTrue((out / "campaign-results.json").exists())

    def test_a_no_sfpp_arm_marked_baseline_is_still_a_role(self):
        # The bench marks a --baseline run with "baseline": true, so the no-SF++ arm's own results
        # carry it too. That flag must not turn the arm into a paired off control and drop it.
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "in"
            shutil.copytree(FIXTURE, source)
            for path in (source / "N").glob("*.json"):
                result = json.loads(path.read_text(encoding="utf-8"))
                # The bench shape: `baseline` is a bool and the report's own baseline is beside it.
                result["report_baseline"] = result.get("baseline")
                result["baseline"] = True
                path.write_text(json.dumps(result), encoding="utf-8")
            out = Path(tmp) / "out"
            path, _figures = RV.write(source, out)
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(data["roles"]["no_sfpp"], ["N"])
            self.assertIn("N", data["cells"]["quiet"]["metrics"]["delivery_ratio"]["arms"])

class FunctionalLimit(unittest.TestCase):
    def test_the_utilisation_criterion_is_the_node_p90_and_the_hotspot_is_shown(self):
        # The rule bounds the 90th-percentile node mean utilisation, not the busiest node's time
        # p90: one hub at 37.5% must not void a mesh whose nodes sit at 12.8% p90.
        rule = {
            "functional": {
                "cell_load_separator": "-L",
                "delivery_share_min": 0.5,
                "latency_p90_s_max": 60,
                "node_util_p90_max": 25,
            }
        }

        def entry(cell, arm, share, latency, node_util, busiest):
            return {
                "kind": "on",
                "cell": cell,
                "arm": arm,
                "seed": 1,
                "metrics": {
                    "reach_per_text": share,
                    "reach_ceiling": 1.0,
                    "latency_p90_s": latency,
                    "node_util_p90": node_util,
                    "busiest_node_util_p90": busiest,
                },
            }

        campaign = {
            "rule": rule,
            "entries": [
                entry("SF12-L1", "mvp", 0.60, 20, 12.8, 37.5),  # node p90 passes; hub reported
                entry("SF12-L2", "mvp", 0.60, 20, 30.0, 5.0),   # node p90 fails
            ],
        }
        limits = RV.functional_limits(campaign)
        self.assertEqual(limits["SF12"]["mvp"]["highest_load"], 1.0)
        row = limits["SF12"]["mvp"]["levels"]["1.0"]
        self.assertTrue(row["functional"])
        self.assertEqual(row["node_util_p90"], 12.8)
        self.assertEqual(row["busiest_node_util_p90"], 37.5)
        self.assertFalse(limits["SF12"]["mvp"]["levels"]["2.0"]["functional"])

    def test_the_capacity_rule_reads_density_and_the_density_one_reference(self):
        rule = {"functional": {"cell_load_separator": "-D", "node_util_p90_max": 25,
                               "delivery_within_points": 2}}

        def entry(cell, util, flood):
            return {"kind": "on", "cell": cell, "arm": "nosfpp", "seed": 1,
                    "metrics": {"node_util_p90": util, "delivery_ratio": flood,
                                "reach_per_text": 0.5, "reach_ceiling": 1.0,
                                "latency_p90_s": 1.0}}

        entries = [
            entry("SF9-D1-obs", 10, 0.80),
            entry("SF9-D2-obs", 20, 0.79),   # within the 2-point band -> functional
            entry("SF9-D3-obs", 20, 0.77),   # 3 points below density 1 -> fails
            entry("SF9-D1-fw", 10, 0.70),
            entry("SF9-D2-fw", 26, 0.70),    # node util fails
        ]
        limits = RV.functional_limits({"rule": rule, "entries": entries})
        self.assertEqual(limits["SF9"]["nosfpp"]["obs"]["highest_load"], 2.0)
        self.assertEqual(limits["SF9"]["nosfpp"]["fw"]["highest_load"], 1.0)
        self.assertAlmostEqual(
            limits["SF9"]["nosfpp"]["obs"]["density_1_flood_delivery"], 0.80
        )
        self.assertAlmostEqual(
            limits["SF9"]["nosfpp"]["fw"]["density_1_flood_delivery"], 0.70
        )

    def test_the_highest_load_per_preset_and_arm(self):
        rule = {
            "functional": {
                "cell_load_separator": "-L",
                "delivery_share_min": 0.5,
                "latency_p90_s_max": 60,
                "node_util_p90_max": 25,
            }
        }

        def entry(cell, arm, share, latency, util):
            return {
                "kind": "on",
                "cell": cell,
                "arm": arm,
                "seed": 1,
                "metrics": {
                    "reach_per_text": share,
                    "reach_ceiling": 1.0,
                    "latency_p90_s": latency,
                    "node_util_p90": util,
                    "busiest_node_util_p90": util,
                },
            }

        campaign = {
            "rule": rule,
            "entries": [
                entry("SF12-L0.5", "mvp", 0.60, 20, 10),
                entry("SF12-L1", "mvp", 0.55, 30, 20),
                entry("SF12-L2", "mvp", 0.60, 90, 10),  # latency fails
                entry("SF12-L4", "mvp", 0.40, 20, 10),  # delivery share fails
                entry("SF12-L0.5", "no-sfpp", 0.90, 20, 10),
            ],
        }
        limits = RV.functional_limits(campaign)
        self.assertEqual(limits["SF12"]["mvp"]["highest_load"], 1.0)
        self.assertEqual(limits["SF12"]["no-sfpp"]["highest_load"], 0.5)
        self.assertFalse(limits["SF12"]["mvp"]["levels"]["2.0"]["functional"])
