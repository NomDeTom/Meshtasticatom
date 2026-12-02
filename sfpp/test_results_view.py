"""The campaign results page: fixed numbers from a fixed directory, and the same bytes twice."""

import json
import shutil
import tempfile
import unittest
from pathlib import Path

from . import results_view as RV
from .campaign_runner import metrics_of

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "sfpp" / "fixtures" / "results_view"


def _text(path):
    import re

    page = Path(path).read_text(encoding="utf-8")
    page = re.sub(r"<style.*?</style>", "", page, flags=re.S)
    page = re.sub(r"<svg.*?</svg>", "[SVG]", page, flags=re.S)
    page = re.sub(r"<[^>]+>", " ", page)
    return re.sub(r"\s+", " ", page)


class FixedFixture(unittest.TestCase):
    def test_the_decision_and_its_numbers_are_the_fixture(self):
        with tempfile.TemporaryDirectory() as tmp:
            page, figures = RV.write(FIXTURE, Path(tmp) / "out")
            text = _text(page)
            self.assertIn("busy : B", text)
            self.assertIn("-10 pp", text)
            self.assertIn("Text delivery ratio", text)
            names = {path.name for path in figures}
            self.assertIn("changes-delivery_ratio.svg", names)
            self.assertNotIn("sweep-delivery_ratio.svg", names)

    def test_the_manifest_travels_with_the_page(self):
        with tempfile.TemporaryDirectory() as tmp:
            page, _ = RV.write(FIXTURE, Path(tmp) / "out")
            text = _text(page)
            self.assertIn("a" * 40, text)
            self.assertIn("reference:fixture", text)
            self.assertIn("d" * 64, text)

    def test_regenerating_gives_the_same_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            first, figures = RV.write(FIXTURE, Path(tmp) / "one")
            second, _ = RV.write(FIXTURE, Path(tmp) / "two")
            self.assertEqual(first.read_bytes(), second.read_bytes())
            for path in figures:
                other = Path(tmp) / "two" / "figures" / path.name
                self.assertEqual(path.read_bytes(), other.read_bytes(), path.name)


