"""The topology file: anonymised indices, the archives it records, and verbatim link SNRs."""

import json
import math
import random
import tempfile
import unittest
from pathlib import Path

from . import mesh as M
from . import topology_real as T


SECRET_KEYS = {
    "a": "9f1c2e7b8a4d6c0e5f39281706152433aabbccddeeff00112233445566778899",
    "b": "1a2b3c4d5e6f708192a3b4c5d6e7f8091a2b3c4d5e6f708192a3b4c5d6e7f809",
    "c": "c0ffee112233445566778899aabbccddeeff00112233445566778899aabbccdd",
    "d": "deadbeef00112233445566778899aabbccddeeff00112233445566778899aabb",
    "e": "feedface00112233445566778899aabbccddeeff00112233445566778899aabb",
    "f": "0badf00d00112233445566778899aabbccddeeff00112233445566778899aabb",
    "g": "badc0ffe00112233445566778899aabbccddeeff00112233445566778899aabb",
}


def _fixture():
    observers = []
    for key, lat, lon in (
        ("a", 54.50, -1.50),
        ("b", 54.60, -1.40),
    ):
        observers.append(
            {
                "node_id": SECRET_KEYS[key],
                "public_key": SECRET_KEYS[key],
                "name": f"secret-observer-{key}",
                "lat": lat,
                "lon": lon,
                "role": 2,
            }
        )
    last_hops = []
    for key, lat, lon in (
        ("a", 54.50, -1.50),
        ("c", 54.55, -1.45),
        ("d", 54.70, -1.30),
    ):
        last_hops.append(
            {
                "node_id": SECRET_KEYS[key],
                "public_key": SECRET_KEYS[key],
                "name": f"secret-last-hop-{key}",
                "lat": lat,
                "lon": lon,
                "role": 2,
            }
        )

    def link(a, b, snr):
        return {
            "node_a_id": SECRET_KEYS[a],
            "node_b_id": SECRET_KEYS[b],
            "a_name": f"secret-{a}",
            "b_name": f"secret-{b}",
            "a_lat": 0.0,
            "a_lon": 0.0,
            "b_lat": 0.0,
            "b_lon": 0.0,
            "snr": snr,
            "min_snr": snr - 1.0,
            "max_snr": snr + 1.0,
            "sample_count": 10,
        }

    links = {
        "observers": observers,
        "lastHopNodes": last_hops,
        "links": [
            link("a", "c", -2.5),
            link("b", "d", 1.5),
            link("a", "b", -8.0),
        ],
    }
    core = {
        "nodes": [
            {
                "public_key": SECRET_KEYS[key],
                "name": f"secret-core-{key}",
                "lat": lat,
                "lon": lon,
                "role": role,
            }
            for key, lat, lon, role in (
                ("a", 54.50, -1.50, "repeater"),
                ("c", 54.55, -1.45, "repeater"),
                ("d", 54.70, -1.30, "repeater"),
                ("e", 54.65, -1.35, "companion"),
                ("f", 56.00, -1.00, "repeater"),
                ("g", 0.0, 0.0, "repeater"),
            )
        ]
    }
    return links, core


