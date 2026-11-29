"""The coverage, repair and cost figures, each checked against a case worked out by hand."""

import gzip
import json
import os
import tempfile
import unittest
from pathlib import Path

from . import bench
from . import scorecard as SC


def view(**overrides):
    base = {
        "scored": [],
        "compose_ms": {},
        "sender": {},
        "nodes": 0,
        "archives": [],
        "ordinary": [],
        "running": True,
        "first_held": {},
        "final_held": {},
        "live": {},
        "heard": {},
        "outages": [],
        "duration_ms": 36_000_000.0,
        "end_ms": 36_900_000.0,
        "returns": [],
        "hops_to_archive": {},
        "archive_reach": {},
        "preload": set(),
        "preload_initial": {},
        "preload_repairable": {},
        "preload_dropped": {},
    }
    base.update(overrides)
    return base


def s(seconds):
    return seconds * 1000.0


class Distributions(unittest.TestCase):
    def test_percentile_is_nearest_rank_on_n_minus_one(self):
        values = list(range(1, 11))
        self.assertEqual(SC.percentile(values, 0.10), 1)
        self.assertEqual(SC.percentile(values, 0.90), 9)
        self.assertEqual(SC.percentile(values, 0.50), 5)
        self.assertIsNone(SC.percentile([], 0.5))

    def test_dist_matches_the_campaign_report_rule(self):
        out = SC.dist([1, 2, 3, 4, 5, 6, 7, 8, 9, 10])
        self.assertEqual(
            (out["min"], out["p10"], out["median"], out["mean"], out["p90"], out["max"]),
            (1, 1, 5.5, 5.5, 9, 10),
        )
        self.assertIsNone(SC.dist([None]))

    def test_spread_over_seeds(self):
        out = SC.spread([2.0, 4.0, None])
        self.assertEqual((out["n"], out["mean"], out["min"], out["max"]), (2, 3.0, 2.0, 4.0))
        self.assertAlmostEqual(out["sd"], 2 ** 0.5)


class LoadResults(unittest.TestCase):
    def test_a_campaign_manifest_is_not_a_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            meta = {
                "sim_version": "1.56.3",
                "commit": "abc",
                "world": "topology.json",
                "seeds": [1, 2],
                "cells": ["standard"],
            }
            (Path(tmp) / "campaign-meta.json").write_text(json.dumps(meta))
            (Path(tmp) / "stamp.json").write_text(json.dumps({"sim_version": "1.56.3"}))
            valid = {"sim_version": "1.56.3", "seed": 1, "scorecard": {}}
            (Path(tmp) / "cell.json").write_text(json.dumps(valid))
            items = SC.load_results(tmp)
        self.assertEqual([Path(item["path"]).name for item in items], ["cell.json"])
        self.assertTrue(SC.looks_like_result(valid))
        self.assertFalse(SC.looks_like_result(meta))
        self.assertFalse(SC.looks_like_result({"sim_version": "1.56.3"}))


class ArchiveCoverage(unittest.TestCase):
    def test_denominator_is_the_scored_texts_and_the_ceiling_is_the_union(self):
        # Four scored texts; archive 0 holds a, b, c; archive 1 holds a, b and a preloaded p.
        v = view(
            scored=["a", "b", "c", "d"],
            archives=[0, 1],
            final_held={0: {"a", "b", "c"}, 1: {"a", "b", "p"}},
            live={0: {"a", "b"}, 1: {"a"}},
            first_held={0: {"c": (5.0, "requested")}, 1: {}},
            outages=[[], [(s(100), s(400))]],
        )
        out = SC.archive_coverage(v)
        self.assertEqual(out["texts"], 4)
        self.assertEqual(out["archives"]["0"]["held_texts"], 3)
        self.assertEqual(out["archives"]["0"]["held_share"], 0.75)
        self.assertEqual(out["archives"]["1"]["held_texts"], 2)
        self.assertEqual(out["archives"]["1"]["held_share"], 0.5)
        self.assertEqual(out["archives"]["0"]["live_share"], 0.5)
        self.assertEqual(out["archives"]["1"]["live_share"], 0.25)
        self.assertEqual(out["archives"]["1"]["offline_s"], 300.0)
        self.assertEqual(out["ceiling"], 0.75)
        self.assertEqual(out["in_no_archive"], 1)
        self.assertEqual(out["held"]["min"], 0.5)

    def test_nothing_scored_is_not_a_zero(self):
        self.assertIsNone(SC.archive_coverage(view(archives=[0], final_held={0: set()}, live={0: set()})))


class OrdinaryCoverage(unittest.TestCase):
    def test_paths_and_online_cut(self):
        # Three scored texts. Node 2 heard a live and b by overhearing; node 3 was away for 80% of
        # the run and heard nothing; node 4 got c by asking, 30 s after archive 0 first held it.
        v = view(
            scored=["a", "b", "c"],
            nodes=5,
            archives=[0, 1],
            ordinary=[2, 3, 4],
            first_held={
                0: {"a": (s(10), "live"), "b": (s(20), "live"), "c": (s(30), "live")},
                2: {"a": (s(11), "live"), "b": (s(50), "overheard")},
                4: {"c": (s(60), "requested")},
            },
            heard={2: {"a", "b"}, 3: set(), 4: {"c"}},
            outages=[[], [], [], [(0.0, s(28_800))], []],
            hops_to_archive={2: 1, 3: 2},
        )
        out = SC.ordinary_coverage(v)
        self.assertEqual(out["nodes"], 3)
        self.assertEqual(out["per_node"]["live"], [1, 0, 0])
        self.assertEqual(out["per_node"]["overheard"], [1, 0, 0])
        self.assertEqual(out["per_node"]["requested"], [0, 0, 1])
        self.assertEqual(out["per_node"]["offline_s"], [0.0, 28_800.0, 0.0])
        self.assertEqual(out["per_node"]["hops_to_archive"], [1, 2, None])
        self.assertEqual(out["nodes_holding_none"], 1)
        self.assertEqual(out["nodes_filing_overheard"], 1)
        self.assertEqual(out["texts_by_path"], {"live": 1, "overheard": 1, "requested": 1})
        # Over all three: shares 2/3, 0, 1/3. Online for at least half the run: nodes 2 and 4 only.
        self.assertEqual(out["held_share_all"]["n"], 3)
        self.assertEqual(out["held_share_all"]["min"], 0.0)
        self.assertEqual(out["held_share_online_half"]["n"], 2)
        self.assertEqual(out["held_share_online_half"]["min"], round(1 / 3, 4))
        # Nodes 2 and 3 have a path to an archive; node 4 has none in this view.
        self.assertEqual(out["nodes_unreachable"], 1)
        self.assertEqual(out["held_share_reachable"]["n"], 2)
        self.assertEqual(out["held_share_reachable"]["min"], 0.0)
        # Overheard b reached node 2 30 s after archive 0 held it; requested c reached node 4 30 s on.
        self.assertEqual(out["overheard_lag_s"]["median"], 30.0)
        self.assertEqual(out["requested_lag_s"]["median"], 30.0)

    def test_the_online_half_cut_splits_by_overhearing_logic_membership(self):
        v = view(
            scored=["a", "b", "c"],
            nodes=5,
            archives=[0],
            ordinary=[2, 3, 4],
            overhear_nodes={2},
            first_held={
                0: {"a": (s(10), "live"), "b": (s(20), "live"), "c": (s(30), "live")},
                2: {"a": (s(11), "live"), "b": (s(50), "overheard")},
                4: {"c": (s(60), "requested")},
            },
            heard={2: {"a", "b"}, 3: set(), 4: {"c"}},
            outages=[[], [], [], [(0.0, s(28_800))], []],
            hops_to_archive={2: 1, 3: 2},
        )
        out = SC.ordinary_coverage(v)
        self.assertEqual(out["nodes_running_overhear_logic"], 1)
        self.assertEqual(out["per_node"]["files_overheard"], [True, False, False])
        # Node 2 runs the logic and holds 2/3; node 4 does not and holds 1/3; node 3 is offline.
        self.assertEqual(out["held_share_online_half_filing"]["n"], 1)
        self.assertEqual(out["held_share_online_half_filing"]["mean"], round(2 / 3, 4))
        self.assertEqual(out["held_share_online_half_not_filing"]["n"], 1)
        self.assertEqual(out["held_share_online_half_not_filing"]["mean"], round(1 / 3, 4))


    def test_the_possible_set_is_what_a_reachable_archive_holds_plus_live(self):
        # Four scored texts, six nodes; archive 0 reaches nodes 2 and 4, archive 1 reaches node 3.
        v = view(
            scored=["a", "b", "c", "d"],
            nodes=6,
            archives=[0, 1],
            ordinary=[2, 3, 4, 5],
            archive_reach={0: {0, 2, 4}, 1: {1, 3}},
            final_held={0: {"a", "b"}, 1: {"a", "c"}},
            first_held={
                2: {"a": (s(10), "live"), "b": (s(20), "overheard")},
                3: {"c": (s(30), "live")},
                4: {"a": (s(40), "live")},
                5: {"d": (s(50), "live")},
            },
            heard={2: {"a", "b"}, 3: {"c"}, 4: {"a"}, 5: {"d"}},
            outages=[[], [], [], [], [], []],
            hops_to_archive={2: 1, 3: 1, 4: 2, 5: None},
        )
        out = SC.ordinary_coverage(v)
        # Node 2: possible {a,b}, held 2/2. Node 3: possible {a,c}, held 1/2. Node 4: {a,b}, 1/2.
        self.assertEqual(out["per_node"]["possible"], [2, 2, 2, None])
        self.assertEqual(out["per_node"]["held_possible"], [2, 1, 1, None])
        self.assertEqual(out["nodes_possible"], 3)
        self.assertEqual(out["held_share_possible"]["n"], 3)
        self.assertEqual(out["held_share_possible"]["min"], 0.5)
        self.assertEqual(out["held_share_possible"]["mean"], round(2 / 3, 4))
        # The all-node reachable cut still divides by every scored text.
        self.assertEqual(out["held_share_reachable"]["n"], 3)
        self.assertEqual(out["held_share_reachable"]["mean"], round(1 / 3, 4))


