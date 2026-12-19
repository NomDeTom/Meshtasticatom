"""A replay and an observer mask can be repeated to cover a run longer than the capture window.

Tile 0 is the untiled replay; later tiles keep each row's capture identity (source, host, position
key, sampling ref) and take their own occurrence ref for the row's draws.
"""

import contextlib
import hashlib
import io
import json
import unittest
from types import SimpleNamespace

from sfpp import campaign as C
from sfpp import reach
from sfpp import replay as R
from sfpp.test_replay_coverage import CampaignStartUp, HOUR, _campaign


def _rows():
    return [
        {"t": 100.0, "sampling_ref": "a", "src": 3, "portnum": 3, "length": 20, "proxy": True,
         "position_key": "fixed"},
        {"t": 100.5, "sampling_ref": "b", "src": 4, "portnum": 1, "length": 30},
        {"t": 100.5, "sampling_ref": "b", "src": 4, "portnum": 1, "length": 30},
        {"t": 150.0, "sampling_ref": "late", "src": 5, "portnum": 3, "length": 20},
        {"t": 90.0, "sampling_ref": "before", "src": 6, "portnum": 3, "length": 20},
    ]


def _doc(packets=None, mask=None, window=(100.0, 101.0)):
    return {"window": list(window), "packets": _rows() if packets is None else packets,
            "mask": {} if mask is None else mask}


def _events(function, doc, duration_ms, **kwargs):
    log = []
    gen = SimpleNamespace(replay=doc, demand=hashlib.sha256(),
                          mesh=SimpleNamespace(at=lambda when, cb: log.append(when)))
    function(gen, duration_ms, **kwargs)
    return log, gen.demand.hexdigest()