class TopologyFile(unittest.TestCase):
    def _built(self):
        links, core = _fixture()
        return T.build_topology(links, core), links, core

    def test_node_and_archive_counts(self):
        built, _, _ = self._built()
        self.assertEqual(len(built["ordered"]), 5)
        self.assertEqual(len(built["archives"]), 2)
        self.assertEqual(built["radio"]["links"], 3)
        roles = [node["role"] for node in built["ordered"]]
        self.assertEqual(roles, ["REPEATER", "REPEATER", "REPEATER", "REPEATER", "CLIENT"])

    def test_a_built_node_keeps_the_site_altitude_but_takes_the_mast_height(self):
        links, core = _fixture()
        altitudes = {"a": 513.0, "c": 56.0, "d": 20.0, "e": 120.0}
        for node in core["nodes"]:
            key = next((k for k, v in SECRET_KEYS.items() if v == node["public_key"]), None)
            if key in altitudes:
                node["elevation_m"] = altitudes[key]
        built = T.build_topology(links, core)
        mast = built["radio"]["mast_height_m"]
        high = next(n for n in built["ordered"] if n.get("site_elevation_m") == 513.0)
        self.assertEqual(round(high["height_m"], 4), mast)
        self.assertNotEqual(high["height_m"], high["site_elevation_m"])
        companion = next(n for n in built["ordered"] if n.get("role") == "CLIENT")
        self.assertEqual(companion["height_m"], T.COMPANION_HEIGHT_M)
        self.assertEqual(companion["site_elevation_m"], 120.0)

    def test_written_file_carries_no_input_identity(self):
        built, links, core = self._built()
        with tempfile.TemporaryDirectory() as tmp:
            path = T.write_topology(Path(tmp) / "topology.json", built)
            text = path.read_text(encoding="utf-8")
        payload = json.loads(text)

        def keys_and_numbers(value):
            if isinstance(value, dict):
                for key, child in value.items():
                    yield key
                    yield from keys_and_numbers(child)
            elif isinstance(value, list):
                for child in value:
                    yield from keys_and_numbers(child)
            elif isinstance(value, (int, float)) and not isinstance(value, bool):
                yield value

        material = keys_and_numbers(payload)
        keys = {item for item in material if isinstance(item, str)}
        numbers = {
            round(float(item), 6)
            for item in material
            if isinstance(item, (int, float)) and not isinstance(item, bool)
        }
        self.assertNotIn("lat", keys)
        self.assertNotIn("lon", keys)
        for secret in SECRET_KEYS.values():
            self.assertNotIn(secret, text)
        for source in (links, core):
            for record in list(source.get("observers", [])) + list(
                source.get("lastHopNodes", [])
            ) + list(source.get("nodes", [])):
                name = record.get("name")
                if name:
                    self.assertNotIn(name, text)
                for field in ("lat", "lon"):
                    value = record.get(field)
                    if isinstance(value, (int, float)) and value not in (0.0,):
                        self.assertNotIn(round(float(value), 6), numbers)

    def test_svg_carries_indices_and_counts_only(self):
        built, _, _ = self._built()
        with tempfile.TemporaryDirectory() as tmp:
            path = T.write_svg(Path(tmp) / "topology.svg", built)
            text = path.read_text(encoding="utf-8")
        self.assertIn("<svg", text)
        self.assertIn("3 measured links", text)
        self.assertIn("5 nodes, 2 archives", text)
        self.assertIn("calibrated PHY", text)
        self.assertIn("km", text)
        for secret in SECRET_KEYS.values():
            self.assertNotIn(secret, text)
        for name in (
            "secret-observer-a",
            "secret-last-hop-c",
            "secret-core-e",
        ):
            self.assertNotIn(name, text)
        self.assertNotIn("lat", text)
        self.assertNotIn("lon", text)

    def test_measured_link_snr_is_used_verbatim(self):
        built, _, _ = self._built()
        with tempfile.TemporaryDirectory() as tmp:
            path = T.write_topology(Path(tmp) / "topology.json", built)
            scenario = T.load_topology(path)
            conf = M.make_config(preset="NARROW_SLOW", region="EU_N_868")
            mesh = M.build(
                conf,
                0,
                10000.0,
                random.Random(1),
                scenario=scenario,
                fixed_links=scenario.links,
            )
        self.assertEqual(len(scenario.points), 5)
        self.assertEqual(len(scenario.archives), 2)
        # B is index 0, A index 1 and C index 2 by key order; the file holds -2.5 corrected
        # by -1.0, in both directions.
        self.assertEqual(scenario.archives, [0, 1])
        self.assertAlmostEqual(scenario.links[(1, 2)], -3.5)
        self.assertAlmostEqual(
            mesh.rssi[1][2] - conf.NOISE_LEVEL, scenario.links[(1, 2)]
        )
        self.assertAlmostEqual(
            mesh.rssi[2][1] - conf.NOISE_LEVEL, scenario.links[(1, 2)]
        )

    def test_calibration_is_finite_and_compares_models(self):
        built, _, _ = self._built()
        radio = built["radio"]
        self.assertIn(
            radio["selected"],
            ("fspl-excess", "two-slope", "two-ray", "3gpp-suburban", "hata-rural"),
        )
        self.assertEqual(len(radio["cross_validation"]), 5)
        self.assertEqual(radio["links"], 3)
        for key in ("residual_rms_db", "residual_median_abs_db", "correlation"):
            self.assertTrue(math.isfinite(radio[key]), key)
        self.assertGreater(radio["params"]["sigma_db"], 0.0)
        self.assertGreaterEqual(radio["hop_decodable_share"], 0.0)
        self.assertLessEqual(radio["hop_decodable_share"], 1.0)
        for row in radio["cross_validation"]:
            self.assertIn("negative_not_decodable_share", row)
            self.assertIn("held_out_negatives", row)
            self.assertTrue(math.isfinite(row["residual_mean_db"]))
            self.assertTrue(math.isfinite(row["decode_margin_db"]))
        self.assertGreater(radio["noise_sigma_db"], 0.0)

    def test_observer_non_links_are_censored_negatives(self):
        links, core = _fixture()
        links["observers"][0]["noise_floor"] = -97.0
        for node in core["nodes"]:
            if node["public_key"] == SECRET_KEYS["e"]:
                node["relay_count_1h"] = 5
        built = T.build_topology(links, core)
        self.assertTrue(built["negative_samples"])
        for negative in built["negative_samples"]:
            self.assertIn(negative["observer_index"], built["archives"])
            self.assertEqual(
                negative["noise_dbm"],
                built["ordered"][negative["observer_index"]]["noise_dbm"],
            )
            self.assertLessEqual(negative["distance_m"], T.RADIUS_M)
            self.assertNotIn(
                frozenset((negative["observer_index"], negative["other_index"])),
                built["measured_pairs"],
            )
        radio = built["radio"]
        self.assertGreater(radio["negative_samples"], 0)
        self.assertGreaterEqual(radio["negative_not_decodable_share"], 0.0)
        for row in radio["cross_validation"]:
            self.assertEqual(row["held_out_negatives"], len(built["negative_samples"]))
            self.assertIsNotNone(row["negative_not_decodable_share"])


