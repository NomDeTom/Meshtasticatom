"""The browser's display rules: direction, clamped CIs, small n and the decision sentence."""

import unittest

from . import results_format as RF
from . import results_view as RV


class Formatting(unittest.TestCase):
    def test_direction_names_the_better_side(self):
        self.assertEqual(RF.better_text("delivery_ratio"), "higher is better")
        self.assertEqual(RF.better_text("m13_tau90_s"), "lower is better")

    def test_a_share_interval_is_clamped_to_zero_and_one(self):
        row = {"mean": 1.0, "lo": -0.2, "hi": 1.268, "n": 5}
        text = RF.format_interval(row, "delivery_ratio", "share")
        self.assertIn("[0.000, 1.000]", text)
        self.assertIn("clamped", text)

    def test_a_negative_tau_interval_is_clamped_to_zero(self):
        row = {"mean": 1.0, "lo": -0.85, "hi": 3.0, "n": 5}
        self.assertIn("[0.00, 3.00]", RF.format_interval(row, "m13_tau90_s", "s"))

    def test_the_table_cell_omits_n_and_the_ci_note(self):
        row = {"mean": 0.61, "lo": 0.1, "hi": 1.1, "n": 2}
        self.assertEqual(RF.format_value(row, "delivery_ratio", "share"), "0.610")

    def test_a_negative_delta_is_not_clamped(self):
        row = {"mean": -0.15, "lo": -0.78, "hi": 0.49, "n": 2}
        text = RF.format_delta(row, "delivery_ratio", "share")
        self.assertIn("-0.15", text)
        self.assertNotIn("clamped", text)

    def test_two_seeds_do_not_get_a_ci(self):
        row = {"mean": 0.61, "lo": 0.1, "hi": 1.1, "n": 2}
        self.assertIn("CI needs n≥3", RF.format_interval(row, "delivery_ratio", "share"))

    def test_a_missing_verdict_names_the_rule(self):
        self.assertEqual(
            RF.decision_text({"arm": None, "reason": "m13_tau90_s missing"}),
            "no verdict (rule: m13_tau90_s missing)",
        )

    def test_the_chosen_arm_is_not_printed_twice(self):
        text = RF.decision_text({"arm": "B", "reason": "B kept delivery within the guard"})
        self.assertEqual(text, "decision: B - kept delivery within the guard")
        self.assertEqual(text.count("B"), 1)

    def test_the_writer_carries_the_display_fields(self):
        data = RV.build_results(RV.load_campaign("sfpp/fixtures/results_view"))
        metric = data["cells"]["busy"]["metrics"]["delivery_ratio"]
        self.assertEqual(metric["better"], "higher")
        self.assertEqual(metric["display"]["N"], "0.540")
        self.assertEqual(
            data["cells"]["busy"]["decision"]["display"],
            "decision: B - kept delivery within the guard",
        )


class StrictJson(unittest.TestCase):
    def test_the_written_file_contains_no_non_finite_token(self):
        import json
        import tempfile
        from pathlib import Path

        def refuse(token):
            raise AssertionError(f"non-finite JSON token {token}")

        with tempfile.TemporaryDirectory() as tmp:
            path = RV.write_results("sfpp/fixtures/results_view", Path(tmp))
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("Infinity", text)
            json.loads(text, parse_constant=refuse)