class TiledMask(unittest.TestCase):
    def test_spans_are_clipped_merged_and_half_open_across_seams(self):
        data = {"window": [100.0, 101.0], "mask": {"3": [[99.0, 100.5], [100.25, 101.5]], "4": [],
                                                       "5": [[100.2, 100.4]]}}
        out = R.tile_mask(data, 3)
        self.assertEqual(out["window"], [100.0, 103.0])
        self.assertEqual(out["mask"]["3"], [[100.0, 103.0]])
        self.assertEqual(out["mask"]["4"], [])
        self.assertEqual([[round(a, 6), round(b, 6)] for a, b in out["mask"]["5"]],
                         [[100.2, 100.4], [101.2, 101.4], [102.2, 102.4]])
        mask, window = out["mask"], out["window"]
        self.assertTrue(reach.up_at(mask, window, 5, 200.0, half_open=True))
        self.assertFalse(reach.up_at(mask, window, 5, 400.0, half_open=True))
        self.assertTrue(reach.up_at(mask, window, 3, 2999.0, half_open=True))
        self.assertFalse(reach.up_at(mask, window, 4, 0.0, half_open=True))
        self.assertFalse(reach.up_at({}, window, 4, 0.0, half_open=True))
        self.assertTrue(reach.up_at({}, window, 4, 0.0))

    def test_half_open_end_is_down_and_inclusive_end_is_up(self):
        mask = {"3": [[100.0, 100.5]]}
        self.assertFalse(reach.up_at(mask, [100.0, 101.0], 3, 500.0, half_open=True))
        self.assertTrue(reach.up_at(mask, [100.0, 101.0], 3, 500.0))

    def test_overlapping_spans_are_normalised(self):
        out = R.tile_mask({"window": [0.0, 10.0], "mask": {"1": [[6, 9], [1, 3], [2, 4], [4, 5]]}}, 1)
        self.assertEqual(out["mask"]["1"], [[1.0, 5.0], [6.0, 9.0]])

    def test_malformed_and_missing_coverage_are_refused(self):
        for bad in ({"mask": {}}, {"window": [1.0], "mask": {}}, {"window": [5.0, 5.0], "mask": {}},
                    {"window": [0.0, float("inf")], "mask": {}}, {"window": [0.0, 1.0]},
                    {"window": [0.0, 1.0], "mask": {"1": [[1.0, 0.5]]}},
                    {"window": [0.0, 1.0], "mask": {"1": [[0.1]]}},
                    {"window": [0.0, 1.0], "mask": {"1": "up"}}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                R.tile_mask(bad, 2)

    def test_empty_but_valid_mask_covers_its_window(self):
        out = R.tile_mask({"window": [0.0, 5.0], "mask": {}}, 4)
        self.assertEqual((out["window"], out["mask"]), ([0.0, 20.0], {}))


class TiledReplay(unittest.TestCase):
    def test_tile_zero_is_the_untiled_replay(self):
        untiled = _doc()
        tiled = R.tile_replay(untiled, 3)
        for function in (R.schedule, R.schedule_proxy_tail):
            self.assertEqual(_events(function, tiled, 1000.0), _events(function, untiled, 1000.0))
        self.assertEqual(tiled["packets"][:5], untiled["packets"])

    def test_later_tiles_keep_identity_and_take_an_occurrence_ref(self):
        tiled = R.tile_replay(_doc(), 3)
        rows = list(R.occurrences(tiled, 3000.0))
        self.assertEqual([round(w, 3) for w, _, _ in rows],
                         [0.0, 500.0, 500.0, 1000.0, 1500.0, 1500.0, 2000.0, 2500.0, 2500.0])
        refs = [R.occurrence_ref(p) for _, _, p in rows]
        self.assertEqual(refs[:3], ["a", "b", "b"])
        self.assertEqual(len(set(refs)), 8)  # tile 0 keeps its two rows sharing one capture ref
        self.assertEqual(len(set(refs[3:])), 6)
        copy = rows[3][2]
        self.assertEqual((copy["sampling_ref"], copy["src"], copy["position_key"]), ("a", 3, "fixed"))
        self.assertEqual(len({r for _, r, _ in rows}), 9)
        self.assertEqual(R.tile_replay(_doc(), 3), tiled)

    def test_seam_rows_outside_the_window_are_not_repeated(self):
        rows = list(R.occurrences(R.tile_replay(_doc(), 2), 2000.0))
        self.assertEqual(sorted(p["sampling_ref"] for _, _, p in rows), ["a", "a", "b", "b", "b", "b"])

    def test_a_trailing_partial_tile_is_clipped_by_the_run(self):
        rows = list(R.occurrences(R.tile_replay(_doc(), 3), 2200.0))
        self.assertEqual(max(w for w, _, _ in rows), 2000.0)

    def test_empty_but_valid_replay_tiles_to_nothing(self):
        tiled = R.tile_replay(_doc(packets=[]), 4)
        self.assertEqual(list(R.occurrences(tiled, 4000.0)), [])
        self.assertEqual(tiled["window"], [100.0, 104.0])

    def test_invalid_window_is_refused(self):
        with self.assertRaises(ValueError):
            R.tile_replay({"packets": []}, 2)

    def test_demand_hash_differs_per_tile_for_the_same_row(self):
        one = _events(R.schedule, R.tile_replay(_doc(), 2), 1000.0)[1]
        two = _events(R.schedule, R.tile_replay(_doc(), 2), 2000.0)[1]
        self.assertNotEqual(one, two)

    def test_every_scheduler_walks_the_same_occurrences(self):
        packets = [dict(p, tail=True) for p in _rows()[:3]]
        tiled = R.tile_replay(_doc(packets=packets), 3)
        visible, _ = _events(R.schedule_proxy_tail, tiled, 3000.0)
        invisible, _ = _events(R.schedule_outside_invisible, tiled, 3000.0, scale=1.0)
        self.assertEqual(sorted(invisible), sorted(visible))

    def test_fractional_clone_choice_is_independent_per_occurrence(self):
        packets = [{"t": 100.0 + i / 1000.0, "sampling_ref": "r%d" % i, "src": 3, "portnum": 3,
                    "length": 20, "tail": True} for i in range(400)]
        tiled = R.tile_replay(_doc(packets=packets), 2)
        events, _ = _events(R.schedule_outside_invisible, tiled, 2000.0, scale=0.5)
        first = sorted(w for w in events if w < 1000.0)
        second = sorted(w - 1000.0 for w in events if w >= 1000.0)
        self.assertNotEqual(first, second)
        untiled, _ = _events(R.schedule_outside_invisible, _doc(packets=packets), 1000.0, scale=0.5)
        self.assertEqual(first, sorted(untiled))
        self.assertTrue(120 < len(first) < 280 and 120 < len(second) < 280)

    def test_host_lookup_keeps_the_base_reference(self):
        base = _rows()[0]
        copy = list(R.occurrences(R.tile_replay(_doc(), 2), 2000.0))[3][2]
        self.assertEqual(R._capture_identity_key(copy), R._capture_identity_key(base))


class TileCount(unittest.TestCase):
    def test_auto_covers_the_run_and_explicit_counts_pass_through(self):
        self.assertEqual(R.tile_count("auto", 6 * HOUR, 36), 6)
        self.assertEqual(R.tile_count("auto", 6 * HOUR, 37), 7)
        self.assertEqual(R.tile_count("auto", 6 * HOUR, 2), 1)
        self.assertEqual(R.tile_count(4, 6 * HOUR, 36), 4)
        for bad in (0, -1, True, "x", 1.5):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                R.tile_count(bad, 6 * HOUR, 36)

    def test_flag_parses_a_count_or_auto(self):
        parse = C.build_parser(length_defaults="legacy").parse_args
        self.assertEqual(parse(["--replay-tile", "6"]).replay_tile, 6)
        self.assertEqual(parse(["--replay-tile", "auto"]).replay_tile, "auto")
        self.assertIsNone(parse([]).replay_tile)
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            parse(["--replay-tile", "0"])


class TiledCampaign(CampaignStartUp):
    def _inputs(self):
        replay = self._write("tile-replay.json", [0.0, 6 * HOUR], packets=[], mask={"1": [[0.0, 6 * HOUR]]})
        mask = self._write("tile-mask.json", [0.0, 6 * HOUR], mask={"1": [[0.0, 6 * HOUR]]})
        return replay, mask

    def test_six_tiles_cover_36_hours(self):
        replay, mask = self._inputs()
        c = _campaign(["--replay", replay, "--observer-uptime-mask", mask, "--replay-tile", "6",
                       "--warmup-hours", "6"], 36)
        self.addCleanup(c.close)
        self.assertEqual(c.coverage["replay_coverage_h"], 36.0)
        self.assertEqual(c.coverage["mask_coverage_h"], 36.0)
        self.assertEqual(c.coverage["tiling"], {"requested": 6, "replay": 6, "mask": 6})
        self.assertEqual(c.coverage["measured_h"], 30.0)

    def test_auto_tiles_until_the_run_is_covered(self):
        replay, mask = self._inputs()
        c = _campaign(["--replay", replay, "--observer-uptime-mask", mask, "--replay-tile", "auto"], 13)
        self.addCleanup(c.close)
        self.assertEqual(c.coverage["tiling"], {"requested": "auto", "replay": 3, "mask": 3})
        self.assertEqual(c.coverage["replay_coverage_h"], 13.0)

    def test_too_few_tiles_are_refused_by_the_guard(self):
        replay, mask = self._inputs()
        with self.assertRaises(ValueError):
            _campaign(["--replay", replay, "--observer-uptime-mask", mask, "--replay-tile", "3"], 36)

    def test_tiling_one_input_leaves_the_other_to_the_guard(self):
        replay, _ = self._inputs()
        c = _campaign(["--replay", replay, "--replay-tile", "2"], 12)
        self.addCleanup(c.close)
        self.assertEqual(c.coverage["tiling"], {"requested": 2, "replay": 2})
        self.assertIsNone(c.coverage["mask_coverage_h"])

    def test_tiling_needs_an_input(self):
        with self.assertRaises(ValueError):
            _campaign(["--replay-tile", "2"], 12)

    def test_one_tile_runs_exactly_as_the_untiled_replay(self):
        packets = [{"t": 10.0 + i * 7.3, "sampling_ref": "r%d" % i, "src": i % 4, "portnum": 1 + 2 * (i % 2),
                    "length": 40, "proxy": i % 2 == 0, "hop_limit": 3} for i in range(40)]
        replay = self._write("run-replay.json", [0.0, 360.0], packets=packets, mask={"1": [[0.0, 360.0]]})

        def report(extra):
            c = _campaign(["--replay", replay, *extra], 0.1)
            self.addCleanup(c.close)
            out = c.run()
            for key in ("wall_seconds", "coverage", "opts"):
                out.pop(key, None)
            return json.dumps(out, sort_keys=True, default=str)

        self.assertEqual(report([]), report(["--replay-tile", "1"]))

    def test_untiled_run_records_no_tiling(self):
        replay, _ = self._inputs()
        c = _campaign(["--replay", replay], 6)
        self.addCleanup(c.close)
        self.assertNotIn("tiling", c.coverage)
        self.assertFalse(c.mask_half_open)


if __name__ == "__main__":
    unittest.main()