class StaleFigures(unittest.TestCase):
    def test_a_figure_no_longer_in_the_page_is_removed(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out"
            figures = out / "figures"
            figures.mkdir(parents=True)
            (figures / "sweep-old.svg").write_text("old", encoding="utf-8")
            (figures / "changes-old.svg").write_text("old", encoding="utf-8")
            (figures / "delivery_ratio.svg").write_text("keep", encoding="utf-8")
            RV.write(FIXTURE, out)
            self.assertFalse((figures / "sweep-old.svg").exists())
            self.assertFalse((figures / "changes-old.svg").exists())
            self.assertTrue((figures / "delivery_ratio.svg").exists())


class ScaleAndExtent(unittest.TestCase):
    def test_the_interval_never_leaves_the_plot(self):
        import re

        with tempfile.TemporaryDirectory() as tmp:
            campaign = Path(tmp) / "results"
            shutil.copytree(FIXTURE, campaign)
            for seed, value in ((1, 0.1), (2, 0.9)):
                path = campaign / "B" / f"quiet__s{seed:02d}.json"
                row = json.loads(path.read_text(encoding="utf-8"))
                row["baseline"]["text_on_air_mean"] = value
                path.write_text(json.dumps(row, indent=1) + "\n", encoding="utf-8")
            _page, figures = RV.write(campaign, Path(tmp) / "out")
            svg = (Path(tmp) / "out" / "figures" / "changes-delivery_ratio.svg").read_text(
                encoding="utf-8"
            )
            xs = [float(x) for x in re.findall(r'<line class="bar" x1="([-0-9.]+)"', svg)]
            xs += [float(x) for x in re.findall(r'x2="([-0-9.]+)" y1="[0-9.]+" y2="[0-9.]+" style', svg)]
            self.assertTrue(xs)
            self.assertGreaterEqual(min(xs), RV.DIFF_LEFT - 0.6)
            self.assertLessEqual(max(xs), RV.DIFF_WIDTH - RV.DIFF_RIGHT + 0.6)

    def test_the_change_axis_is_percent_and_the_rule_is_a_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            campaign = Path(tmp) / "results"
            shutil.copytree(FIXTURE, campaign)
            spec = json.loads((campaign / "spec.json").read_text(encoding="utf-8"))
            spec["rule"] = {
                "baseline": "A",
                "decisions": [{"choose": "B", "when": {"delivery_ratio": {"within": 0.1}}}],
            }
            (campaign / "spec.json").write_text(json.dumps(spec), encoding="utf-8")
            RV.write(campaign, Path(tmp) / "out")
            svg = (Path(tmp) / "out" / "figures" / "changes-delivery_ratio.svg").read_text(
                encoding="utf-8"
            )
            self.assertIn("percent change from the baseline", svg)
            self.assertIn('%', svg)
            self.assertGreaterEqual(svg.count('class="threshold"'), 2)
            self.assertIn("+10.0%", svg)
            self.assertIn("-10.0%", svg)

    def test_every_change_chart_has_a_symlog_twin(self):
        with tempfile.TemporaryDirectory() as tmp:
            page, figures = RV.write(FIXTURE, Path(tmp) / "out")
            names = {path.name for path in figures}
            self.assertIn("changes-delivery_ratio.svg", names)
            self.assertIn("changes-delivery_ratio-log.svg", names)
            text = page.read_text(encoding="utf-8")
            self.assertIn('class="log-toggle"', text)
            self.assertIn('class="scale-log" hidden', text)
            self.assertIn("symmetric log", (Path(tmp) / "out" / "figures" / "changes-delivery_ratio-log.svg").read_text(encoding="utf-8"))

    def test_the_page_loads_nothing_from_the_network(self):
        with tempfile.TemporaryDirectory() as tmp:
            page, _ = RV.write(FIXTURE, Path(tmp) / "out")
            text = page.read_text(encoding="utf-8")
            self.assertNotIn("<script src=", text)
            self.assertNotIn("https://", text)
            self.assertIn("log-toggle", text)


class Labels(unittest.TestCase):
    def test_overlapping_symlog_ticks_are_dropped(self):
        values = [-1000, -100, -10, -1, 0, 1, 10, 100, 1000]
        threshold = 10.0
        lo, hi = -1000.0, 1000.0
        mlo, mhi = RV._symlog(lo, threshold), RV._symlog(hi, threshold)
        x = lambda value: 300 + (RV._symlog(value, threshold) - mlo) / (mhi - mlo) * 500
        kept = RV._spaced_ticks(values, x)
        self.assertIn(0.0, kept)
        positions = sorted(x(value) for value in kept)
        for left, right in zip(positions, positions[1:]):
            self.assertGreaterEqual(right - left, 25.9)

    def test_close_thresholds_are_staggered(self):
        x = lambda value: 300 + (value + 20.0) / 40.0 * 500
        rows = RV._stagger([-1.0, 1.0], x)
        self.assertNotEqual(rows[-1.0], rows[1.0])


class Sweep(unittest.TestCase):
    def test_a_campaign_without_a_decision_gets_small_multiples(self):
        with tempfile.TemporaryDirectory() as tmp:
            campaign = Path(tmp) / "results"
            shutil.copytree(FIXTURE, campaign)
            (campaign / "summary.json").unlink()
            page, figures = RV.write(campaign, Path(tmp) / "out")
            names = {path.name for path in figures}
            self.assertIn("sweep-delivery_ratio.svg", names)
            svg = (Path(tmp) / "out" / "figures" / "sweep-delivery_ratio.svg").read_text(
                encoding="utf-8"
            )
            self.assertIn("quiet", svg)
            self.assertIn("busy", svg)
            self.assertIn("A", svg)
            self.assertIn("B", svg)
            self.assertIn("By load", _text(page))
            self.assertIn("sweep-delivery_ratio-log.svg", names)


class Metrics(unittest.TestCase):
    def test_a_bench_result_with_a_boolean_baseline_does_not_crash(self):
        row = {
            "sim_version": "1.59.0",
            "seed": 1,
            "scenario": "T2",
            "baseline": True,
            "sfpp": {},
            "sfpp_enabled": False,
            "d19": {"busiest_node_channel_util_p90": 12.0},
        }
        metrics = metrics_of(row)
        self.assertIsNone(metrics["sfpp_airtime_s"])
        self.assertEqual(metrics["busiest_node_util_p90"], 12.0)

    def test_a_boolean_baseline_is_not_read_as_a_mapping(self):
        row = json.loads((FIXTURE / "A" / "quiet__s01.json").read_text(encoding="utf-8"))
        row["baseline"] = True
        row["sfpp_enabled"] = False
        self.assertIsNone(metrics_of(row)["delivery_ratio"])


class Metadata(unittest.TestCase):
    def test_the_spec_order_is_kept_for_the_axis(self):
        campaign = RV.load_campaign(FIXTURE)
        self.assertEqual(campaign["cells"], ["quiet", "busy"])
        self.assertEqual(campaign["arms"], ["A", "B"])
        self.assertEqual(campaign["baseline"], "A")
        diffs = RV.differences(campaign)
        values = sorted(row["diff"] for row in diffs["delivery_ratio"]["busy"]["B"])
        self.assertEqual(len(values), 2)
        for value in values:
            self.assertAlmostEqual(value, -0.10)


if __name__ == "__main__":
    unittest.main()
