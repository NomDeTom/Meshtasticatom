"""Per-packet SNR jitter: off by default, per-link streams, observed spread where it exists."""

import json
import random
import statistics
import tempfile
import unittest
from pathlib import Path

from . import bench
from . import mesh as M
from . import topology_real as T


def _topology(path):
    payload = {
        "schema": "sfpp-topology-v2",
        "preset": "NARROW_SLOW",
        "region": "EU_N_868",
        "coding_correction_db": 1.0,
        "radio_model": {
            "selected": "observed",
            "deterministic": True,
            "noise_median_db": -109.4,
            "floor_db": -10.0,
        },
        "nodes": [
            {"index": i, "x": float(i) * 100.0, "y": 0.0, "role": "REPEATER"}
            for i in range(3)
        ],
        "links": [
            {"a": 0, "b": 1, "snr": -4.0, "samples": 10, "min_snr": -6.0, "max_snr": -2.0},
            {"a": 1, "b": 0, "snr": -4.0, "samples": 2, "min_snr": -6.0, "max_snr": -2.0},
            {"a": 0, "b": 2, "snr": -6.0, "samples": 5, "min_snr": -10.0, "max_snr": -2.0},
            {"a": 2, "b": 0, "snr": -6.0},
        ],
    }
    Path(path).write_text(json.dumps(payload), encoding="utf-8")


def _mesh(seed=7, jitter=True, spread=None):
    conf = M.make_config(preset="SHORT_FAST", region="EU_868")
    return M.build(
        conf,
        3,
        2000.0,
        random.Random(seed),
        min_dist=10.0,
        fixed_links={
            (0, 1): -5.0,
            (1, 0): -5.0,
            (0, 2): -8.0,
            (2, 0): -8.0,
        },
        link_spread=spread,
        snr_jitter=jitter,
        snr_jitter_default_sd=1.5,
        jitter_seed=seed,
    )