class RepairLag(unittest.TestCase):
    def build(self):
        # Archives 0, 1, 2; texts a, b, c composed at 0 s, 50 s and 200 s. Archive 2 is away from
        # 100 s to 500 s. Times below are seconds.
        return view(
            scored=["a", "b", "c"],
            compose_ms={"a": s(0), "b": s(50), "c": s(200)},
            archives=[0, 1, 2],
            final_held={0: {"a", "b", "c"}, 1: {"a", "b", "c"}, 2: {"a", "c"}},
            outages=[[], [], [(s(100), s(500))]],
            first_held={
                0: {"a": (s(10), "live"), "b": (s(700), "requested"), "c": (s(200), "live")},
                1: {"a": (s(70), "requested"), "b": (s(100), "live"), "c": (s(260), "overheard")},
                2: {"a": (s(40), "overheard"), "c": (s(800), "requested")},
            },
        )

    def test_packet_and_session_holes(self):
        out = SC.repair_lag(self.build())
        packet, session = out["packet"], out["session"]
        # Packet holes: a at archive 1 (lag 60 s) and archive 2 (30 s); b at archive 0 (600 s) and
        # archive 2 (never); c at archive 1 (60 s). Archive 2 was away when c was composed.
        self.assertEqual(packet["pairs"], 5)
        self.assertEqual(packet["repaired"], 4)
        self.assertEqual(packet["unrepaired"], 1)
        self.assertEqual(packet["p50_s"], 60.0)
        self.assertEqual(packet["p90_s"], 60.0)
        self.assertEqual(packet["max_s"], 600.0)
        # Only the never-repaired pair is still missing after an hour or six, of five judged.
        self.assertEqual(packet["missing_after_1h"], 0.2)
        self.assertEqual(packet["missing_after_6h"], 0.2)
        self.assertEqual(packet["missing_after_1h_of"], 5)
        # Session hole: c at archive 2, composed during its absence. It is timed from the first
        # time any archive held c (archive 0 at 200 s), as the metric defines M16: 800 - 200 = 600 s.
        self.assertEqual(session["pairs"], 1)
        self.assertEqual(session["p50_s"], 600.0)
        self.assertEqual(session["unrepaired"], 0)

    def test_old_holes_only_are_judged_after_the_horizon(self):
        v = self.build()
        v["duration_ms"] = s(3000)
        out = SC.repair_lag(v)["packet"]
        # Nothing is old enough to be judged after an hour when the run is 50 minutes long.
        self.assertEqual(out["missing_after_1h_of"], 0)
        self.assertIsNone(out["missing_after_1h"])

    def test_a_row_held_without_a_record_is_not_a_hole(self):
        v = self.build()
        v["final_held"][2].add("b")  # held, but the run recorded no first-held time for it
        out = SC.repair_lag(v)["packet"]
        self.assertEqual(out["unrepaired"], 0)

    def test_a_session_hole_of_an_archive_still_away_is_not_judged(self):
        v = self.build()
        v["outages"][2] = [(s(100), None)]
        out = SC.repair_lag(v)["session"]
        self.assertEqual(out["pairs"], 0)


class ArchiveBacklog(unittest.TestCase):
    def build(self):
        return view(
            scored=["a", "b", "c"],
            archives=[0, 1],
            duration_ms=s(900),
            first_held={
                0: {"a": (s(100), "live"), "b": (s(200), "live"), "c": (s(300), "live")},
                1: {"a": (s(100), "live"), "b": (s(350), "requested"), "c": (s(650), "requested")},
            },
            outages=[[], []],
        )

    def test_backlog_is_what_some_archive_holds_that_this_one_does_not(self):
        out = SC.archive_backlog(self.build())["archives"]
        # Samples at 300, 600 and 900 s. Archive 1 lacks b and c at 300, c at 600, nothing at 900.
        self.assertEqual(out["1"]["mean"], 1.0)
        self.assertEqual(out["1"]["max"], 2)
        self.assertEqual(out["1"]["end"], 0)
        self.assertEqual(out["1"]["p90"], 1)
        self.assertEqual(out["1"]["samples"], 3)
        self.assertEqual(out["0"]["max"], 0)

    def test_samples_while_the_archive_is_away_are_left_out(self):
        v = self.build()
        v["outages"][1] = [(s(250), s(400))]
        out = SC.archive_backlog(v)["archives"]["1"]
        self.assertEqual(out["samples"], 2)
        self.assertEqual(out["mean"], 0.5)

    def test_the_union_is_online_archives_only_and_scored_texts_only(self):
        v = view(
            scored=["a", "b"],
            archives=[0, 1],
            duration_ms=s(900),
            first_held={
                0: {
                    "p": (s(50), "requested"),  # preload, never scored
                    "a": (s(100), "live"),
                    "b": (s(100), "live"),
                },
                1: {"a": (s(100), "live")},
            },
            outages=[[(s(250), s(400))], []],
        )
        out = SC.archive_backlog(v)["archives"]["1"]
        # At 300 s archive 0 is away, so the union is archive 1's own {a}: no backlog, not the 2
        # that the all-archive union (a, b, and preload p) would give.
        self.assertEqual(out["max"], 1)
        self.assertAlmostEqual(out["mean"], 2 / 3, places=2)
        self.assertEqual(out["end"], 1)


