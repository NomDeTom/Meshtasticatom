"""The observed-link topology: only evidenced pairs, renumbered, directional where observed."""

import json
import math
import os
import tempfile
import unittest
from pathlib import Path

from . import observed_topology as O
from . import topology_real as T


def _latlon(name):
    return {
        "a": (54.800, -1.700),
        "b": (54.810, -1.690),
        "c": (54.790, -1.710),
        "d": (54.820, -1.680),
        "e": (54.805, -1.695),
        "f": (54.815, -1.705),
        "g": (54.825, -1.715),
        "h": (54.835, -1.725),
        "i": (54.845, -1.735),
    }[name]


class _Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.cal = root / "cal.json"
        self.links = root / "links.json"
        self.segments = root / "segments.json"
        nodes = []
        for index, (name, role, archive) in enumerate(
            (
                ("a", "REPEATER", True),
                ("b", "REPEATER", False),
                ("c", "REPEATER", False),
                ("d", "CLIENT", False),
                ("e", "REPEATER", False),
                ("f", "REPEATER", False),
            )
        ):
            lat, lon = _latlon(name)
            x, y = O.project(lat, lon)
            nodes.append(
                {
                    "index": index,
                    "x": round(x, 2),
                    "y": round(y, 2),
                    "role": role,
                    "archive": archive,
                    "height_m": 10.0,
                    "gain_db": 3.0,
                    "noise_dbm": -105.0,
                }
            )

        def link(a, b, snr, kind, model_mean=0.0):
            return {
                "a": a,
                "b": b,
                "snr": snr,
                "kind": kind,
                "model_mean_snr": model_mean,
            }

        cal = {
            "schema": "sfpp-topology-v2",
            "preset": "NARROW_SLOW",
            "region": "EU_N_868",
            "coding_correction_db": 1.0,
            "radio_model": {
                "selected": "pair-fit",
                "deterministic": True,
                "noise_median_db": -109.4,
                "floor_db": -10.0,
            },
            "nodes": nodes,
            "links": [
                link(0, 1, -4.0, "measured"),
                link(1, 0, -4.0, "measured"),
                # Two observer records: median raw -5, less 1 dB correction, is -6.
                link(0, 2, -6.0, "measured"),
                link(2, 0, -6.0, "measured"),
                link(2, 5, 3.0, "recorded"),
                link(5, 2, 3.0, "recorded"),
                link(1, 5, -2.0, "measured"),  # no raw record: unconfirmed, dropped
                link(5, 1, -2.0, "measured"),
                link(1, 4, -3.0, "unknown, model mean"),  # inferred, not observed
                link(4, 1, -3.0, "unknown, model mean"),
                link(3, 5, -1.0, "silent but audible"),  # not observed
                link(5, 3, -1.0, "silent but audible"),
            ],
        }

        def raw_link(a, b, snr, low, high, count):
            a_lat, a_lon = _latlon(a)
            b_lat, b_lon = _latlon(b)
            return {
                "node_a_id": f"key-{a}",
                "node_b_id": f"key-{b}",
                "a_lat": a_lat,
                "a_lon": a_lon,
                "b_lat": b_lat,
                "b_lon": b_lon,
                "snr": snr,
                "min_snr": low,
                "max_snr": high,
                "sample_count": count,
            }

        links = {
            "observers": [],
            "lastHopNodes": [],
            "links": [
                raw_link("a", "b", -3.0, -4.0, -2.0, 10),
                raw_link("a", "c", -12.0, -13.0, -10.0, 20),
                raw_link("c", "a", 2.0, 1.0, 3.0, 5),
            ],
        }
        a_lat, a_lon = _latlon("c")
        b_lat, b_lon = _latlon("f")
        segments = {
            "segments": [
                {"positions": [[a_lat, a_lon], [b_lat, b_lon]], "count": 7},
                {
                    "positions": [
                        [54.900, -1.500],
                        [54.901, -1.501],
                    ],
                    "count": 3,
                },
            ]
        }
        self.cal.write_text(json.dumps(cal), encoding="utf-8")
        self.links.write_text(json.dumps(links), encoding="utf-8")
        self.segments.write_text(json.dumps(segments), encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def build(self):
        return O.build_observed(self.cal, self.links, self.segments)


class Build(_Fixture):
    def test_only_observed_pairs_and_their_nodes_survive(self):
        payload = self.build()
        self.assertEqual(payload["node_count"], 4)
        self.assertEqual(payload["archive_count"], 1)
        self.assertEqual(payload["observed"]["pairs"], {
            "measured": 2,
            "recorded": 1,
            "total": 3,
        })
        self.assertEqual(payload["observed"]["omitted_nodes"], [3, 4])
        self.assertEqual(payload["observed"]["omitted_roles"], {
            "CLIENT": 1,
            "REPEATER": 1,
        })
        self.assertEqual(payload["observed"]["components"], [4])
        self.assertEqual(payload["nodes"][0]["archive"], True)
        self.assertEqual([node["index"] for node in payload["nodes"]], [0, 1, 2, 3])

    def test_cross_check_confirms_and_drops(self):
        cross = self.build()["observed"]["cross_check"]
        self.assertEqual(cross["measured_pairs"], 3)
        self.assertEqual(cross["measured_confirmed"], 2)
        self.assertEqual(cross["measured_unconfirmed"], [[1, 5]])
        self.assertEqual(cross["recorded_pairs"], 1)
        self.assertEqual(cross["recorded_confirmed"], 1)
        self.assertEqual(cross["recorded_unconfirmed"], [])
        self.assertEqual(cross["duplicate_direction_pairs"], 1)
        self.assertLess(cross["measured_snr_max_abs_diff"], 1e-9)
        self.assertEqual(cross["raw_measured_records"], 3)
        self.assertEqual(cross["raw_measured_pairs"], 2)
        self.assertEqual(cross["raw_recorded_segments"], 2)

    def test_a_pair_observed_at_both_ends_gets_each_direction(self):
        payload = self.build()
        links = {(link["a"], link["b"]): link for link in payload["links"]}
        # a -> c was reported by c at 2 dB, less the 1 dB correction; c -> a by a at -12 dB.
        self.assertEqual(links[(0, 2)]["snr"], 1.0)
        self.assertEqual(links[(2, 0)]["snr"], -13.0)
        self.assertEqual(links[(0, 2)]["direction"], "both")
        self.assertEqual(links[(0, 2)]["samples"], 5)
        self.assertEqual(links[(2, 0)]["samples"], 20)
        self.assertEqual(payload["observed"]["directions"]["both"], 1)
        self.assertEqual(payload["observed"]["directions"]["below_floor"], 1)

    def test_a_one_sided_measurement_keeps_the_pair_fit_value_and_its_spread(self):
        payload = self.build()
        links = {(link["a"], link["b"]): link for link in payload["links"]}
        self.assertEqual(links[(0, 1)]["snr"], -4.0)
        self.assertEqual(links[(1, 0)]["snr"], -4.0)
        self.assertEqual(links[(0, 1)]["direction"], "one-sided")
        self.assertEqual(links[(0, 1)]["samples"], 10)
        self.assertEqual(links[(0, 1)]["min_snr"], -5.0)
        self.assertEqual(links[(0, 1)]["max_snr"], -3.0)

    def test_a_recorded_pair_uses_the_cal4c_expected_snr_both_ways(self):
        payload = self.build()
        links = {(link["a"], link["b"]): link for link in payload["links"]}
        self.assertEqual(links[(2, 3)]["snr"], 3.0)
        self.assertEqual(links[(3, 2)]["snr"], 3.0)
        self.assertEqual(links[(2, 3)]["kind"], "recorded")
        self.assertEqual(links[(2, 3)]["segment_count"], 7)

    def test_the_file_names_its_sources_by_content(self):
        observed = self.build()["observed"]
        for key in ("cal4c", "network_links", "multihop_paths"):
            self.assertEqual(len(observed["sources"][key]["sha256"]), 64)
            self.assertGreater(observed["sources"][key]["bytes"], 0)

    def test_the_build_is_deterministic(self):
        first = json.dumps(self.build(), sort_keys=True)
        second = json.dumps(self.build(), sort_keys=True)
        self.assertEqual(first, second)

    def test_a_new_file_is_written_once_and_never_overwritten(self):
        payload = self.build()
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "topology.json"
            O.write_observed(payload, out)
            before = out.read_text(encoding="utf-8")
            with self.assertRaises(FileExistsError):
                O.write_observed(payload, out)
            self.assertEqual(out.read_text(encoding="utf-8"), before)


class Loadable(_Fixture):
    def test_the_written_file_loads_as_fixed_directed_links(self):
        payload = self.build()
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "topology.json"
            O.write_observed(payload, out)
            scenario = T.load_topology(out)
        self.assertTrue(scenario.fixed_geometry)
        self.assertEqual(scenario.node_count, 4)
        self.assertEqual(len(scenario.links), 6)
        self.assertEqual(scenario.links[(0, 2)], 1.0)
        self.assertEqual(scenario.links[(2, 0)], -13.0)
        self.assertEqual(scenario.archives, [0])


class RawBuild(unittest.TestCase):
    """A raw build keeps the observer records' own SNR and filters the segments itself."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        names = ("a", "b", "c", "d", "e")
        self.keys = [f"{index:02x}" + "0" * 62 for index in range(len(names))]
        nodes = []
        for index, name in enumerate(names):
            lat, lon = _latlon(name)
            nodes.append(
                {
                    "public_key": self.keys[index],
                    "lat": lat,
                    "lon": lon,
                    "role": "REPEATER",
                    "relay_count_24h": 1,
                    "advert_count": 1,
                }
            )
        links = {
            "observers": [nodes[0]],
            "lastHopNodes": nodes[1:],
            "links": [
                self.raw_link("a", 0, 1, -3.0, -4.0, -2.0, 10),
                self.raw_link("a", 0, 2, -12.0, -13.0, -10.0, 20),
                self.raw_link("c", 2, 0, 2.0, 1.0, 3.0, 5),
            ],
        }
        segments = {
            "segments": [
                {"positions": [_latlon("b"), _latlon("d")], "count": 7},
                {"positions": [_latlon("c"), _latlon("e")], "count": 3},
                {"positions": [_latlon("a"), _latlon("a")], "count": 9},
            ]
        }
        self.links = root / "links.json"
        self.segments = root / "segments.json"
        self.corescope = root / "corescope.json"
        self.links.write_text(json.dumps(links), encoding="utf-8")
        self.segments.write_text(json.dumps(segments), encoding="utf-8")
        self.corescope.write_text(json.dumps({"nodes": nodes}), encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def raw_link(self, observer, a, b, snr, low, high, count):
        a_lat, a_lon = _latlon(observer)
        b_lat, b_lon = _latlon(("a", "b", "c", "d", "e")[b])
        return {
            "node_a_id": self.keys[a],
            "node_b_id": self.keys[b],
            "a_lat": a_lat,
            "a_lon": a_lon,
            "b_lat": b_lat,
            "b_lon": b_lon,
            "snr": snr,
            "min_snr": low,
            "max_snr": high,
            "sample_count": count,
        }

    def build(self, **kwargs):
        return O.build_observed_raw(
            self.links,
            self.segments,
            self.corescope,
            preset="NARROW_SLOW",
            region="EU_N_868",
            **kwargs,
        )

    def test_measured_links_keep_the_raw_record_and_its_direction(self):
        payload = self.build()
        links = {(link["a"], link["b"]): link for link in payload["links"]}
        # The fixture's keys sort in index order, so raw indices are the output indices.
        self.assertEqual(links[(0, 1)]["snr"], -4.0)
        self.assertEqual(links[(1, 0)]["snr"], -4.0)
        self.assertEqual(links[(0, 1)]["direction"], "one-sided")
        self.assertEqual(links[(0, 1)]["snr_source"], "raw")
        self.assertEqual(links[(2, 0)]["snr"], -13.0)
        self.assertEqual(links[(0, 2)]["snr"], 1.0)
        self.assertEqual(links[(0, 2)]["direction"], "both")
        self.assertEqual(links[(0, 2)]["samples"], 5)

    def test_recorded_segments_are_filtered_and_defaulted(self):
        payload = self.build()
        links = {(link["a"], link["b"]): link for link in payload["links"]}
        recorded = links[(1, 3)]
        self.assertEqual(recorded["kind"], "recorded")
        self.assertEqual(recorded["snr"], 0.0)
        self.assertEqual(recorded["snr_source"], "default")
        self.assertEqual(recorded["segment_count"], 7)
        self.assertEqual(links[(3, 1)]["snr"], 0.0)
        cross = payload["observed"]["cross_check"]
        self.assertEqual(cross["raw_segments"], 3)
        self.assertEqual(cross["segments_below_min_count"], 1)
        self.assertEqual(cross["segments_self"], 1)
        self.assertEqual(cross["recorded_pairs"], 1)
        self.assertEqual(cross["recorded_segments"], 7)

    def test_the_default_snr_is_a_flag_and_is_recorded(self):
        payload = self.build(recorded_snr_db=-5.0)
        links = {(link["a"], link["b"]): link for link in payload["links"]}
        self.assertEqual(links[(1, 3)]["snr"], -5.0)
        self.assertEqual(payload["observed"]["recorded_snr_db"], -5.0)

    def test_only_nodes_in_a_kept_pair_survive(self):
        payload = self.build()
        self.assertEqual(payload["node_count"], 4)
        self.assertEqual(payload["observed"]["node_count_before"], 5)
        self.assertEqual(payload["observed"]["omitted_nodes"], [4])
        self.assertEqual(payload["observed"]["omitted_roles"], {"REPEATER": 1})
        self.assertEqual(payload["observed"]["components"], [4])
        self.assertEqual(payload["observed"]["pairs"], {
            "measured": 2,
            "recorded": 1,
            "total": 3,
        })

    def test_the_raw_build_is_deterministic_and_writes_once(self):
        first = json.dumps(self.build(), sort_keys=True)
        second = json.dumps(self.build(), sort_keys=True)
        self.assertEqual(first, second)
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "topology.json"
            O.write_observed(self.build(), out)
            with self.assertRaises(FileExistsError):
                O.write_observed(self.build(), out)

    def test_the_command_writes_a_new_file_from_raw_inputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "v2.json"
            O.main(
                [
                    "--from-raw",
                    "--links", str(self.links),
                    "--segments", str(self.segments),
                    "--corescope", str(self.corescope),
                    "--out", str(out),
                    "--recorded-snr-db", "-2.5",
                    "--summary",
                ]
            )
            payload = json.loads(out.read_text())
        self.assertEqual(payload["observed"]["builder"], "raw")
        self.assertEqual(payload["observed"]["recorded_snr_db"], -2.5)


class LargestComponent(unittest.TestCase):
    """The v3 split: keep the largest component and name the nodes it left unlinked."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        names = ("a", "b", "c", "d", "e", "f")
        self.keys = [f"{index:02x}" + "0" * 62 for index in range(len(names))]
        nodes = [
            {
                "public_key": self.keys[index],
                "lat": _latlon(name)[0],
                "lon": _latlon(name)[1],
                "role": "REPEATER",
                "relay_count_24h": 1,
                "advert_count": 1,
            }
            for index, name in enumerate(names)
        ]
        links = {
            "observers": [nodes[0]],
            "lastHopNodes": nodes[1:],
            "links": [
                {
                    "node_a_id": self.keys[0],
                    "node_b_id": self.keys[1],
                    "a_lat": _latlon("a")[0],
                    "a_lon": _latlon("a")[1],
                    "b_lat": _latlon("b")[0],
                    "b_lon": _latlon("b")[1],
                    "snr": 2.0,
                    "min_snr": 1.0,
                    "max_snr": 3.0,
                    "sample_count": 5,
                }
                ,{
                    "node_a_id": self.keys[0],
                    "node_b_id": self.keys[2],
                    "a_lat": _latlon("a")[0],
                    "a_lon": _latlon("a")[1],
                    "b_lat": _latlon("c")[0],
                    "b_lon": _latlon("c")[1],
                    "snr": -2.0,
                    "min_snr": -3.0,
                    "max_snr": -1.0,
                    "sample_count": 5,
                }
            ],
        }
        segments = {
            "segments": [
                {"positions": [_latlon("b"), _latlon("d")], "count": 7},
                {"positions": [_latlon("e"), _latlon("f")], "count": 7},
            ]
        }
        self.links = root / "links.json"
        self.segments = root / "segments.json"
        self.corescope = root / "corescope.json"
        self.links.write_text(json.dumps(links))
        self.segments.write_text(json.dumps(segments))
        self.corescope.write_text(json.dumps({"nodes": nodes}))

    def tearDown(self):
        self.tmp.cleanup()

    def build(self, largest):
        return O.build_observed_raw(
            self.links, self.segments, self.corescope, largest_component=largest
        )

    def test_the_island_is_dropped_and_recorded_as_unlinked(self):
        full = self.build(False)
        split = self.build(True)
        self.assertEqual(full["observed"]["components"], [4, 2])
        self.assertEqual(full["node_count"], 6)
        self.assertEqual(split["schema"], "sfpp-topology-v3")
        self.assertEqual(split["node_count"], 4)
        self.assertEqual(split["observed"]["components"], [4])
        self.assertEqual(split["observed"]["split"], "largest-component")
        self.assertEqual(split["observed"]["unlinked_components"], [2])
        unlinked = split["observed"]["unlinked_nodes"]
        self.assertEqual([row["source_index"] for row in unlinked], [4, 5])
        self.assertTrue(all("index" not in row for row in unlinked))
        self.assertEqual([row["role"] for row in unlinked], ["REPEATER", "REPEATER"])
        self.assertEqual([row["archive"] for row in unlinked], [False, False])
        self.assertTrue(all(row["x"] is not None and row["y"] is not None for row in unlinked))
        self.assertNotIn(4, split["observed"]["largest_component_nodes"])
        self.assertNotIn(5, split["observed"]["largest_component_nodes"])
        self.assertEqual(full["node_count"], 6)
        self.assertTrue(
            all(link["a"] < 4 and link["b"] < 4 for link in split["links"])
        )

    def test_the_split_world_loads_with_one_component(self):
        payload = self.build(True)
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "v3.json"
            O.write_observed(payload, out)
            scenario = T.load_topology(out)
        self.assertEqual(scenario.node_count, 4)
        self.assertEqual(payload["observed"]["pairs"]["total"], 3)
        self.assertEqual(payload["link_counts"]["directed"], 6)


class LargestComponentCases(unittest.TestCase):
    """The corner cases the split has to get right: offsets, ties, measured islands, renumbering."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def build(self, names, measured=(), segments=(), observers=(), **kwargs):
        keys = [f"{index:02x}" + "0" * 62 for index in range(len(names))]
        nodes = []
        for index, name in enumerate(names):
            lat, lon = _latlon(name)
            nodes.append(
                {
                    "public_key": keys[index],
                    "lat": lat,
                    "lon": lon,
                    "role": "REPEATER",
                    "relay_count_24h": 1,
                    "advert_count": 1,
                }
            )
        links = {
            "observers": [nodes[index] for index in observers],
            "lastHopNodes": nodes,
            "links": [],
        }
        for observer, a, b, snr, low, high, count in measured:
            obs_lat, obs_lon = _latlon(names[observer])
            b_lat, b_lon = _latlon(names[b])
            links["links"].append(
                {
                    "node_a_id": keys[a],
                    "node_b_id": keys[b],
                    "a_lat": obs_lat,
                    "a_lon": obs_lon,
                    "b_lat": b_lat,
                    "b_lon": b_lon,
                    "snr": snr,
                    "min_snr": low,
                    "max_snr": high,
                    "sample_count": count,
                }
            )
        segment_rows = {
            "segments": [
                {"positions": [_latlon(names[a]), _latlon(names[b])], "count": count}
                for a, b, count in segments
            ]
        }
        links_path = self.root / "links.json"
        segments_path = self.root / "segments.json"
        corescope_path = self.root / "corescope.json"
        links_path.write_text(json.dumps(links))
        segments_path.write_text(json.dumps(segment_rows))
        corescope_path.write_text(json.dumps({"nodes": nodes}))
        return O.build_observed_raw(
            links_path,
            segments_path,
            corescope_path,
            preset="NARROW_SLOW",
            region="EU_N_868",
            **kwargs,
        )

    def test_the_unlinked_source_index_keeps_the_omitted_nodes_in_the_offset(self):
        payload = self.build(
            names=("a", "b", "c", "d", "e", "f", "g"),
            observers=(0, 2),
            measured=[
                (0, 0, 1, -3.0, -4.0, -2.0, 10),
                (0, 0, 2, -12.0, -13.0, -10.0, 20),
                (2, 2, 0, 2.0, 1.0, 3.0, 5),
            ],
            segments=[(1, 3, 7), (5, 6, 7)],
            largest_component=True,
        )
        # e (index 4) has no link and is omitted; f and g (5 and 6) are the island.
        self.assertEqual(payload["observed"]["omitted_nodes"], [4])
        self.assertEqual(payload["node_count"], 4)
        self.assertEqual(
            [row["source_index"] for row in payload["observed"]["unlinked_nodes"]],
            [5, 6],
        )
        cross = payload["observed"]["cross_check"]
        self.assertEqual(cross["raw_measured_records"], 3)
        self.assertEqual(cross["raw_measured_pairs"], 2)
        self.assertEqual(cross["measured_pairs"], 2)
        self.assertEqual(cross["raw_recorded_pairs"], 2)
        self.assertEqual(cross["recorded_pairs"], 1)
        self.assertEqual(cross["raw_recorded_segments"], 14)
        self.assertEqual(cross["recorded_segments"], 7)

    def test_a_measured_island_is_dropped_and_the_cross_check_is_pre_cut(self):
        payload = self.build(
            names=("a", "b", "c", "d", "e"),
            observers=(0, 2, 3),
            measured=[
                (0, 0, 1, -3.0, -4.0, -2.0, 10),
                (0, 0, 2, -12.0, -13.0, -10.0, 20),
                (2, 2, 0, 2.0, 1.0, 3.0, 5),
                (3, 3, 4, 2.0, 1.0, 3.0, 5),
            ],
            segments=[(1, 2, 7)],
            largest_component=True,
        )
        self.assertEqual(payload["observed"]["components"], [3])
        self.assertEqual(payload["observed"]["unlinked_components"], [2])
        self.assertEqual(
            [row["source_index"] for row in payload["observed"]["unlinked_nodes"]],
            [3, 4],
        )
        cross = payload["observed"]["cross_check"]
        self.assertEqual(cross["raw_measured_records"], 4)
        self.assertEqual(cross["raw_measured_pairs"], 3)
        self.assertEqual(cross["measured_pairs"], 2)
        self.assertEqual(payload["observed"]["pairs"]["measured"], 2)
        self.assertEqual(payload["link_counts"]["measured"], 2)
        self.assertTrue(
            all(link["a"] < 3 and link["b"] < 3 for link in payload["links"])
        )

    def test_a_tie_for_largest_keeps_the_smaller_node_group(self):
        payload = self.build(
            names=("a", "b", "c", "d"),
            observers=(0, 2),
            measured=[
                (0, 0, 1, -3.0, -4.0, -2.0, 10),
                (2, 2, 3, 2.0, 1.0, 3.0, 5),
            ],
            largest_component=True,
        )
        # Two 2-node components; _components sorts (-len, group), so the [0, 1] group wins.
        self.assertEqual(payload["observed"]["components"], [2])
        self.assertEqual(payload["node_count"], 2)
        self.assertEqual(
            [row["source_index"] for row in payload["observed"]["unlinked_nodes"]],
            [2, 3],
        )

    def test_more_than_two_components_are_all_listed(self):
        payload = self.build(
            names=("a", "b", "c", "d", "e", "f", "g"),
            observers=(0, 2),
            measured=[
                (0, 0, 1, -3.0, -4.0, -2.0, 10),
                (0, 0, 2, -12.0, -13.0, -10.0, 20),
                (2, 2, 0, 2.0, 1.0, 3.0, 5),
            ],
            segments=[(3, 4, 7), (5, 6, 7)],
            largest_component=True,
        )
        self.assertEqual(payload["observed"]["components"], [3])
        self.assertEqual(payload["observed"]["unlinked_components"], [2, 2])
        self.assertEqual(
            [row["source_index"] for row in payload["observed"]["unlinked_nodes"]],
            [3, 4, 5, 6],
        )
        self.assertEqual(payload["node_count"], 3)

    def test_a_single_component_still_gets_the_v3_schema_and_split(self):
        payload = self.build(
            names=("a", "b", "c", "d"),
            observers=(0, 2),
            measured=[
                (0, 0, 1, -3.0, -4.0, -2.0, 10),
                (0, 0, 2, -12.0, -13.0, -10.0, 20),
                (2, 2, 0, 2.0, 1.0, 3.0, 5),
            ],
            segments=[(1, 3, 7)],
            largest_component=True,
        )
        self.assertEqual(payload["schema"], "sfpp-topology-v3")
        self.assertEqual(payload["observed"]["split"], "largest-component")
        self.assertEqual(payload["observed"]["components"], [4])
        self.assertEqual(payload["observed"]["unlinked_components"], [])
        self.assertEqual(payload["observed"]["unlinked_nodes"], [])
        self.assertEqual(payload["node_count"], 4)

    def test_the_renumbering_map_and_retained_snrs_are_pinned(self):
        kwargs = {
            "names": ("a", "b", "c", "d", "e", "f"),
            "observers": (0, 4),
            "measured": [
                (0, 0, 3, -4.0, -5.0, -3.0, 10),
                (0, 0, 4, -2.0, -3.0, -1.0, 20),
                (4, 4, 0, 2.0, 1.0, 3.0, 5),
            ],
            "segments": [(3, 4, 7), (4, 5, 7), (1, 2, 7)],
        }
        full = self.build(largest_component=False, **kwargs)
        split = self.build(largest_component=True, **kwargs)
        self.assertEqual(full["observed"]["components"], [4, 2])
        self.assertEqual(split["observed"]["components"], [4])
        self.assertEqual(
            [row["source_index"] for row in split["observed"]["unlinked_nodes"]],
            [1, 2],
        )
        # Retained old indices (0, 3, 4, 5) become new indices 0, 1, 2, 3.
        for new, old in enumerate((0, 3, 4, 5)):
            for field in ("x", "y", "role", "archive"):
                self.assertEqual(
                    split["nodes"][new][field], full["nodes"][old][field]
                )
        self.assertEqual(
            [(link["a"], link["b"]) for link in split["links"]],
            [(0, 1), (0, 2), (1, 0), (1, 2), (2, 0), (2, 1), (2, 3), (3, 2)],
        )
        measured = split["links"][0]
        self.assertEqual((measured["a"], measured["b"]), (0, 1))
        self.assertEqual(measured["kind"], "measured")
        self.assertEqual(measured["snr"], -5.0)
        self.assertEqual(measured["samples"], 10)
        recorded = split["links"][3]
        self.assertEqual((recorded["a"], recorded["b"]), (1, 2))
        self.assertEqual(recorded["kind"], "recorded")
        self.assertEqual(recorded["snr"], 0.0)
        self.assertEqual(recorded["segment_count"], 7)
        self.assertEqual(split["link_counts"], {
            "pairs": 4,
            "directed": 8,
            "measured": 2,
            "recorded": 2,
        })


if __name__ == "__main__":
    unittest.main()