class TopologySpread(unittest.TestCase):
    def test_spread_comes_from_links_with_several_samples(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "topology.json"
            _topology(path)
            scenario = T.load_topology(path)
        # Range / 4 where there are at least three observations; a sparse link has none.
        self.assertEqual(scenario.link_spread[(0, 1)], 1.0)
        self.assertNotIn((1, 0), scenario.link_spread)
        self.assertEqual(scenario.link_spread[(0, 2)], 2.0)
        self.assertNotIn((2, 0), scenario.link_spread)

    def test_a_recorded_link_has_no_observed_spread(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "topology.json"
            _topology(path)
            payload = json.loads(path.read_text(encoding="utf-8"))
            payload["links"] = [
                {"a": 0, "b": 1, "snr": -4.0, "kind": "recorded", "samples": 0}
            ]
            path.write_text(json.dumps(payload), encoding="utf-8")
            scenario = T.load_topology(path)
        self.assertEqual(scenario.link_spread, {})


class JitterStreams(unittest.TestCase):
    def test_the_observed_spread_sets_the_link_sd(self):
        mesh = _mesh(spread={(0, 1): 1.0})
        observed = [mesh.link_jitter(0, 1) for _ in range(4000)]
        default = [mesh.link_jitter(1, 0) for _ in range(4000)]
        self.assertLess(abs(statistics.mean(observed)), 0.1)
        self.assertAlmostEqual(statistics.stdev(observed), 1.0, delta=0.1)
        self.assertAlmostEqual(statistics.stdev(default), 1.5, delta=0.15)

    def test_the_same_seed_replays_and_a_different_seed_does_not(self):
        one = _mesh(seed=7)
        same = _mesh(seed=7)
        other = _mesh(seed=8)
        first = [one.link_jitter(0, 1) for _ in range(20)]
        self.assertEqual(first, [same.link_jitter(0, 1) for _ in range(20)])
        self.assertNotEqual(first, [other.link_jitter(0, 1) for _ in range(20)])

    def test_each_link_has_its_own_stream(self):
        mesh = _mesh()
        self.assertNotEqual(
            [mesh.link_jitter(0, 1) for _ in range(10)],
            [mesh.link_jitter(1, 0) for _ in range(10)],
        )

    def test_jitter_never_touches_the_shared_rng(self):
        mesh = _mesh()
        before = mesh.rng.getstate()
        [mesh.link_jitter(0, 1) for _ in range(50)]
        self.assertEqual(before, mesh.rng.getstate())

    def test_off_by_default_and_draws_nothing(self):
        mesh = _mesh(jitter=False)
        self.assertFalse(mesh.snr_jitter)
        self.assertEqual(mesh.link_jitter(0, 1), 0.0)
        self.assertEqual(mesh._jitter_rngs, {})


class BenchFlag(unittest.TestCase):
    def test_the_flag_records_itself_and_the_default_is_off(self):
        common = dict(
            arm="enum",
            preset="SHORT_FAST",
            n=5,
            seed=2,
            hours=2,
            behind=1,
            preload_buckets=2,
        )
        off = bench.scenario_t2(**common)
        on = bench.scenario_t2(**common, extra=["--snr-jitter"])
        self.assertFalse(off["snr_jitter"])
        self.assertTrue(on["snr_jitter"])
        self.assertEqual(on["snr_jitter_default_sd"], 1.5)
        self.assertEqual(on["snr_jitter_links"], 0)
        self.assertIsNotNone(on["scorecard"])


if __name__ == "__main__":
    unittest.main()


class SnrPenalty(unittest.TestCase):
    def test_the_formula_matches_the_quiet_channel_target(self):
        # avail 1 is no penalty; avail 0.5 is snr - threshold because Phi^-1(0.5) = 0.
        self.assertEqual(M.snr_penalty_db(-5.0, 1.0, -7.5, 1.5), 0.0)
        self.assertAlmostEqual(M.snr_penalty_db(-5.0, 0.5, -7.5, 1.5), 2.5)
        self.assertGreater(M.snr_penalty_db(-5.0, 0.02, -7.5, 1.5), 2.5)
        # Never boost: a negative penalty clamps at zero.
        self.assertEqual(M.snr_penalty_db(-5.0, 0.5, -7.5, 1.5, offset=-6.0), 0.0)
        self.assertAlmostEqual(M.snr_penalty_db(-5.0, 0.5, -7.5, 1.5, offset=3.0), 5.5)

    def test_only_inferred_links_get_the_penalty(self):
        conf = M.make_config(preset="SHORT_FAST", region="EU_868")
        mesh = M.build(
            conf, 2, 4000.0, random.Random(7), min_dist=10.0,
            fixed_links={(0, 1): -5.0, (1, 0): -5.0},
            link_availability={(0, 1): 0.5, (1, 0): 0.5},
            link_availability_source={(0, 1): "listing", (1, 0): "table"},
            availability_model="snr-penalty", availability_k=1.0,
            snr_jitter=True, jitter_seed=7,
        )
        self.assertIn((0, 1), mesh.snr_penalty_links)
        self.assertNotIn((1, 0), mesh.snr_penalty_links)
        self.assertLess(mesh.rssi[0][1], mesh.rssi[1][0] + 1e-9)

    def test_a_half_available_inferred_link_succeeds_about_half_the_time(self):
        conf = M.make_config(preset="SHORT_FAST", region="EU_868")
        mesh = M.build(
            conf, 2, 4000.0, random.Random(7), min_dist=10.0,
            fixed_links={(0, 1): 8.0},
            link_availability={(0, 1): 0.5},
            link_availability_source={(0, 1): "listing"},
            availability_model="snr-penalty", availability_k=1.0,
            snr_jitter=True, jitter_seed=7,
        )
        heard = []
        mesh.on_receive = lambda *args: heard.append(args)
        for _ in range(400):
            mesh.originate(0, 1, 40)
            mesh.run(mesh.now + 2000.0)
        share = len(heard) / 400
        self.assertGreater(share, 0.35)
        self.assertLess(share, 0.65)

    def test_the_model_is_refused_without_jitter(self):
        conf = M.make_config(preset="SHORT_FAST", region="EU_868")
        with self.assertRaisesRegex(ValueError, "snr-jitter"):
            M.build(
                conf, 2, 4000.0, random.Random(7), min_dist=10.0,
                fixed_links={(0, 1): 8.0},
                link_availability={(0, 1): 0.5},
                link_availability_source={(0, 1): "listing"},
                availability_model="snr-penalty",
            )

    def test_the_model_is_refused_with_a_zero_default_spread(self):
        conf = M.make_config(preset="SHORT_FAST", region="EU_868")
        with self.assertRaisesRegex(ValueError, "snr-jitter-default-sd"):
            M.build(
                conf, 2, 4000.0, random.Random(7), min_dist=10.0,
                fixed_links={(0, 1): 8.0},
                link_availability={(0, 1): 0.5},
                link_availability_source={(0, 1): "listing"},
                availability_model="snr-penalty",
                snr_jitter=True, snr_jitter_default_sd=0.0,
            )
