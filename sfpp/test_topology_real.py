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
        self.assertEqual(built["report"]["links"], 3)
        # A never heard B, B never heard A, and neither heard across A-D / B-C.
        self.assertEqual(built["report"]["non_links"], 2)
        roles = [node["role"] for node in built["ordered"]]
        self.assertEqual(roles, ["REPEATER", "REPEATER", "REPEATER", "REPEATER", "CLIENT"])

    def test_written_file_carries_no_input_identity(self):
        built, links, core = self._built()
        with tempfile.TemporaryDirectory() as tmp:
            path = T.write_topology(Path(tmp) / "topology.json", built)
            text = path.read_text(encoding="utf-8")
        for secret in SECRET_KEYS.values():
            self.assertNotIn(secret, text)
        for source in (links, core):
            for record in list(source.get("observers", [])) + list(
                source.get("lastHopNodes", [])
            ) + list(source.get("nodes", [])):
                name = record.get("name")
                if name:
                    self.assertNotIn(name, text)
                lat = record.get("lat")
                if isinstance(lat, (int, float)) and lat not in (0.0,):
                    self.assertNotIn(str(lat), text)

    def test_svg_carries_indices_and_counts_only(self):
        built, _, _ = self._built()
        with tempfile.TemporaryDirectory() as tmp:
            path = T.write_svg(Path(tmp) / "topology.svg", built)
            text = path.read_text(encoding="utf-8")
        self.assertIn("<svg", text)
        self.assertIn("3 measured links", text)
        self.assertIn("5 nodes, 2 archives", text)
        self.assertIn("exponent", text)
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

    def test_fit_is_finite(self):
        built, _, _ = self._built()
        report = built["report"]
        for key in (
            "exponent",
            "intercept_1km_db",
            "sigma_db",
            "correlation",
            "residual_rms_db",
        ):
            self.assertTrue(math.isfinite(report[key]), key)
        self.assertGreater(report["sigma_db"], 0.0)


if __name__ == "__main__":
    unittest.main()