class HistoryRepair(unittest.TestCase):
    """The damaged warm start is measured on the preload alone, never as scored repair."""

    def build(self):
        return view(
            scored=["a"],
            compose_ms={"a": s(40)},
            archives=[0, 1],
            duration_ms=s(7200),
            archive_reach={0: {0, 1}, 1: {0, 1}},
            preload={"p1", "p2", "p3"},
            preload_initial={0: {"p1"}, 1: {"p2", "p3"}},
            preload_repairable={
                0: {"p1", "p2", "p3"},
                1: {"p1", "p2", "p3"},
            },
            first_held={
                0: {"p2": (s(100), "requested"), "a": (s(50), "live")},
                1: {"p1": (s(50), "requested"), "a": (s(60), "requested")},
            },
            final_held={0: {"p1", "p2"}, 1: {"p1", "p2", "p3"}},
            outages=[[], []],
        )

    def test_preload_held_over_the_repairable_set_per_archive_and_over_time(self):
        out = SC.history_repair(self.build())
        self.assertEqual(out["objects"], 3)
        self.assertEqual(out["step_s"], 3600.0)
        first = out["archives"]["0"]
        self.assertEqual(first["repairable"], 3)
        self.assertEqual(first["initial_held"], 1)
        self.assertEqual(first["dropped"], 2)
        self.assertEqual(first["held_end"], 2)
        self.assertEqual(first["share_end"], round(2 / 3, 4))
        self.assertEqual(
            [(row["t_s"], row["held"]) for row in first["series"]],
            [(0.0, 1), (3600.0, 2), (7200.0, 2)],
        )
        second = out["archives"]["1"]
        self.assertEqual(second["dropped"], 1)
        self.assertEqual(second["share_end"], 1.0)
        self.assertEqual(
            [(row["t_s"], row["held"]) for row in second["series"]],
            [(0.0, 2), (3600.0, 3), (7200.0, 3)],
        )
        self.assertEqual(out["share_end"]["min"], round(2 / 3, 4))
        self.assertEqual(out["share_end"]["max"], 1.0)

    def test_the_history_is_preload_only_while_scored_repair_stays_in_repair_lag(self):
        v = self.build()
        history = SC.history_repair(v)
        for row in history["archives"].values():
            self.assertEqual(row["repairable"], 3)
        # The scored text a is not in the preload block, but archive 1's request for it is a hole
        # in the scored repair lag: 10 s after archive 0 first held a live.
        self.assertNotIn("a", v["preload"])
        lag = SC.repair_lag(v)
        self.assertEqual(lag["packet"]["pairs"], 1)
        self.assertEqual(lag["packet"]["p50_s"], 10.0)

    def test_the_backlog_stays_scored_only_beside_the_damaged_history(self):
        v = self.build()
        history = SC.history_repair(v)
        self.assertGreater(sum(row["dropped"] for row in history["archives"].values()), 0)
        backlog = SC.archive_backlog(v)["archives"]
        self.assertEqual(backlog["0"]["max"], 0)
        self.assertEqual(backlog["1"]["max"], 0)

    def test_no_preload_means_no_history_block(self):
        self.assertIsNone(SC.history_repair(view(scored=["a"], archives=[0])))


class SessionCatchup(unittest.TestCase):
    def test_taus_over_the_recoverable_set(self):
        v = view(
            first_held={
                5: {
                    "a": (s(1100), "requested"),
                    "b": (s(1200), "requested"),
                    "c": (s(1500), "requested"),
                    "old": (s(40), "live"),
                }
            },
            returns=[
                {
                    "archive": 5,
                    "t_return_ms": s(1000),
                    "missed": 6,
                    "recoverable": ["a", "b", "c", "d"],
                }
            ],
        )
        out = SC.session_catchup(v)[0]
        self.assertEqual(out["recoverable"], 4)
        self.assertEqual(out["missed"], 6)
        self.assertEqual(out["held_by_end"], 3)
        self.assertEqual(out["tau_50_s"], 200.0)  # the second of four
        self.assertIsNone(out["tau_90_s"])  # needs all four
        self.assertIsNone(out["tau_100_s"])
        self.assertTrue(out["censored"])

    def test_a_complete_catch_up_and_an_empty_set(self):
        v = view(
            first_held={7: {"a": (s(130), "requested"), "b": (s(110), "overheard")}},
            returns=[
                {"archive": 7, "t_return_ms": s(100), "missed": 2, "recoverable": ["a", "b"]},
                {"archive": 7, "t_return_ms": s(100), "missed": 0, "recoverable": []},
            ],
        )
        first, empty = SC.session_catchup(v)
        self.assertEqual((first["tau_50_s"], first["tau_90_s"], first["tau_100_s"]), (10.0, 30.0, 30.0))
        self.assertFalse(first["censored"])
        self.assertEqual(empty["recoverable"], 0)
        self.assertIsNone(empty["tau_100_s"])
        self.assertFalse(empty["censored"])


class NodeCost(unittest.TestCase):
    def test_peaks_means_and_the_share_of_the_run_over_each_threshold(self):
        v = view(nodes=2, archives=[0])
        samples = {
            "chutil": [[10.0, 30.0, 50.0], [5.0, 5.0, 5.0]],
            "tx": [[1.0, 6.0, 12.0], [0.5, 0.5, 0.5]],
            "tx_ms": [2000.0, 1000.0],
            "sfpp_tx_ms": [500.0, 0.0],
            "duty_blocked": [3, 0],
            "duty_cycle_percent": 10.0,
        }
        out = SC.node_cost(v, samples)
        per = out["per_node"]
        self.assertEqual(out["gate"]["tx_percent"], 5.0)
        self.assertEqual(per["tx_peak"], [12.0, 0.5])
        self.assertEqual(per["tx_mean"], [6.333, 0.5])
        self.assertEqual(per["tx_ge_gate_share"], [0.6667, 0.0])
        self.assertEqual(per["tx_ge_cap_share"], [0.3333, 0.0])
        self.assertEqual(per["chutil_p90"], [30.0, 5.0])
        self.assertEqual(per["chutil_peak"], [50.0, 5.0])
        self.assertEqual(per["chutil_ge_polite_share"], [0.6667, 0.0])
        self.assertEqual(per["chutil_ge_max_share"], [0.3333, 0.0])
        self.assertEqual(per["main_tx_s"], [2.0, 1.0])
        self.assertEqual(per["sfpp_tx_s"], [0.5, 0.0])
        summary = out["summary"]
        self.assertEqual(summary["tx_peak_max_node"], 0)
        self.assertEqual(summary["nodes_tx_peak_ge_gate"], 1)
        self.assertEqual(summary["nodes_tx_peak_ge_cap"], 1)
        self.assertEqual(summary["nodes_chutil_p90_ge_polite"], 1)
        self.assertEqual(summary["nodes_chutil_p90_ge_max"], 0)
        self.assertEqual(summary["duty_blocked_total"], 3)
        self.assertEqual(summary["sfpp_share_of_airtime"], round(0.5 / 3.0, 4))
        self.assertEqual(summary["top_sfpp_senders"][0]["node"], 0)
        self.assertTrue(summary["top_sfpp_senders"][0]["archive"])

    def test_no_gate_where_the_region_has_no_duty_cycle(self):
        v = view(nodes=1)
        samples = {
            "chutil": [[1.0]],
            "tx": [[9.0]],
            "tx_ms": [1000.0],
            "sfpp_tx_ms": [0.0],
            "duty_blocked": [0],
            "duty_cycle_percent": None,
        }
        out = SC.node_cost(v, samples)
        self.assertIsNone(out["gate"]["tx_percent"])
        self.assertIsNone(out["per_node"]["tx_ge_gate_share"][0])


