"""A run may not outlast its packet history or observer mask.

`--hours` is the whole run, warm-up included (campaign.py `duration_ms`, `warmup_ms`), and a
replay only supplies rows inside its own window, so a replay or uptime mask shorter than the
run silently leaves the end of the run with no outside traffic or no observers. The guard
refuses that at start-up; these tests pin the cases the coverage plan lists.
"""

import json
import math
import tempfile
import unittest
from pathlib import Path

from sfpp import campaign as C

HOUR = 3600.0


class CoverageRule(unittest.TestCase):
    def test_replay_shorter_than_run_is_refused(self):
        with self.assertRaises(ValueError):
            C.check_run_coverage(12, 0, replay_window=[0.0, 6 * HOUR])

    def test_warm_up_inside_run_covered_by_same_window_passes(self):
        out = C.check_run_coverage(6, 1, replay_window=[0.0, 6 * HOUR])
        self.assertEqual(out["measured_h"], 5.0)
        self.assertEqual(out["replay_coverage_h"], 6.0)

    def test_one_hour_more_than_the_window_is_refused(self):
        with self.assertRaises(ValueError):
            C.check_run_coverage(7, 1, replay_window=[0.0, 6 * HOUR])

    def test_exactly_covered_run_passes(self):
        out = C.check_run_coverage(6, 0, replay_window=[100.0, 100.0 + 6 * HOUR],
                                   mask_window=[100.0, 100.0 + 6 * HOUR])
        self.assertEqual(out["mask_coverage_h"], 6.0)

    def test_mask_shorter_than_run_is_refused(self):
        with self.assertRaises(ValueError):
            C.check_run_coverage(36, 6, mask_window=[0.0, 6 * HOUR])

    def test_bad_durations_are_refused(self):
        for hours, warmup in ((-1, 0), (float("nan"), 0), (6, 6), (6, 7), (0, 0), (6, -1)):
            with self.subTest(hours=hours, warmup=warmup), self.assertRaises(ValueError):
                C.check_run_coverage(hours, warmup)

    def test_malformed_window_is_refused(self):
        with self.assertRaises(ValueError):
            C.check_run_coverage(1, 0, replay_window=[0.0])

    def test_no_replay_or_mask_records_none(self):
        out = C.check_run_coverage(36, 6)
        self.assertIsNone(out["replay_coverage_h"])
        self.assertIsNone(out["mask_coverage_h"])


def _campaign(extra, hours):
    opts = C.build_parser(length_defaults="legacy").parse_args([
        "--nodes", "4", "--area", "1000", "--min-dist", "10", "--servers", "1",
        "--protocol", "none", "--hours", str(hours), "--no-charts",
        "--preset", "SHORT_FAST", "--region", "US", *extra])
    return C.Campaign(opts, 7)


class CampaignStartUp(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.root = Path(self.folder.name)

    def tearDown(self):
        self.folder.cleanup()

    def _write(self, name, window, **extra):
        path = self.root / name
        path.write_text(json.dumps(dict(window=window, **extra)))
        return str(path)

    def test_short_replay_refuses_the_campaign(self):
        replay = self._write("replay.json", [0.0, 0.5 * HOUR], packets=[])
        with self.assertRaises(ValueError):
            _campaign(["--replay", replay], 1)

    def test_short_uptime_mask_refuses_the_campaign(self):
        mask = self._write("mask.json", [0.0, 0.5 * HOUR], mask={})
        with self.assertRaises(ValueError):
            _campaign(["--observer-uptime-mask", mask], 1)

    def test_covering_replay_and_mask_start(self):
        replay = self._write("replay.json", [0.0, HOUR], packets=[])
        mask = self._write("mask.json", [0.0, HOUR], mask={})
        c = _campaign(["--replay", replay, "--observer-uptime-mask", mask], 1)
        self.assertEqual(c.coverage["replay_coverage_h"], 1.0)
        self.assertEqual(c.coverage["mask_coverage_h"], 1.0)


# Specs run before the guard whose observer mask is shorter than the run, kept for their record.
# 2026-12-19: Test 2 ran 36 h (6 h warm-up) with the 6 h all-44 mask and no replay, so its
# observer-masked measures cover only the first 6 h; it is to be rerun on tiled inputs.
LEGACY_UNCOVERED = {"v44m-test2-stationary"}


def _value(args, key, default=None):
    value = default
    for index, arg in enumerate(args):
        if arg == key and index + 1 < len(args):
            value = args[index + 1]
    return value


_WINDOWS = {}


def _window(root, path):
    if not path:
        return None
    if path in _WINDOWS:
        return _WINDOWS[path]
    candidate = root / path if (root / path).exists() else root / "sfpp" / path
    _WINDOWS[path] = json.loads(candidate.read_text()).get("window")
    return _WINDOWS[path]


def _tiled(window, tile, hours):
    if window is None:
        return None
    span = window[1] - window[0]
    count = math.ceil(hours * 3600.0 / span - 1e-9) if tile == "auto" else int(tile)
    return [window[0], window[0] + count * span]


class CampaignSpecs(unittest.TestCase):
    def test_every_spec_covers_its_runs(self):
        root = Path(__file__).resolve().parent.parent
        checked = 0
        for path in sorted((root / "sfpp" / "campaigns").glob("*.json")):
            spec = json.loads(path.read_text())
            if not isinstance(spec, dict) or not isinstance(spec.get("cells"), dict) \
                    or not isinstance(spec.get("arms"), dict):
                continue
            for cell, cell_args in spec["cells"].items():
                for arm, arm_args in spec["arms"].items():
                    args = list(spec.get("base") or []) + list(cell_args or []) + list(arm_args or [])
                    hours = float(_value(args, "--hours", 72.0))
                    warmup = float(_value(args, "--warmup-hours", 0.0) or 0.0)
                    replay = _window(root, _value(args, "--replay"))
                    mask = _window(root, _value(args, "--observer-uptime-mask"))
                    tile = _value(args, "--replay-tile")
                    if tile is not None:
                        replay, mask = (_tiled(window, tile, hours) for window in (replay, mask))
                    name = spec.get("name") or path.stem
                    if name in LEGACY_UNCOVERED:
                        continue
                    with self.subTest(spec=name, cell=cell, arm=arm):
                        C.check_run_coverage(hours, warmup, replay, mask)
                    checked += 1
        self.assertGreater(checked, 1000)


if __name__ == "__main__":
    unittest.main()