def _hop_fixture():
    links, core = _fixture()
    segments = {
        "segments": [
            # Both ends match positioned nodes.
            {"positions": [[54.55, -1.45], [54.70, -1.30]], "count": 10},
            # One end brings in a new repeater.
            {"positions": [[54.50, -1.50], [54.80, -1.20]], "count": 10},
            # Below the count-5 threshold.
            {"positions": [[54.50, -1.50], [54.60, -1.40]], "count": 3},
            # Over 60 km and under count 50: a possible hash collision.
            {"positions": [[54.65, -1.35], [56.10, -1.00]], "count": 10},
            # Over 60 km but with enough evidence: kept.
            {"positions": [[54.65, -1.35], [56.20, -0.90]], "count": 60},
        ]
    }
    return links, core, segments


class RecordedHops(unittest.TestCase):
    def _built(self):
        links, core, segments = _hop_fixture()
        return T.build_topology(links, core, segments=segments), links, core, segments

    def test_new_nodes_and_recorded_links(self):
        built, _, _, segments = self._built()
        self.assertEqual(len(built["ordered"]), 8)
        self.assertEqual(built["hop_report"]["nodes_added"], 3)
        self.assertEqual(built["hop_report"]["recorded_links"], 3)
        self.assertEqual(built["hop_report"]["segments_below_min_count"], 1)
        self.assertEqual(len(built["recorded_pairs"]), 3)
        self.assertIn(
            frozenset((0, 1)),
            built["recorded_pairs"] | built["measured_pairs"],
        )
        # The recorded pair beyond the model radius is still in the link table.
        far = [
            T._distance_m(built["ordered"][i], built["ordered"][j])
            for pair in built["recorded_pairs"]
            for i, j in [sorted(pair)]
        ]
        self.assertGreater(max(far), T.RADIUS_M)

    def test_long_hops_need_count_fifty(self):
        built, _, _, _ = self._built()
        dropped = built["hop_report"]["dropped_long_hops"]
        self.assertEqual(len(dropped), 1)
        self.assertGreater(dropped[0]["distance_m"], T.LONG_HOP_M)
        self.assertLess(dropped[0]["count"], T.LONG_HOP_MIN_COUNT)

    def test_recorded_hops_are_decodable_and_missing_hops_are_not_negatives(self):
        built, _, _, _ = self._built()
        self.assertIsNone(built["existence"])
        self.assertIsNone(built["existence_report"])
        self.assertGreater(len(built["recorded_pairs"]), 0)
        for (i, j), snr in built["directed"].items():
            pair = frozenset((i, j))
            if pair in built["recorded_pairs"] and pair not in built["measured_pair_snr"]:
                self.assertGreaterEqual(snr, T.FLOOR_DB - 1e-9)
        # A pair not recorded by traffic is still modelled by the calibrated PHY; it is not a
        # negative sample in any fit.
        self.assertTrue(built["modelled_pairs"] or len(built["ordered"]) < 3)

    def test_draws_are_deterministic(self):
        first, _, _, _ = self._built()
        second, _, _, _ = self._built()
        self.assertEqual(first["directed"], second["directed"])
        self.assertEqual(first["recorded_pairs"], second["recorded_pairs"])

    def test_written_file_has_no_hop_coordinates(self):
        built, _, _, segments = self._built()
        with tempfile.TemporaryDirectory() as tmp:
            path = T.write_topology(Path(tmp) / "topology.json", built)
            text = path.read_text(encoding="utf-8")
        self.assertIn('"sfpp-topology-v2"', text)
        self.assertNotIn("hop:", text)
        for segment in segments["segments"]:
            for lat, lon in segment["positions"]:
                self.assertNotIn(f"{lat:.7f}", text)
                self.assertNotIn(f"{lon:.7f}", text)

    def test_svg_layers_labels_and_merge(self):
        built, _, _, _ = self._built()
        with tempfile.TemporaryDirectory() as tmp:
            default = T.write_svg(Path(tmp) / "default.svg", built)
            labelled = T.write_svg(Path(tmp) / "all.svg", built, labels="all")
            default_text = default.read_text(encoding="utf-8")
            all_text = labelled.read_text(encoding="utf-8")
        self.assertIn("recorded hops", default_text)
        self.assertIn('stroke="#5b7db1"', default_text)
        self.assertIn('stroke="#eeeeee"', default_text)
        self.assertIn("SNR dB", default_text)
        self.assertIn('stop-color="#1a7f37"', default_text)
        self.assertIn("calibrated PHY", default_text)
        self.assertIn("modelled link", default_text)
        self.assertIn('font-weight="bold"', default_text)
        self.assertNotIn('font-weight="normal"', default_text)
        self.assertIn('font-weight="normal"', all_text)

        close = [
            {"x": 0.0, "y": 0.0, "kind": "repeater", "archive": False},
            {"x": 50.0, "y": 0.0, "kind": "repeater", "archive": False},
            {"x": 1000.0, "y": 0.0, "kind": "repeater", "archive": False},
        ]
        clusters = T._cluster_nodes(close, [])
        self.assertEqual(len(clusters), 2)
        self.assertEqual(clusters[0]["count"], 2)