class AirtimeByNode(unittest.TestCase):
    def test_one_channel_and_one_preset_hold_the_same_per_node_seconds(self):
        samples = {"tx_ms": [4000.0, 1000.0], "sfpp_tx_ms": [1500.0, 0.0]}
        kinds = {"text": 2000.0, "sr:advert": 1000.0, "sr:item_frame": 500.0, "position": 1500.0}
        phases = {
            "edges_ms": [60_000.0],
            "names": ["steady", "absent"],
            "airtime_ms": [{"sr:advert": 400.0, "text": 100.0}, {"sr:item_frame": 500.0, "sr:advert": 600.0}],
        }
        out = SC.airtime_by_node(view(), samples, kinds, phases, "SHORT_FAST")
        self.assertEqual(out["channels"], ["0"])
        self.assertEqual(out["presets"], ["SHORT_FAST"])
        self.assertTrue(out["one_bucket"])
        self.assertEqual(out["per_node"]["all_s"], [4.0, 1.0])
        self.assertEqual(out["per_node"]["sfpp_s"], [1.5, 0.0])
        self.assertEqual(out["per_node"]["sfpp_by_channel_s"]["0"], [1.5, 0.0])
        self.assertEqual(out["per_node"]["sfpp_by_preset_s"]["SHORT_FAST"], [1.5, 0.0])
        self.assertEqual(out["sfpp_by_kind_s"], {"sr:advert": 1.0, "sr:item_frame": 0.5})
        self.assertEqual(out["phases"]["sfpp_s"], [0.4, 1.1])
        self.assertEqual(out["phases"]["edges_s"], [60.0])


class SfppLoadShare(unittest.TestCase):
    def test_run_and_busiest_hour_airtime_and_byte_shares(self):
        hourly = {
            0: {"airtime_ms": 1000.0, "bytes": 100, "sfpp_airtime_ms": 100.0, "sfpp_bytes": 10},
            1: {"airtime_ms": 9000.0, "bytes": 200, "sfpp_airtime_ms": 3000.0, "sfpp_bytes": 50},
        }
        out = SC.sfpp_load_share(hourly)
        self.assertEqual(out["run"]["airtime_s"], 10.0)
        self.assertEqual(out["run"]["airtime_share"], round(3.1 / 10.0, 4))
        self.assertEqual(out["run"]["bytes_share"], round(60 / 300, 4))
        # Hour 1 carries the most airtime, so it is the busiest hour even though hour 0 is smaller.
        busiest = out["busiest_hour"]
        self.assertEqual(busiest["start_h"], 1)
        self.assertEqual(busiest["airtime_share"], round(3.0 / 9.0, 4))
        self.assertEqual(busiest["bytes_share"], round(50 / 200, 4))

    def test_no_hourly_load_is_not_a_zero(self):
        self.assertIsNone(SC.sfpp_load_share({}))
        self.assertIsNone(SC.sfpp_load_share(None))


def tx(uid, kind="sr:item_frame", t=0.0, end=1000.0, relay=False, texts=(), new=()):
    return {
        "uid": uid,
        "kind": kind,
        "src": 0,
        "t": t,
        "end": end,
        "relay": relay,
        "texts": tuple(texts),
        "new": list(new),
    }


class TransmissionCounting(unittest.TestCase):
    def records(self, *rows):
        return {row["uid"]: row for row in rows}

    def test_useful_redundant_relay_and_no_text_are_each_counted_once(self):
        records = self.records(
            tx(1, t=0, end=1000, texts=["a"], new=[(2, "a", "overheard")]),
            tx(2, t=1000, end=2000, texts=["a"]),
            tx(3, t=2000, end=3000, relay=True, texts=["a"], new=[(3, "a", "overheard")]),
            tx(4, kind="sr:advert", t=3000, end=4000),
        )
        out = SC.transmission_counting(view(scored=["a"]), records)
        self.assertEqual(out["total"], 4)
        self.assertEqual(out["text_frames"], 3)
        self.assertEqual((out["useful"], out["redundant"], out["relay"], out["no_text"]), (1, 1, 1, 1))
        self.assertEqual(out["by_kind"]["sr:advert"]["frames"], 1)
        self.assertEqual(out["by_kind"]["sr:item_frame"]["airtime_s"], 3.0)
        self.assertEqual(out["airtime_s"], 4.0)

    def test_copies_are_counted_after_the_first_transmission_that_delivered_the_text(self):
        # Frame 1 gets there first; 2 and 3 follow; 4 is carried before the first delivery and is
        # therefore not a copy after it.
        records = self.records(
            tx(1, t=0, end=1000, texts=["a"], new=[(2, "a", "overheard")]),
            tx(2, t=1000, end=2000, texts=["a"]),
            tx(3, t=2000, end=3000, relay=True, texts=["a"]),
            tx(4, t=2000, end=3000, texts=["b"]),
            tx(5, t=3000, end=4000, texts=["b"], new=[(2, "b", "requested")]),
        )
        out = SC.transmission_counting(view(scored=["a", "b", "c"]), records)
        self.assertEqual(out["texts_carried"], 2)
        self.assertEqual(out["texts_delivered"], 2)
        self.assertEqual(out["copies_after_first"]["per_text"], [2, 0])
        self.assertEqual(out["copies_after_first"]["total"], 2)
        self.assertEqual(out["never_delivered_texts"], 0)

    def test_a_text_never_delivered_counts_its_transmissions_but_no_copies(self):
        records = self.records(tx(1, texts=["a"]), tx(2, texts=["a"]))
        out = SC.transmission_counting(view(scored=["a"]), records)
        self.assertEqual(out["texts_carried"], 1)
        self.assertEqual(out["texts_delivered"], 0)
        self.assertEqual(out["never_delivered_texts"], 1)
        self.assertEqual(out["never_delivered_transmissions"], 2)
        self.assertIsNone(out["copies_after_first"]["mean"])

    def test_a_coded_frame_is_a_text_frame_without_a_per_text_copy_count(self):
        records = self.records(
            tx(1, kind="sr:coded", texts=["a", "b"], new=[(2, "a", "overheard")]),
        )
        out = SC.transmission_counting(view(scored=["a", "b"]), records)
        self.assertEqual(out["useful"], 1)
        self.assertEqual(out["texts_carried"], 0)
        self.assertEqual(out["texts_delivered"], 1)

    def test_preload_recovery_is_not_useful_and_duplicate_serves_are_recorded(self):
        records = self.records(
            tx(1, texts=["p"], new=[(2, "p", "overheard")]),
            tx(2, texts=["a"], new=[(2, "a", "overheard"), (3, "p", "overheard")]),
        )
        out = SC.transmission_counting(
            view(scored=["a"]), records, duplicate_serves=7
        )
        # A preload-only recovery is redundant work on the scored set, counted beside it; a frame
        # that also delivered a scored text is useful.
        self.assertEqual(out["useful"], 1)
        self.assertEqual(out["redundant"], 1)
        self.assertEqual(out["preload_useful_frames"], 1)
        self.assertEqual(out["duplicate_serves"], 7)


class OverhearingBonus(unittest.TestCase):
    def test_distinct_texts_nodes_reached_and_lag_from_the_original_send(self):
        v = view(
            scored=["a", "b", "c", "d"],
            nodes=6,
            archives=[0, 1],
            ordinary=[2, 3, 4],
            compose_ms={"a": s(10), "b": s(20), "c": s(30), "d": s(40)},
            first_held={
                2: {"a": (s(15), "overheard"), "b": (s(25), "requested")},
                3: {"a": (s(20), "requested")},
                4: {"c": (s(40), "requested")},
            },
        )
        out = SC.overhearing_bonus(v)
        self.assertEqual(out["unit"], "distinct-texts")
        self.assertTrue(out["upper_bound"])
        # M14 is the overheard path alone. a is the only text an ordinary node overheard.
        self.assertEqual(out["texts_reached"], 1)
        self.assertEqual(out["texts_reached_overheard"], 1)
        self.assertEqual(out["texts_reached_requested"], 3)
        self.assertEqual(out["nodes_per_text"]["n"], 1)
        self.assertEqual(out["nodes_per_text"]["mean"], 1.0)
        self.assertEqual(out["nodes_per_text"]["max"], 1)
        self.assertEqual(out["lag_s"]["median"], 5.0)
        self.assertEqual(out["overheard_lag_s"]["median"], 5.0)
        self.assertNotIn("requested_lag_s", out)


def small(**kwargs):
    common = dict(arm="enum", preset="SHORT_FAST", n=5, seed=2, hours=2, behind=1, preload_buckets=2)
    common.update(kwargs)
    return bench.scenario_t2(**common)


class OnARealRun(unittest.TestCase):
    """The section a bench result carries, against the numbers the same result already holds."""

    @classmethod
    def setUpClass(cls):
        cls.result = small()
        cls.card = cls.result["scorecard"]

    def test_the_scored_texts_are_the_injected_ones_and_not_the_preload(self):
        self.assertEqual(self.card["scored_texts"], 5)
        cover = self.card["archive_coverage"]
        self.assertEqual(cover["texts"], 5)
        for row in cover["archives"].values():
            self.assertLessEqual(row["held_texts"], 5)

    def test_every_archive_ends_holding_every_text_it_could_get(self):
        cover = self.card["archive_coverage"]
        self.assertEqual(cover["ceiling"], 1.0)
        self.assertEqual(cover["held"]["min"], 1.0)

    def test_the_session_catch_up_agrees_with_the_polled_one_to_within_the_poll(self):
        sessions = self.card["session_catchup"]
        self.assertEqual(len(sessions), 1)
        row = sessions[0]
        self.assertEqual(row["recoverable"], 5)
        self.assertFalse(row["censored"])
        self.assertLessEqual(abs(row["tau_100_s"] - self.result["catchup_s"]), 1.0)
        self.assertLessEqual(row["tau_50_s"], row["tau_90_s"])
        self.assertLessEqual(row["tau_90_s"], row["tau_100_s"])

    def test_the_away_archive_has_session_holes_and_the_others_have_none(self):
        lag = self.card["repair_lag"]
        self.assertEqual(lag["session"]["pairs"], 5)
        self.assertEqual(lag["session"]["unrepaired"], 0)

    def test_ordinary_nodes_hold_what_they_heard_and_paths_add_up(self):
        ordinary = self.card["ordinary_coverage"]
        paths = ordinary["texts_by_path"]
        total = sum(paths.values())
        shares = ordinary["held_share_all"]
        self.assertAlmostEqual(shares["mean"] * ordinary["nodes"] * ordinary["texts"], total, places=1)
        self.assertEqual(paths["requested"], 0)

    def test_the_airtime_split_adds_up_to_the_run_total(self):
        ledger = self.card["airtime"]
        self.assertAlmostEqual(
            sum(ledger["by_kind_s"].values()), sum(ledger["per_node"]["all_s"]),
            delta=0.1 * len(ledger["by_kind_s"]),
        )
        phases = ledger["phases"]
        self.assertEqual(phases["names"], ["steady", "absent", "return"])
        self.assertAlmostEqual(
            sum(phases["sfpp_s"]), sum(ledger["per_node"]["sfpp_s"]), delta=0.5
        )
        nodes = len(ledger["per_node"]["node"])
        self.assertEqual(len(ledger["per_node"]["sfpp_by_channel_s"]["0"]), nodes)
        self.assertEqual(len(ledger["per_node"]["sfpp_by_preset_s"][self.result["preset"]]), nodes)

    def test_per_node_vectors_cover_every_node(self):
        cost = self.card["node_cost"]
        nodes = len(cost["per_node"]["tx_peak"])
        self.assertEqual(nodes, self.result["nodes"])
        self.assertEqual(len(cost["per_node"]["main_tx_s"]), nodes)
        self.assertEqual(self.card["mesh_counters"]["duty_blocked_sends"], cost["summary"]["duty_blocked_total"])

    def test_per_node_detail_carries_held_counts_and_the_run_length(self):
        ordinary = self.card["ordinary_coverage"]
        self.assertEqual(len(ordinary["per_node"]["held"]), ordinary["nodes"])
        self.assertEqual(len(ordinary["per_node"]["offline_s"]), ordinary["nodes"])
        self.assertEqual(len(ordinary["per_node"]["files_overheard"]), ordinary["nodes"])
        self.assertIsNotNone(ordinary["held_share_online_half_filing"])
        self.assertIsNone(ordinary["held_share_online_half_not_filing"])
        self.assertGreater(ordinary["duration_s"], 0.0)
        for index, node in enumerate(ordinary["per_node"]["node"]):
            total = (
                ordinary["per_node"]["live"][index]
                + ordinary["per_node"]["overheard"][index]
                + ordinary["per_node"]["requested"][index]
            )
            self.assertEqual(ordinary["per_node"]["held"][index], total)

    def test_no_absence_is_recorded_and_d19_carries_the_live_mean(self):
        self.assertFalse(self.result.get("no_absence"))
        self.assertTrue(small(no_absence=True).get("no_absence"))
        self.assertIsNotNone(self.result["d19"].get("live_text_mean"))

    def test_a_default_run_records_no_damage_to_its_warm_start(self):
        self.assertEqual(self.result["preload_drop"], 0.0)
        self.assertEqual(self.result["preload_dropped"], {})

    def test_the_load_share_has_a_run_and_a_busiest_hour(self):
        share = self.card["sfpp_share"]
        self.assertAlmostEqual(
            share["run"]["sfpp_airtime_s"],
            sum(self.card["airtime"]["per_node"]["sfpp_s"]),
            delta=0.5,
        )
        self.assertIn("busiest_hour", share)
        self.assertEqual(len(share["hours"]), self.result["hours"])
        self.assertEqual(
            self.card["transmissions"]["duplicate_serves"],
            self.result["duplicate_serves"],
        )

    def test_each_transmission_is_counted_once_and_the_text_frames_add_up(self):
        transfers = self.card["transmissions"]
        self.assertEqual(
            transfers["useful"] + transfers["redundant"] + transfers["relay"] + transfers["no_text"],
            transfers["total"],
        )
        self.assertEqual(transfers["text_frames"], transfers["total"] - transfers["no_text"])
        kind_total = sum(row["frames"] for row in transfers["by_kind"].values())
        self.assertEqual(kind_total, transfers["total"])
        self.assertLessEqual(transfers["copies_after_first"]["n"], transfers["texts_delivered"])

    def test_the_overhearing_bonus_is_in_distinct_texts_not_node_texts(self):
        bonus = self.card["overhearing_bonus"]
        ordinary = self.card["ordinary_coverage"]
        self.assertEqual(bonus["unit"], "distinct-texts")
        self.assertLessEqual(bonus["texts_reached"], self.card["scored_texts"])
        self.assertLessEqual(bonus["texts_reached"], ordinary["texts_by_path"]["overheard"] + ordinary["texts_by_path"]["requested"])
        if bonus["lag_s"]:
            self.assertGreaterEqual(bonus["lag_s"]["min"], 0.0)
        node_texts = ordinary["per_node"]["node_texts"]
        self.assertEqual(node_texts["unit"], "node-texts")
        self.assertEqual(node_texts["overheard"], ordinary["texts_by_path"]["overheard"])

    def test_the_paired_off_run_spends_no_sfpp_airtime_and_files_nothing_overheard(self):
        on = small()
        off = small(extra=["--baseline"], roles=on["roles"])
        self.assertEqual(off["scorecard"]["transmissions"]["total"], 0)
        self.assertEqual(off["scorecard"]["overhearing_bonus"]["texts_reached"], 0)

    def test_the_first_held_file_lists_the_same_holdings(self):
        previous = bench._FIRST_HELD_OUT
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "held.json.gz")
            bench._FIRST_HELD_OUT = path
            try:
                result = small()
            finally:
                bench._FIRST_HELD_OUT = previous
            with gzip.open(path, "rt", encoding="utf-8") as handle:
                data = json.load(handle)
        self.assertEqual(len(data["texts"]), result["scorecard"]["scored_texts"])
        archive = str(result["roles"]["writer"])
        self.assertEqual(data["nodes"][archive]["path"], "O" * 5)
        for rows in data["nodes"].values():
            self.assertEqual(len(rows["text"]), len(rows["t_s"]))
            self.assertEqual(len(rows["text"]), len(rows["path"]))