class CalibratedRadioAndAttributes(unittest.TestCase):
    def _built(self):
        links, core, segments = _hop_fixture()
        return T.build_topology(links, core, segments=segments)

    def test_every_node_carries_height_gain_and_noise(self):
        built = self._built()
        for node in built["ordered"]:
            self.assertIsNotNone(node.get("height_m"))
            self.assertIsNotNone(node.get("gain_db"))
            self.assertIsNotNone(node.get("noise_dbm"))

    def test_written_file_carries_radio_model_and_link_counts(self):
        built = self._built()
        with tempfile.TemporaryDirectory() as tmp:
            path = T.write_topology(Path(tmp) / "topology.json", built)
            payload = json.loads(path.read_text(encoding="utf-8"))
        radio = payload["radio_model"]
        self.assertIn(
            radio["selected"],
            ("fspl-excess", "two-slope", "two-ray", "3gpp-suburban", "hata-rural"),
        )
        self.assertEqual(len(radio["cross_validation"]), 5)
        self.assertIn("link_counts", payload)
        self.assertEqual(payload["link_counts"]["measured"], 3)
        for row in payload["nodes"]:
            self.assertIn("height_m", row)
            self.assertIn("gain_db", row)
            self.assertIn("noise_dbm", row)

    def test_loader_reads_per_node_radio_attributes(self):
        built = self._built()
        with tempfile.TemporaryDirectory() as tmp:
            path = T.write_topology(Path(tmp) / "topology.json", built)
            scenario = T.load_topology(path)
        self.assertEqual(len(scenario.antenna_height), len(built["ordered"]))
        self.assertEqual(len(scenario.antenna_gain), len(built["ordered"]))
        self.assertEqual(len(scenario.noise_level), len(built["ordered"]))
        self.assertTrue(any(gain for gain in scenario.antenna_gain))
        self.assertTrue(all(
            noise is not None for noise in scenario.noise_level
        ))

    def test_loader_leaves_an_old_file_s_radio_alone(self):
        payload = {
            "schema": "sfpp-topology-v2",
            "nodes": [
                {"index": 0, "x": 0.0, "y": 0.0, "role": "REPEATER", "archive": False},
                {"index": 1, "x": 100.0, "y": 0.0, "role": "REPEATER", "archive": False},
            ],
            "links": [{"a": 0, "b": 1, "snr": -5.0}],
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "old.json"
            path.write_text(json.dumps(payload), encoding="utf-8")
            scenario = T.load_topology(path)
        self.assertEqual(scenario.antenna_height, [])
        self.assertEqual(scenario.antenna_gain, [])
        self.assertEqual(scenario.noise_level, [])
        self.assertEqual(scenario.calibration, {})

    def test_a_calibrated_file_names_its_model_and_parameters(self):
        from . import mesh as M
        from . import terrain as TR

        built = self._built()
        with tempfile.TemporaryDirectory() as tmp:
            path = T.write_topology(Path(tmp) / "topology.json", built)
            scenario = T.load_topology(path)
        selected = built["radio"]["selected"]
        expected = "fspl-excess" if selected == "two-slope" else selected
        self.assertEqual(scenario.calibration["path_loss_model"], expected)
        conf = M.make_config(preset="NARROW_SLOW", region="EU_N_868")
        TR.apply(conf, scenario)
        from lib.phy import path_loss_model_name

        self.assertEqual(path_loss_model_name(conf.MODEL), expected)
        params = built["radio"]["params"]
        if selected == "fspl-excess":
            self.assertAlmostEqual(conf.FSPL_EXCESS_N, params["n"])
            self.assertAlmostEqual(conf.FSPL_EXCESS_DB, params["excess_db"])
        elif selected == "two-slope":
            self.assertTrue(scenario.calibration["two_slope_calibrated"])
            self.assertAlmostEqual(conf.FSPL_EXCESS_N, params["n_far"])
            self.assertAlmostEqual(conf.FSPL_EXCESS_DB, params["excess_db"])

    def test_recorded_hop_share_is_reported_both_ways(self):
        built = self._built()
        radio = built["radio"]
        self.assertGreaterEqual(
            radio["hop_decodable_share"], 0.0
        )
        self.assertGreaterEqual(
            radio["hop_decodable_share_weighted"], 0.0
        )
        self.assertLessEqual(
            radio["hop_decodable_share_weighted"], 1.0
        )


class TerrainTerm(unittest.TestCase):
    """The obstruction term: a clear path is free, a ridge costs, and height is the knob."""

    def test_flat_ground_costs_nothing(self):
        def flat(lat, lon):
            return 120.0

        # A short path with antennas well outside the first Fresnel zone: nothing obstructs it.
        loss = T.terrain_path_loss(flat, 54.5, -1.5, 54.5, -1.485, 10.0, 10.0)
        self.assertEqual(loss, 0.0)

    def test_a_ridge_between_the_ends_costs_more_than_grazing_it(self):
        def ridge(lat, lon):
            return 700.0 if abs(lon + 1.45) < 0.002 else 0.0

        blocked = T.terrain_path_loss(ridge, 54.5, -1.5, 54.5, -1.4, 2.0, 2.0)
        clear = T.terrain_path_loss(ridge, 54.5, -1.5, 54.5, -1.4, 900.0, 900.0)
        self.assertGreater(blocked, 6.0)
        self.assertLess(clear, blocked)
        self.assertLessEqual(blocked, T.TERRAIN_MAX_LOSS_DB)

    def test_the_term_is_a_loss_not_a_gain(self):
        def ridge(lat, lon):
            return 900.0 if abs(lon + 1.45) < 0.002 else 0.0

        self.assertGreaterEqual(
            T.terrain_path_loss(ridge, 54.5, -1.5, 54.5, -1.4, 3.0, 3.0), 0.0
        )

    def test_fit_chooses_a_height_from_the_candidate_list(self):
        samples = [
            {
                "distance_m": 8000.0,
                "snr_db": -3.0,
                "noise_dbm": -109.0,
                "heights": (None, None),
                "endpoints": ((54.5, -1.5), (54.5, -1.4)),
                "label": "0:1",
            },
            {
                "distance_m": 15000.0,
                "snr_db": -8.0,
                "noise_dbm": -109.0,
                "heights": (None, None),
                "endpoints": ((54.4, -1.5), (54.6, -1.4)),
                "label": "1:2",
            },
        ]
        T._attach_terrain(samples, _RidgeTerrain())
        fitted = T._fit_terrain_model(samples)
        self.assertIn(fitted["antenna_height_m"], T.TERRAIN_ANTENNA_HEIGHTS_M)
        self.assertGreater(fitted["sigma_db"], 0.0)
        for sample in samples:
            self.assertIn(float(fitted["antenna_height_m"]), sample["terrain_loss_by_height"])

    def test_terrain_prediction_subtracts_the_obstruction(self):
        sample = {
            "distance_m": 10000.0,
            "snr_db": 0.0,
            "noise_dbm": -109.0,
            "heights": (None, None),
            "terrain_loss_by_height": {5.0: 9.0},
            "label": "0:1",
        }
        params = {"n": 0.7, "excess_db": 40.0, "sigma_db": 5.0, "antenna_height_m": 5.0}
        plain = T._predict_mean("fspl-excess", params, sample)
        terrain = T._predict_mean(T.TERRAIN_MODEL, params, sample)
        self.assertAlmostEqual(plain - terrain, 9.0)

    def test_the_gate_keeps_terrain_only_when_it_helps_without_costing_rms(self):
        base = {
            "model": "fspl-excess",
            "rms_db": 5.8,
            "residual_mean_db": 0.0,
            "hop_decodable_share": 0.83,
            "negative_not_decodable_share": 0.83,
        }
        better = dict(
            base,
            model=T.TERRAIN_MODEL,
            hop_decodable_share=0.90,
            negative_not_decodable_share=0.86,
        )
        worse_rms = dict(better, rms_db=6.4)
        no_gain = dict(base, model=T.TERRAIN_MODEL)
        self.assertTrue(T._terrain_improves(better, base))
        self.assertFalse(T._terrain_improves(worse_rms, base))
        self.assertFalse(T._terrain_improves(no_gain, base))

    def test_build_topology_reports_terrain_alongside_the_plain_fit(self):
        links, core, segments = _hop_fixture()
        built = T.build_topology(
            links, core, segments=segments, terrain=_RidgeTerrain()
        )
        models = [row["model"] for row in built["radio"]["cross_validation"]]
        self.assertIn(T.TERRAIN_MODEL, models)
        self.assertIn("fspl-excess", models)
        self.assertIsNotNone(built["terrain"])
        self.assertIn("antenna_height_m", built["terrain"])
        self.assertIn("recorded_hop_loss_mean_db", built["terrain"])
        # The fixture terrain is a ridge: its obstruction table is a real, non-zero loss for the
        # measured links, so the terrain row is not a duplicate of the plain one.
        self.assertGreater(built["terrain"]["measured_link_loss_max_db"], 0.0)


class _RidgeTerrain:
    """A deterministic synthetic ridge for tests; no elevation file is read."""

    tile_names = ["synthetic"]

    def elevation_at(self, lat, lon):
        return 600.0 if abs(lon + 1.45) < 0.02 else 0.0


if __name__ == "__main__":
    unittest.main()