class WithTheProtocolOff(unittest.TestCase):
    def test_the_sited_nodes_are_scored_as_archives_that_only_hear_the_air(self):
        on = small()
        off = small(extra=["--baseline"], roles=on["roles"])
        cover = off["scorecard"]["archive_coverage"]
        self.assertFalse(cover["protocol_running"])
        self.assertEqual(sorted(int(a) for a in cover["archives"]), sorted(on["roles"]["archives"]))
        for row in cover["archives"].values():
            self.assertEqual(row["held_texts"], row["live_texts"] + row["own_texts"] * 0)
        self.assertEqual(off["scorecard"]["session_catchup"], [])
        self.assertEqual(sum(off["scorecard"]["airtime"]["per_node"]["sfpp_s"]), 0.0)


class DefaultsDoNotMoveAResult(unittest.TestCase):
    def test_the_same_run_gives_the_same_section(self):
        a = small(seed=4)
        b = small(seed=4)
        self.assertEqual(a["scorecard"], b["scorecard"])

    def test_recording_does_not_change_what_a_run_computes(self):
        from unittest import mock

        from . import campaign

        recorded = small(seed=4)
        with mock.patch.object(campaign.Campaign, "_note_held", lambda *a, **k: None), mock.patch.object(
            SC, "register_return", lambda *a, **k: None
        ):
            silent = small(seed=4)
        for key in ("catchup_s", "sr_bytes", "sfpp", "bystander_pickups", "d19", "archive_channels"):
            self.assertEqual(recorded[key], silent[key])


class ControlRuns(unittest.TestCase):
    def test_no_absence_leaves_everyone_on_the_air(self):
        result = small(no_absence=True)
        card = result["scorecard"]
        self.assertEqual(result["roles"]["targets"], [])
        self.assertIsNone(result["catchup_s"])
        self.assertEqual(card["session_catchup"], [])
        self.assertNotIn("phases", card["airtime"])
        self.assertEqual(card["mesh_counters"]["nodes_taken_down"], 0)
        for row in card["archive_coverage"]["archives"].values():
            self.assertEqual(row["offline_s"], 0.0)

    def test_the_absence_is_what_the_control_does_not_spend(self):
        away = sum(small()["scorecard"]["airtime"]["per_node"]["sfpp_s"])
        none = sum(small(no_absence=True)["scorecard"]["airtime"]["per_node"]["sfpp_s"])
        self.assertGreater(away, none)

    def test_the_command_refuses_no_absence_where_it_means_nothing(self):
        for scenario in ("T6", "T16", "T17"):
            with self.assertRaises(SystemExit):
                bench.main(["--scenario", scenario, "--no-absence", "--allow-dirty"])

    def test_the_command_turns_no_absence_into_no_power_cycles_for_t7(self):
        import contextlib
        import io

        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "t7.json")
            with contextlib.redirect_stdout(io.StringIO()):
                bench.main(
                    ["--scenario", "T7", "--arm", "enum", "--hours", "0.3", "--no-absence",
                     "--allow-dirty", "--out", out]
                )
            with open(out, encoding="utf-8") as handle:
                result = json.load(handle)
        self.assertEqual(result["scorecard"]["mesh_counters"]["nodes_taken_down"], 0)
        self.assertIsNone(result["m13_catchup_s_p50"])


class ReplayControls(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from pathlib import Path

        from .test_bench import RealTopologyReplay

        cls._tmp = tempfile.TemporaryDirectory()
        cls.topology, cls.schedule = RealTopologyReplay()._fixture(Path(cls._tmp.name))

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def cell(self, **kwargs):
        common = dict(
            arm="enum",
            preset="NARROW_SLOW",
            seed=1,
            hours=0.02,
            topology_file=str(self.topology),
            replay_texts=str(self.schedule),
            region="EU_N_868",
            away_archive=0,
            away_h="0.005,0.012",
        )
        common.update(kwargs)
        return bench.scenario_t2(**common)

    def test_the_off_run_takes_the_same_node_away_for_the_same_hours(self):
        on = self.cell()
        off = self.cell(extra=["--baseline"], roles=on["roles"])
        a = on["scorecard"]["archive_coverage"]["archives"]
        b = off["scorecard"]["archive_coverage"]["archives"]
        self.assertEqual(sorted(a), sorted(b))
        self.assertGreater(a["0"]["offline_s"], 0.0)
        self.assertEqual(a["0"]["offline_s"], b["0"]["offline_s"])
        self.assertFalse(off["scorecard"]["archive_coverage"]["protocol_running"])
        self.assertEqual(off["scorecard"]["session_catchup"], [])
        self.assertEqual(sum(off["scorecard"]["airtime"]["per_node"]["sfpp_s"]), 0.0)

    def test_no_absence_ignores_the_away_window(self):
        result = self.cell(no_absence=True)
        self.assertIsNone(result["replay"]["away_archive"])
        for row in result["scorecard"]["archive_coverage"]["archives"].values():
            self.assertEqual(row["offline_s"], 0.0)

    def test_a_result_names_its_inputs_by_content(self):
        import hashlib

        result = self.cell()
        for key, path in (("topology_file", self.topology), ("replay_texts", self.schedule)):
            digest = hashlib.sha256(path.read_bytes()).hexdigest()[:16]
            self.assertEqual(result["inputs"][key]["sha256"], digest)
            self.assertEqual(result["inputs"][key]["bytes"], path.stat().st_size)
        self.assertNotIn("inputs", small())


class PairedStatistics(unittest.TestCase):
    def test_the_interval_is_a_two_sided_t_interval_over_the_values(self):
        out = SC._interval([1, 2, 3])
        self.assertEqual((out["n"], out["mean"], out["sd"]), (3, 2.0, 1.0))
        self.assertAlmostEqual(out["lo"], 2.0 - 4.303 / 3 ** 0.5, places=4)
        self.assertAlmostEqual(out["hi"], 2.0 + 4.303 / 3 ** 0.5, places=4)
        self.assertIsNone(SC._interval([]))
        self.assertEqual(SC._interval([5])["mean"], 5.0)
        self.assertIsNone(SC._interval([5])["lo"])

    def test_m1_is_the_per_node_share_on_minus_off_online_half_the_run(self):
        on = {
            "scorecard": {
                "ordinary_coverage": {
                    "texts": 10,
                    "duration_s": 100.0,
                    "per_node": {
                        "node": [1, 2, 3, 4, 5, 6],
                        "held": [8, 8, 8, 8, 8, 10],
                        "offline_s": [0, 0, 0, 0, 0, 60],
                    },
                }
            }
        }
        off = {
            "scorecard": {
                "ordinary_coverage": {
                    "texts": 10,
                    "duration_s": 100.0,
                    "per_node": {
                        "node": [1, 2, 3, 4, 5, 6],
                        "held": [10, 9, 8, 7, 6, 0],
                        "offline_s": [0, 0, 0, 0, 0, 0],
                    },
                }
            }
        }
        out = SC._m1_seed(on, off)
        # Node 6 is offline for 60 s of 100, so it is left out; the five diffs are -0.2..0.2.
        self.assertEqual(out["nodes"], 5)
        self.assertEqual(out["mean"], 0.0)
        self.assertEqual((out["p10"], out["p50"], out["p90"]), (-0.2, 0.0, 0.1))
        self.assertEqual(out["share_no_gain"], 0.6)
        self.assertEqual((out["min"], out["max"]), (-0.2, 0.2))

    def test_m1_over_the_possible_set_is_the_on_minus_off_of_its_own_denominators(self):
        def card(possible, held_possible, offline=(0, 0)):
            return {
                "scorecard": {
                    "ordinary_coverage": {
                        "duration_s": 100.0,
                        "per_node": {
                            "node": [1, 2],
                            "possible": list(possible),
                            "held_possible": list(held_possible),
                            "offline_s": list(offline),
                        },
                    }
                }
            }

        on = card((10, 5), (8, 2))
        off = card((10, 4), (6, 4))
        out = SC._m1_possible_seed(on, off)
        # Node 1: 0.8 - 0.6 = 0.2. Node 2: 0.4 - 1.0 = -0.6.
        self.assertEqual(out["nodes"], 2)
        self.assertEqual((out["p10"], out["p50"], out["p90"]), (-0.6, -0.2, -0.6))
        self.assertEqual(out["mean"], -0.2)
        self.assertEqual(out["share_no_gain"], 0.5)
        # A node away for half the run in either run is left out.
        self.assertEqual(SC._m1_possible_seed(on, card((10, 5), (6, 2), (0, 80)))["nodes"], 1)

    def test_m1_possible_needs_both_runs_to_carry_the_possible_set(self):
        on = {"scorecard": {"ordinary_coverage": {"per_node": {"node": [1], "held": [1]}}}}
        off = {"scorecard": {"ordinary_coverage": {"per_node": {"node": [1], "held": [1]}}}}
        self.assertIsNone(SC._m1_possible_seed(on, off))

    def test_the_paired_summary_reports_both_m1_cuts(self):
        def result(held, possible, held_possible):
            return {
                "scorecard": {
                    "ordinary_coverage": {
                        "texts": 10,
                        "duration_s": 100.0,
                        "per_node": {
                            "node": [1],
                            "held": [held],
                            "possible": [possible],
                            "held_possible": [held_possible],
                            "offline_s": [0],
                        },
                    }
                }
            }

        on = result(8, 10, 8)
        off = result(5, 10, 5)
        key = ("world", "enum", "dm")
        summary = SC.paired_summary(
            {key: {"on": [{"result": on, "path": "on.json"}],
                   "offs": {None: {"result": off, "path": "off.json"}},
                   "noabs": {}}}
        )
        row = next(iter(summary.values()))
        self.assertEqual(row["m1"]["mean"]["mean"], 0.3)
        self.assertEqual(row["m1_possible"]["mean"]["mean"], 0.3)
        self.assertEqual(row["m1_possible"]["per_seed"][0]["nodes"], 1)

    def test_the_off_control_is_shared_across_arms_and_the_no_absence_is_per_arm(self):
        rows = {
            "on-dm.json": fake_result(transport="dm", held=[8, 8, 8, 8, 8, 10]),
            "on-bc.json": fake_result(transport="broadcast", held=[9, 9, 9, 9, 9, 10]),
            "control-off.json": fake_result(baseline=True, held=[10, 9, 8, 7, 6, 0]),
            "on-dm-noabs.json": fake_result(
                transport="dm", no_absence=True, sfpp=[5.0, 5.0]
            ),
        }
        with tempfile.TemporaryDirectory() as tmp:
            for name, result in rows.items():
                with open(os.path.join(tmp, name), "w", encoding="utf-8") as handle:
                    json.dump(result, handle)
            groups = SC.paired_groups(tmp)
        self.assertEqual(len(groups), 2)
        offs = [group["offs"][1]["path"] for group in groups.values()]
        self.assertEqual(len(set(offs)), 1)
        for (_world, _arm, transport), group in groups.items():
            self.assertEqual(group["offs"][1]["path"], offs[0])
            if transport == "dm":
                self.assertIsNotNone(group["noabs"][1])
            else:
                self.assertIsNone(group["noabs"][1])

    def test_the_paired_summary_reports_m1_m3_and_m4_with_a_worst_seed(self):
        on = fake_result(transport="dm", held=[8, 8, 8, 8, 8, 10], sfpp=[10.0, 10.0])
        off = fake_result(baseline=True, held=[10, 9, 8, 7, 6, 0])
        noabs = fake_result(no_absence=True, transport="dm", sfpp=[5.0, 5.0])
        key = (SC.group_identity(on), "enum", "dm")
        summary = SC.paired_summary(
            {
                key: {
                    "on": [{"result": on, "path": "on.json"}],
                    "offs": {1: {"result": off, "path": "off.json"}},
                    "noabs": {1: {"result": noabs, "path": "noabs.json"}},
                }
            }
        )
        row = next(iter(summary.values()))
        self.assertEqual(row["seeds"], 1)
        self.assertEqual(row["m1"]["mean"]["mean"], 0.0)
        self.assertEqual(row["m1"]["mean"]["worst_seed"], {"seed": 1, "value": 0.0})
        self.assertEqual(row["m3_session"]["value"]["mean"], 10.0)
        self.assertEqual(row["m3_session"]["value"]["worst_seed"], {"seed": 1, "value": 10.0})
        self.assertEqual(row["m4_collateral"]["live_text_p10"]["value"]["mean"], 0.1)
        self.assertEqual(row["m4_collateral"]["live_text_mean"]["value"]["mean"], 0.05)
        self.assertEqual(
            row["m4_collateral"]["busiest_node_channel_util_p90"]["value"]["mean"], 5.0
        )

    def test_two_seeds_of_one_world_pool_into_one_group_with_a_control_each(self):
        on1 = fake_result(seed=1, held=[8, 8, 8, 8, 8, 10], sfpp=[10.0])
        on2 = fake_result(seed=2, held=[6, 6, 6, 6, 6, 10], sfpp=[12.0])
        off1 = fake_result(seed=1, baseline=True, held=[10, 9, 8, 7, 6, 0])
        off2 = fake_result(seed=2, baseline=True, held=[10, 9, 8, 7, 6, 0])
        noabs1 = fake_result(seed=1, no_absence=True, sfpp=[5.0])
        noabs2 = fake_result(seed=2, no_absence=True, sfpp=[5.0])
        shared = (SC.group_identity(on1), "enum", "dm")
        groups = {
            shared: {
                "on": [
                    {"result": on1, "path": "on1.json"},
                    {"result": on2, "path": "on2.json"},
                ],
                "offs": {1: {"result": off1, "path": "off1.json"}, 2: {"result": off2, "path": "off2.json"}},
                "noabs": {
                    1: {"result": noabs1, "path": "noabs1.json"},
                    2: {"result": noabs2, "path": "noabs2.json"},
                },
            }
        }
        summary = SC.paired_summary(groups)
        row = next(iter(summary.values()))
        self.assertEqual(row["seeds"], 2)
        self.assertEqual(row["m1"]["mean"]["n"], 2)
        self.assertIsNotNone(row["m1"]["mean"]["lo"])
        self.assertEqual(sorted(row["off"]), ["off1.json", "off2.json"])
        self.assertEqual(sorted(row["noabs"]), ["noabs1.json", "noabs2.json"])
        # Seed 1: on 10 - noabs 5; seed 2: on 12 - noabs 5. Pooled 6.0.
        self.assertEqual(row["m3_session"]["value"]["mean"], 6.0)


def fake_result(
    seed=1,
    transport="dm",
    baseline=False,
    no_absence=False,
    held=(8, 8, 8, 8, 8, 10),
    sfpp=(10.0, 10.0),
):
    """A result just rich enough for the paired reader, with a known hand-computed answer."""
    return {
        "sim_version": "test",
        "scenario": "T2",
        "preset": "NARROW_SLOW",
        "seed": seed,
        "region": "EU_N_868",
        "hours": 24.0,
        "n": 10,
        "behind": 0 if no_absence else 1,
        "preload_buckets": 8,
        "baseline": baseline,
        "no_absence": no_absence,
        "arm": "enum",
        "provide_transport": transport,
        "inputs": {
            "topology_file": {"path": "/data/topology.json", "sha256": "abc", "bytes": 1},
            "replay_texts": {"path": "/data/replay.csv", "sha256": "def", "bytes": 1},
        },
        "replay": {
            "away_archive": None if no_absence else 0,
            "away_h": None if no_absence else [6, 12],
        },
        "roles": {
            "archives": [0],
            "targets": [] if no_absence else [0],
            "absent": [] if no_absence else [0],
        },
        "scorecard": {
            "ordinary_coverage": {
                "texts": 10,
                "duration_s": 100.0,
                "per_node": {
                    "node": [1, 2, 3, 4, 5, 6],
                    "held": list(held),
                    "offline_s": [0, 0, 0, 0, 0, 60],
                },
            },
            "airtime": {"per_node": {"sfpp_s": list(sfpp)}},
        },
        "d19": {
            "live_text_p10": 0.8 if not baseline else 0.7,
            "live_text_mean": 0.9 if not baseline else 0.85,
            "busiest_node_channel_util_p90": 30.0 if not baseline else 25.0,
        },
    }


class OverhearSelection(unittest.TestCase):
    def test_the_share_is_exact_and_drawn_from_its_own_stream(self):
        from .campaign import overhear_selection

        ordinary = list(range(1, 11))
        self.assertEqual(len(overhear_selection(7, ordinary, 0.5)), 5)
        self.assertEqual(overhear_selection(7, ordinary, 0.0), set())
        self.assertEqual(overhear_selection(7, ordinary, 1.0), set(ordinary))
        self.assertEqual(
            overhear_selection(7, ordinary, 0.5), overhear_selection(7, ordinary, 0.5)
        )


def t17(**kwargs):
    common = dict(arm="enum", preset="SHORT_FAST", n=5, seed=2, hours=2, spacing_s=30.0)
    common.update(kwargs)
    return bench.scenario_t17(**common)


class TransportArms(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.default = t17()
        cls.dm = t17(extra=["--provide-transport", "dm"])
        cls.addressed = t17(extra=["--provide-transport", "addressed"])
        cls.broadcast = t17(extra=["--provide-transport", "broadcast"])
        cls.quiet = t17(extra=["--provide-transport", "addressed", "--overhear-fraction", "0"])

    def overheard(self, result):
        return result["scorecard"]["ordinary_coverage"]["texts_by_path"]["overheard"]

    def test_dm_files_nothing_overheard_and_is_the_counterfactual_label(self):
        self.assertEqual(self.dm["provide_transport"], "dm")
        self.assertEqual(self.overheard(self.dm), 0)
        self.assertEqual(self.dm["overhear_fraction"], 1.0)

    def test_addressed_and_broadcast_let_ordinary_nodes_file_what_they_overhear(self):
        self.assertEqual(self.addressed["provide_transport"], "addressed")
        self.assertEqual(self.broadcast["provide_transport"], "broadcast")
        self.assertGreater(self.overheard(self.addressed), 0)
        self.assertGreater(self.overheard(self.broadcast), 0)

    def test_the_overhear_fraction_zero_still_lets_archives_file(self):
        self.assertEqual(self.quiet["overhear_fraction"], 0.0)
        self.assertEqual(self.overheard(self.quiet), 0)
        ordinary = self.quiet["scorecard"]["ordinary_coverage"]
        self.assertEqual(ordinary["nodes_running_overhear_logic"], 0)
        self.assertIsNone(ordinary["held_share_online_half_filing"])
        self.assertIsNotNone(ordinary["held_share_online_half_not_filing"])
        # The away archive still catches up from frames addressed to it.
        follower = str(self.quiet["roles"]["follower"])
        self.assertGreater(
            self.quiet["scorecard"]["archive_coverage"]["archives"][follower]["held_share"],
            0.0,
        )

    def test_a_run_without_the_option_is_dm_at_fraction_one(self):
        self.assertEqual(self.default["provide_transport"], "dm")
        self.assertEqual(self.default["overhear_fraction"], 1.0)


class PairedOnARealRun(unittest.TestCase):
    def test_an_on_and_off_pair_land_in_one_world_and_report_m1_and_m4(self):
        on = small()
        off = small(extra=["--baseline"], roles=on["roles"])
        with tempfile.TemporaryDirectory() as tmp:
            for name, result in (("on.json", on), ("off.json", off)):
                with open(os.path.join(tmp, name), "w", encoding="utf-8") as handle:
                    json.dump(result, handle)
            groups = SC.paired_groups(tmp)
            summary = SC.paired_summary(groups)
            import contextlib
            import io

            captured = io.StringIO()
            with contextlib.redirect_stdout(captured):
                SC.main(["paired", tmp])
        self.assertIn("M1 per-node coverage", captured.getvalue())
        self.assertIn("M4 live_text_p10", captured.getvalue())
        self.assertEqual(len(groups), 1)
        group = next(iter(groups.values()))
        self.assertTrue(group["offs"])
        self.assertIsNotNone(group["offs"][on["seed"]])
        self.assertIsNone(group["noabs"][on["seed"]])
        row = next(iter(summary.values()))
        self.assertTrue(row["m1"]["per_seed"])
        self.assertIsNone(row["m3_session"]["value"].get("mean"))
        self.assertIn("live_text_p10", row["m4_collateral"])
        self.assertIsNotNone(row["m4_collateral"]["live_text_p10"]["value"].get("mean"))


if __name__ == "__main__":
    unittest.main()
