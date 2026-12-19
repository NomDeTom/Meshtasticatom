"""The campaign runner: spec parsing, resume, the identical-arms check, the rule and the manifest."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from . import campaign_runner as CR
from . import reference_world as RW
from . import setup as S

ROOT = Path(__file__).resolve().parents[1]


def _spec(**extra):
    spec = {
        "name": "test",
        "tool": "bench",
        "base": ["--scenario", "T2", "--arm", "enum"],
        "arms": {"a": [], "b": ["--reply-hop-limit", "request-plus-1"]},
        "cells": {"standard": [], "damaged": ["--preload-drop", "0.25"]},
        "seeds": [1, 2],
        "paired": True,
        "world": "none",
    }
    spec.update(extra)
    if spec.get("tool") == "campaign" and "paired" not in extra:
        spec["paired"] = False  # a campaign spec cannot carry a bench --roles-from control
    return CR.normalize(spec)


def _row(**extra):
    row = {
        "sim_version": "test",
        "scenario": "T2",
        "cell": "standard",
        "sfpp": {"item_requests": 2},
        "scorecard": {"airtime": {"per_node": {"sfpp_s": [1.0, 2.0]}}},
        "traffic": {"channel_utilisation": 0.2, "lost_to_collision": 3, "rebroadcasts": 10},
        "baseline": {"text_on_air_mean": 0.5},
        "d19": {"busiest_node_channel_util_p90": 40.0},
    }
    row.update(extra)
    return row


class Specs(unittest.TestCase):
    def test_the_advert_cadence_spec_names_the_observed_v4_world_and_the_mvp(self):
        spec = CR.normalize(CR.load_spec(ROOT / "sfpp" / "campaigns" / "advert-cadence.json"))
        self.assertEqual(spec["tool"], "bench")
        self.assertIn("--mvp", spec["base"])
        self.assertIn("--capture-collision", spec["base"])
        self.assertIn("--track-detection", spec["base"])
        self.assertIn(
            "sfpp/worlds/uk-mesh-region-observed-anon/uk-mesh-region-observed-anon-topology.json", spec["base"]
        )
        self.assertIn(
            "sfpp/worlds/uk-mesh-region-observed-anon/uk-mesh-region-observed-anon-schedule.csv", spec["base"]
        )
        self.assertFalse(any(str(item).startswith("/home/") for item in spec["base"]))
        self.assertEqual(sorted(spec["arms"]), ["fixed", "no-sfpp", "scaled"])
        self.assertEqual(spec["rule"]["baseline"], "fixed")
        self.assertEqual(spec["rule"]["default"], "fixed")

    def test_the_content_classes_spec_advertises_its_class_and_requires_the_guards(self):
        spec = CR.normalize(
            CR.load_spec(ROOT / "sfpp" / "campaigns" / "content-classes.json")
        )
        for arm in ("text-position", "text-telemetry", "text-nodeinfo", "text-all"):
            self.assertIn("--advertise-class", spec["arms"][arm])
        for step in spec["rule"]["decisions"]:
            self.assertTrue(
                {"m13_tau90_s", "m18_airtime_share"}
                <= set(step.get("require") or [])
            )

    def test_the_request_advert_spec_has_the_two_arms_and_guarded_rule(self):
        spec = CR.normalize(
            CR.load_spec(ROOT / "sfpp" / "campaigns" / "request-advert.json")
        )
        self.assertEqual(sorted(spec["arms"]), ["both", "listing", "no-sfpp", "reply-seq", "request-advert"])
        self.assertEqual(spec["seeds"], list(range(1, 11)))
        self.assertIn("--capture-collision", spec["base"])
        self.assertEqual(list(spec["cells"])[0], "wiring")
        for step in spec["rule"]["decisions"]:
            self.assertTrue(
                {"m13_tau90_s", "m18_airtime_share"}
                <= set(step["when"])
            )
        first = spec["rule"]["decisions"][0]["when"]
        self.assertIn("request_advert_serves", first)
        self.assertIn("request_advert_frames", first)
        self.assertNotIn("range_replies", first)

    def test_the_retry_jitter_spec_takes_an_archive_away_so_m13_exists(self):
        spec = CR.normalize(CR.load_spec(ROOT / "sfpp" / "campaigns" / "retry-jitter.json"))
        self.assertIn("--away-archive", spec["base"])
        self.assertIn("--away-h", spec["base"])
        self.assertIn("sfpp/worlds/uk-mesh-region-observed-anon/uk-mesh-region-observed-anon-topology.json", spec["base"])
        self.assertIn("sfpp/worlds/uk-mesh-region-observed-anon/uk-mesh-region-observed-anon-schedule.csv", spec["base"])
        self.assertFalse(any(str(item).startswith("/home/") for item in spec["base"]))

    def test_the_retry_jitter_spec_does_not_take_its_replay_senders_offline(self):
        spec = CR.normalize(CR.load_spec(ROOT / "sfpp" / "campaigns" / "retry-jitter.json"))
        # The cells are 6 h. --client-outage-hours 6 draws each client's first outage over 0..12 h
        # and clips it to the run, so with --client-fraction 1.0 every non-archive node is down from
        # t=0. The replay senders are those nodes, so almost nothing is composed. Client serving
        # belongs to a serving campaign, not this one.
        self.assertNotIn("--client-requests-per-hour", spec["base"])
        self.assertNotIn("--client-outage-hours", spec["base"])

    def test_the_retry_jitter_damaged_cell_stays_within_the_whole_window_capacity(self):
        spec = CR.normalize(CR.load_spec(ROOT / "sfpp" / "campaigns" / "retry-jitter.json"))
        cell = spec["cells"]["damaged"]
        fraction = float(cell[cell.index("--preload-drop") + 1])
        # The whole-window advert decodes a set difference, not just a count gap. Independent
        # per-archive holes at F leave about 2F(1-F) of the preload different, and a 25% start
        # (~96 of 256) is past the 32..48 sketch capacity, so every advert fell back and the
        # range reply was dropped as over-capacity: the returning archive repaired nothing and
        # M13 was censored. 5% keeps the difference decodable (~26) and the cell repairable.
        self.assertLessEqual(fraction, 0.05)

    def test_the_retry_jitter_rule_requires_collisions_to_fall(self):
        rule = CR.normalize(
            CR.load_spec(ROOT / "sfpp" / "campaigns" / "retry-jitter.json")
        )["rule"]
        means = {
            "busy": {
                "off": {
                    "m13_tau90_s": 100.0,
                    "m16_p90_s": 100.0,
                    "m18_airtime_share": 0.40,
                    "retry_jitter_draws": 0,
                    "collisions": 1000,
                },
                "on": {
                    "m13_tau90_s": 90.0,
                    "m16_p90_s": 90.0,
                    "m18_airtime_share": 0.40,
                    "retry_jitter_draws": 10,
                    "collisions": 900,
                },
            }
        }
        self.assertEqual(CR.apply_rule(rule, means)[0]["decision"], "on")
        means["busy"]["on"]["collisions"] = 1100
        self.assertEqual(CR.apply_rule(rule, means)[0]["decision"], "off")

    def test_the_switch_sensitivity_spec_has_one_arm_per_named_switch(self):
        spec = CR.normalize(
            CR.load_spec(ROOT / "sfpp" / "campaigns" / "switch-sensitivity.json")
        )
        named = {switch.option.lstrip("-") for switch in S.SWITCHES}
        self.assertEqual(set(spec["arms"]) - {"baseline", "no-sfpp"}, named)
        self.assertEqual(
            sorted(spec["cells"]),
            ["capture", "features", "generated", "generated-scenario", "mesh", "mvp"],
        )
        self.assertIn("--mvp", spec["cells"]["mvp"])
        self.assertIn("--capture-collision", spec["cells"]["capture"])
        self.assertIn("--topology-file", spec["cells"]["mesh"])
        self.assertNotIn("--topology-file", spec["cells"]["generated"])
        self.assertIn("--dcr", spec["cells"]["features"])

    def test_json_and_yaml_parse_to_the_same_spec(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = _spec()
            json_path = Path(tmp) / "spec.json"
            yaml_path = Path(tmp) / "spec.yaml"
            json_path.write_text(json.dumps(data), encoding="utf-8")
            yaml_path.write_text(
                "name: test\n"
                "tool: bench\n"
                "base: ['--scenario', T2]\n"
                "arms: {a: [], b: ['--reply-hop-limit', request-plus-1]}\n"
                "cells: {standard: []}\n"
                "seeds: 1-2\n"
                "paired: true\n"
                "world: none\n",
                encoding="utf-8",
            )
            left = CR.normalize(CR.load_spec(json_path))
            right = CR.normalize(CR.load_spec(yaml_path))
            self.assertEqual(left["arms"], right["arms"])
            self.assertEqual(left["seeds"], right["seeds"])

    def test_seeds_expand_ranges_and_lists(self):
        self.assertEqual(CR.expand_seeds("1-3"), [1, 2, 3])
        self.assertEqual(CR.expand_seeds([1, "4-5"]), [1, 4, 5])
        self.assertEqual(CR.expand_seeds("7 11,13"), [7, 11, 13])

    def test_arguments_accept_a_string_or_a_list(self):
        self.assertEqual(CR.args_of("--n 5 --x 'a b'"), ["--n", "5", "--x", "a b"])
        self.assertEqual(CR.args_of(["--n", 5]), ["--n", "5"])

    def test_a_missing_tool_is_refused(self):
        with self.assertRaises(CR.SpecError):
            CR.normalize({"tool": "nope", "arms": {"a": []}, "cells": {"c": []}})

    def test_an_empty_arm_or_cell_set_is_refused(self):
        with self.assertRaises(CR.SpecError):
            CR.normalize({"arms": {}, "cells": {"c": []}})
        with self.assertRaises(CR.SpecError):
            CR.normalize({"arms": {"a": []}, "cells": {}})


class Dispatch(unittest.TestCase):
    def test_options_before_a_spec_reach_the_campaign_runner(self):
        from . import runner

        calls = []

        def fake(argv):
            calls.append(argv)
            return 0

        with mock.patch.object(CR, "run_main", fake):
            self.assertEqual(runner.main(["--plan"]), 0)
            self.assertEqual(runner.main(["run", "spec.json"]), 0)
        self.assertEqual(calls, [["--plan"], ["spec.json"]])


class BenchSwitch(unittest.TestCase):
    def test_bench_accepts_the_reply_hop_limit_switch(self):
        result = subprocess.run(
            [sys.executable, "-m", "sfpp.bench", "--help"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--reply-hop-limit", result.stdout)


class Planning(unittest.TestCase):
    def test_every_arm_cell_seed_is_planned_and_paired_adds_one_off(self):
        spec = _spec()
        out = Path("/tmp/out")
        jobs = CR.plan(spec, out, "c" * 40, ["--topology-file", "/w.json"])
        self.assertEqual(sum(1 for job in jobs if job["kind"] == "on"), 2 * 2 * 2)
        self.assertEqual(sum(1 for job in jobs if job["kind"] == "off"), 2 * 2)
        off = next(job for job in jobs if job["kind"] == "off")
        self.assertEqual(off["path"].name, "standard__s01__off.json")
        self.assertTrue(off["path"].parent.name == "off")
        self.assertIn("--baseline", off["args"])
        self.assertIn("--topology-file", off["args"])

    def test_an_arm_that_changes_protocol_gets_its_own_off_control(self):
        spec = _spec(arms={"sketch": ["--arm", "sketch"], "enum": ["--arm", "enum"]})
        jobs = CR.plan(spec, Path("/tmp/out"), "c" * 40, [])
        offs = [job for job in jobs if job["kind"] == "off"]
        self.assertEqual(len(offs), 2 * 2 * 2)
        self.assertTrue(all(job["path"].parent.name in ("sketch", "enum") for job in offs))

    def test_no_absence_controls_are_planned_per_arm(self):
        spec = _spec(no_absence=True)
        jobs = CR.plan(spec, Path("/tmp/out"), "c" * 40, [])
        self.assertEqual(sum(1 for job in jobs if job["kind"] == "noabs"), 2 * 2 * 2)

    def test_a_campaign_command_has_no_bench_scenario_requirement(self):
        spec = _spec(tool="campaign", base=["--hours", "1"], paired=False)
        out = Path("/tmp/out")
        job = CR.plan(spec, out, "c" * 40, [])[0]
        command = CR.command_for(spec, Path("/snap"), "python", job)
        self.assertIn("sfpp.campaign", command)
        self.assertIn("--no-charts", command)


class Resume(unittest.TestCase):
    def test_a_finished_output_is_not_pending_again(self):
        with tempfile.TemporaryDirectory() as tmp:
            spec = _spec(paired=False, tool="campaign", base=["--hours", "1"])
            out = Path(tmp)
            jobs = CR.plan(spec, out, "c" * 40, [])
            first = jobs[0]
            first["path"].parent.mkdir(parents=True, exist_ok=True)
            first["path"].write_text(
                json.dumps(_row(world={"name": "x"}, mesh={"nodes": 1})), encoding="utf-8"
            )
            left = CR.pending(spec, jobs)
            self.assertNotIn(first, left)
            self.assertEqual(len(left), len(jobs) - 1)

    def test_an_invalid_output_is_pending_again(self):
        with tempfile.TemporaryDirectory() as tmp:
            spec = _spec(paired=False)
            out = Path(tmp)
            jobs = CR.plan(spec, out, "c" * 40, [])
            first = jobs[0]
            first["path"].parent.mkdir(parents=True, exist_ok=True)
            first["path"].write_text(json.dumps(_row(invalid=True, invalid_reason="moved")), encoding="utf-8")
            self.assertIn(first, CR.pending(spec, jobs))


class IdenticalArms(unittest.TestCase):
    def test_two_arms_with_the_same_outcome_are_flagged(self):
        results = {"fixed": _row(), "plus-one": _row(arm="plus-one")}
        self.assertEqual(CR.identical_arms(results), [["fixed", "plus-one"]])

    def test_a_wired_arm_is_not_flagged(self):
        results = {
            "fixed": _row(),
            "plus-one": _row(sfpp={"item_requests": 5}),
        }
        self.assertEqual(CR.identical_arms(results), [])


class Metrics(unittest.TestCase):
    def test_detection_latency_is_a_named_metric(self):
        """A cadence rule must be able to bound the latency a quieter advert spends."""
        result = _row(
            detection_latency={"pairs": 41, "p50_s": 120.0, "p90_s": 900.0, "mean_s": 180.0},
            scorecard={
                "airtime": {
                    "per_node": {"sfpp_s": [1.0, 2.0]},
                    "by_kind_s": {"sr:advert": 312.5, "sr:item_frame": 9000.0},
                }
            },
        )
        metrics = CR.metrics_of(result)
        self.assertEqual(metrics["detection_pairs"], 41)
        self.assertEqual(metrics["detection_p50_s"], 120.0)
        self.assertEqual(metrics["detection_p90_s"], 900.0)
        self.assertEqual(metrics["advert_airtime_s"], 312.5)

    def test_node_utilisation_percentiles_and_the_busiest_identity(self):
        row = _row(
            traffic={
                "channel_utilisation": 0.2,
                "lost_to_collision": 3,
                "rebroadcasts": 10,
                "node_channel_util_percent": {
                    "min": 1.0, "p10": 2.0, "median": 6.6, "mean": 8.0, "p90": 12.8, "max": 37.5
                },
            },
            d19={
                "busiest_node_channel_util_p90": 37.5,
                "busiest_node_index": 7,
                "busiest_node_degree": 9,
                "busiest_node_role": "ROUTER",
            },
        )
        metrics = CR.metrics_of(row)
        self.assertEqual(metrics["node_util_p50"], 6.6)
        self.assertEqual(metrics["node_util_p90"], 12.8)
        self.assertEqual(metrics["busiest_node_index"], 7)
        self.assertEqual(metrics["busiest_node_degree"], 9)
        self.assertEqual(metrics["busiest_node_role"], "ROUTER")

    def test_campaign_sfpp_airtime_is_read_from_the_sfpp_block(self):
        """A campaign run has no scorecard; the airtime is under `sfpp`, not top level."""
        row = _row(
            scorecard={},
            sfpp_enabled=True,
            sfpp={"sr_airtime_ms": 2017243.1, "sr_airtime_share": 0.2952},
        )
        metrics = CR.metrics_of(row)
        self.assertAlmostEqual(metrics["sfpp_airtime_s"], 2017.243, places=3)
        self.assertAlmostEqual(metrics["m18_airtime_share"], 0.2952)

    def test_an_untracked_run_has_no_detection_metric(self):
        metrics = CR.metrics_of(_row())
        self.assertIsNone(metrics["detection_p50_s"])
        self.assertIsNone(metrics["detection_p90_s"])

    def test_a_bench_result_reads_delivery_and_traffic_from_their_own_fields(self):
        row = {
            "sim_version": "1",
            "scenario": "T2",
            "arm": "enum",
            "seed": 1,
            "baseline": False,
            "report_baseline": {
                "text_on_air_mean": 0.42,
                "text_reception_mean": 0.71,
            },
            "traffic": {"lost_to_collision": 9, "rebroadcasts": 12},
        }
        metrics = CR.metrics_of(row)
        self.assertEqual(metrics["delivery_ratio"], 0.42)
        self.assertEqual(metrics["reach_per_text"], 0.71)
        self.assertEqual(metrics["collisions"], 9)

        row = {"sim_version": "1", "seed": 1, "scenario": "T2", "range_replies": 12}
        self.assertEqual(CR.metrics_of(row)["range_replies"], 12)

    def test_duplicate_item_requests_are_read_from_the_top_level(self):
        row = {"sim_version": "1", "seed": 1, "scenario": "T2", "duplicate_item_requests": 0}
        self.assertEqual(CR.metrics_of(row)["duplicate_item_requests"], 0)


class Rule(unittest.TestCase):
    def _means(self):
        return {
            "standard": {
                "fixed": {
                    "sfpp_airtime_s": 100.0,
                    "m13_tau90_s": 10.0,
                    "m16_p90_s": 20.0,
                    "m22_p50_nodes_per_text": 5.0,
                    "m11_busiest_node_channel_util_p90": 50.0,
                },
                "request-plus-1": {
                    "sfpp_airtime_s": 70.0,
                    "m13_tau90_s": 10.5,
                    "m16_p90_s": 20.5,
                    "m22_p50_nodes_per_text": 5.1,
                    "m11_busiest_node_channel_util_p90": 45.0,
                },
                "request-plus-2": {
                    "sfpp_airtime_s": 95.0,
                    "m13_tau90_s": 10.0,
                    "m16_p90_s": 21.0,
                    "m22_p50_nodes_per_text": 5.0,
                    "m11_busiest_node_channel_util_p90": 49.0,
                },
            }
        }

    def _rule(self):
        return {
            "baseline": "fixed",
            "default": "fixed",
            "decisions": [
                {
                    "choose": "request-plus-1",
                    "when": {
                        "sfpp_airtime_s": {"drop_at_least": 0.20},
                        "m13_tau90_s": {"within": 0.10},
                        "m16_p90_s": {"within": 0.10},
                        "m22_p50_nodes_per_text": {"within": 0.10},
                    },
                },
                {"choose": "request-plus-2", "when": {"no_worse": ["sfpp_airtime_s"]}},
            ],
        }

    def test_an_arm_identical_to_the_baseline_on_every_seed_is_refused(self):
        rule = {
            "baseline": "fixed",
            "default": "fixed",
            "decisions": [
                {"choose": "request-plus-1", "when": {"sfpp_airtime_s": {"within": 0.1}}}
            ],
        }
        means = {
            "standard": {
                "fixed": {"sfpp_airtime_s": 100.0},
                "request-plus-1": {"sfpp_airtime_s": 100.0},
            }
        }
        signatures = {
            "standard": {
                "fixed": {1: {"sfpp_airtime_s": 100.0}, 2: {"sfpp_airtime_s": 100.0}},
                "request-plus-1": {1: {"sfpp_airtime_s": 100.0}, 2: {"sfpp_airtime_s": 100.0}},
            }
        }
        decisions = CR.apply_rule(rule, means, signatures=signatures)
        self.assertEqual(decisions[0]["decision"], "fixed")
        self.assertIn("identical", decisions[0]["reason"])

    def test_a_live_counter_makes_the_arm_different_from_the_baseline(self):
        rule = {
            "baseline": "fixed",
            "default": "fixed",
            "decisions": [
                {
                    "choose": "request-plus-1",
                    "require": ["resend_missing_only"],
                    "when": {"resend_missing_only": {"at_least": 1}},
                }
            ],
        }
        means = {
            "standard": {
                "fixed": {"sfpp_airtime_s": 100.0, "resend_missing_only": 0},
                "request-plus-1": {"sfpp_airtime_s": 100.0, "resend_missing_only": 3},
            }
        }
        signatures = {
            "standard": {
                "fixed": {1: {"sfpp_airtime_s": 100.0, "resend_missing_only": 0}},
                "request-plus-1": {1: {"sfpp_airtime_s": 100.0, "resend_missing_only": 3}},
            }
        }
        decisions = CR.apply_rule(rule, means, signatures=signatures)
        self.assertEqual(decisions[0]["decision"], "request-plus-1")

    def test_the_first_passing_step_decides(self):
        decisions = CR.apply_rule(self._rule(), self._means())
        self.assertEqual(decisions[0]["decision"], "request-plus-1")

    def test_a_guard_outside_ten_percent_falls_through(self):
        means = self._means()
        means["standard"]["request-plus-1"]["m13_tau90_s"] = 12.0
        decisions = CR.apply_rule(self._rule(), means)
        self.assertEqual(decisions[0]["decision"], "request-plus-2")

    def test_a_missing_guard_fails_the_rule(self):
        means = self._means()
        means["standard"]["request-plus-1"]["m13_tau90_s"] = None
        decisions = CR.apply_rule(self._rule(), means)
        self.assertEqual(decisions[0]["decision"], "request-plus-2")

    def test_no_arm_passing_falls_back_to_the_baseline(self):
        rule = {"baseline": "fixed", "default": "fixed", "decisions": [
            {"choose": "request-plus-1", "when": {"sfpp_airtime_s": {"drop_at_least": 5.0}}}
        ]}
        decisions = CR.apply_rule(rule, self._means())
        self.assertEqual(decisions[0]["decision"], "fixed")

    def test_within_points_is_an_absolute_bound(self):
        means = self._means()
        means["standard"]["fixed"]["m18_airtime_share"] = 0.60
        means["standard"]["request-plus-1"]["m18_airtime_share"] = 0.64
        rule = {
            "baseline": "fixed",
            "default": "fixed",
            "decisions": [
                {
                    "choose": "request-plus-1",
                    "when": {"m18_airtime_share": {"within_points": 0.05}},
                }
            ],
        }
        self.assertEqual(
            CR.apply_rule(rule, means)[0]["decision"], "request-plus-1"
        )
        means["standard"]["request-plus-1"]["m18_airtime_share"] = 0.66
        self.assertEqual(CR.apply_rule(rule, means)[0]["decision"], "fixed")

    def test_a_required_metric_that_is_missing_refuses_a_verdict(self):
        means = self._means()
        means["standard"]["request-plus-1"].pop("m13_tau90_s", None)
        rule = {
            "baseline": "fixed",
            "default": "fixed",
            "decisions": [
                {
                    "choose": "request-plus-1",
                    "require": ["m13_tau90_s"],
                    "when": {"sfpp_airtime_s": {"drop_at_least": 0.0}},
                }
            ],
        }
        decisions = CR.apply_rule(rule, means)
        self.assertIsNone(decisions[0]["decision"])
        self.assertIn("m13_tau90_s", decisions[0]["reason"])

    def test_a_missing_baseline_for_a_relative_condition_refuses_a_verdict(self):
        means = self._means()
        means["standard"]["fixed"]["m13_tau90_s"] = None
        rule = {
            "baseline": "fixed",
            "default": "fixed",
            "decisions": [
                {"choose": "request-plus-1", "when": {"m13_tau90_s": {"within": 0.1}}}
            ],
        }
        decisions = CR.apply_rule(rule, means)
        self.assertIsNone(decisions[0]["decision"])
        self.assertIn("fixed.m13_tau90_s", decisions[0]["reason"])

    def test_at_most_is_an_absolute_ceiling(self):
        means = self._means()
        means["standard"]["request-plus-1"]["position_m13_over_text"] = 0.08
        rule = {
            "baseline": "fixed",
            "default": "fixed",
            "decisions": [
                {
                    "choose": "request-plus-1",
                    "when": {"position_m13_over_text": {"at_most": 0.10}},
                }
            ],
        }
        self.assertEqual(
            CR.apply_rule(rule, means)[0]["decision"], "request-plus-1"
        )
        means["standard"]["request-plus-1"]["position_m13_over_text"] = 0.12
        self.assertEqual(CR.apply_rule(rule, means)[0]["decision"], "fixed")


class RequestAdvertRule(unittest.TestCase):
    def _rule(self):
        return CR.normalize(
            CR.load_spec(ROOT / "sfpp" / "campaigns" / "request-advert.json")
        )["rule"]

    def _base(self):
        return {
            "request_adverts": 0,
            "request_advert_serves": 0,
            "request_advert_frames": 0,
            "reply_seq_frames": 0,
            "m13_tau90_s": 100.0,
            "m18_airtime_share": 0.4,
            "duplicate_item_requests": 0,
        }

    def test_the_rule_can_choose_the_request_advert_alone(self):
        listing = self._base()
        arm = dict(self._base(), request_adverts=1, request_advert_serves=1,
                   request_advert_frames=1, m13_tau90_s=101.0, m18_airtime_share=0.2)
        decisions = CR.apply_rule(self._rule(), {"cell": {"listing": listing, "request-advert": arm}})
        self.assertEqual(decisions[0]["decision"], "request-advert")

    def test_the_rule_can_choose_numbered_replies_alone(self):
        listing = self._base()
        arm = dict(self._base(), reply_seq_frames=1, m13_tau90_s=90.0)
        decisions = CR.apply_rule(self._rule(), {"cell": {"listing": listing, "reply-seq": arm}})
        self.assertEqual(decisions[0]["decision"], "reply-seq")


class Stall(unittest.TestCase):
    def _job(self, tmp):
        return {
            "kind": "on",
            "cell": "standard",
            "arm": "a",
            "seed": 1,
            "path": Path(tmp) / "out.json",
            "args": [],
        }

    def test_a_run_that_burns_cpu_without_sim_progress_is_stalled(self):
        spec = _spec()
        spec["stall_cpu_s"] = 0.2
        spec["timeout_s"] = 60
        with tempfile.TemporaryDirectory() as tmp:
            command = [
                sys.executable,
                "-u",
                "-c",
                "print('progress sim_s=0', flush=True)\nwhile True: x = 1",
            ]
            with mock.patch.object(CR, "command_for", return_value=command):
                outcome = CR.run_job(
                    spec, Path(tmp), sys.executable, self._job(tmp), use_systemd=False
                )
        self.assertEqual(outcome["status"], 125)
        self.assertIn("CPU-s", outcome["reason"])
        self.assertLess(outcome["seconds"], 10)

    def test_a_starved_run_is_not_stalled_when_cpu_does_not_move(self):
        spec = _spec()
        spec["stall_cpu_s"] = 0.1
        spec["timeout_s"] = 60
        with tempfile.TemporaryDirectory() as tmp:
            command = [
                sys.executable,
                "-u",
                "-c",
                "import time; print('progress sim_s=0', flush=True); time.sleep(2)",
            ]
            with mock.patch.object(CR, "command_for", return_value=command):
                outcome = CR.run_job(
                    spec, Path(tmp), sys.executable, self._job(tmp), use_systemd=False
                )
        self.assertEqual(outcome["status"], 0)
        self.assertIsNone(outcome["reason"])


class Manifest(unittest.TestCase):
    def test_the_manifest_names_commit_content_world_spec_and_host(self):
        spec = _spec()
        world = {"name": "reference:test", "path": "/w", "sha256": "abc"}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "manifest.json"
            payload = CR.write_manifest(path, spec, "d" * 40, world, Path("/snap"))
            row = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(row["commit"], "d" * 40)
            self.assertEqual(row["short_sha"], "ddddddd")
            self.assertEqual(row["world"], world)
            self.assertEqual(row["spec_sha256"], CR.spec_hash(spec))
            self.assertEqual(row["arms"], ["a", "b"])
            self.assertEqual(row["cells"], ["standard", "damaged"])
            self.assertTrue(spec["view"])
            self.assertTrue(row["content_sha256"])
            self.assertTrue(row["host"])
            self.assertEqual(payload["schema"], CR.MANIFEST_SCHEMA)

    def test_spec_hash_ignores_key_order(self):
        left = CR.normalize({"name": "t", "arms": {"a": []}, "cells": {"c": []}})
        right = CR.normalize({"cells": {"c": []}, "name": "t", "arms": {"a": []}})
        self.assertEqual(CR.spec_hash(left), CR.spec_hash(right))

    def test_the_output_template_expands_the_short_sha(self):
        spec = _spec(output="/tmp/sim-{sha}")
        self.assertEqual(str(CR._out_dir(spec, "e" * 40)), "/tmp/sim-eeeeeee")


class World(unittest.TestCase):
    def test_a_bench_cell_scenario_does_not_hide_the_topology_file(self):
        """T2 is the cell; the observed world is the --topology-file that follows it."""
        with tempfile.TemporaryDirectory() as tmp:
            topology = Path(tmp) / "topology-uk-mesh-region-observed-v4.json"
            topology.write_text('{"node_count": 1}', encoding="utf-8")
            spec = _spec(
                base=[
                    "--scenario", "T2",
                    "--topology-file", str(topology),
                    "--replay-texts", "replay.csv",
                ]
            )
            world, args = CR.world_identity(spec)
        self.assertEqual(world["name"], "topology:topology-uk-mesh-region-observed-v4")
        self.assertEqual(world["path"], str(topology))
        self.assertTrue(world["sha256"])
        self.assertEqual(args, [])

    def test_reference_resolves_inside_the_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            topology = Path(tmp) / "sfpp" / "worlds" / "reference" / "ne-reference-topology.json"
            topology.parent.mkdir(parents=True)
            topology.write_text("{}", encoding="utf-8")
            spec = _spec(world="reference", schedule=True, base=[])
            identity, args = CR.world_identity(spec, Path(tmp))
            self.assertEqual(identity["sha256"], CR.hashlib.sha256(b"{}").hexdigest())
            self.assertIn("--topology-file", args)
            self.assertIn("--replay-texts", args)

    def test_reference_without_a_snapshot_uses_the_repo_copy(self):
        identity, args = CR.world_identity(_spec(world="reference", base=[]))
        self.assertEqual(Path(identity["path"]).resolve(), RW.TOPOLOGY_PATH.resolve())
        self.assertEqual(
            identity["sha256"], RW.identity(RW.TOPOLOGY_PATH)["sha256"]
        )
        self.assertIn("ne-reference-topology.json", args[1])

    def test_a_base_that_names_its_world_is_left_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            topology = Path(tmp) / "world.json"
            topology.write_text("{}", encoding="utf-8")
            spec = _spec(world="reference", base=["--topology-file", str(topology)])
            identity, args = CR.world_identity(spec)
            self.assertEqual(args, [])
            self.assertEqual(identity["name"], "topology:world")


class Snapshot(unittest.TestCase):
    def _repo(self, tmp):
        repo = Path(tmp) / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True)
        (repo / "a.txt").write_text("a\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-qm", "one"], check=True)
        return repo

    def test_a_clean_repo_makes_and_reuses_one_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._repo(tmp)
            root = Path(tmp) / "snaps"
            first, commit = CR.snapshot_repo(repo, "HEAD", root)
            second, again = CR.snapshot_repo(repo, "HEAD", root)
            self.assertEqual(first, second)
            self.assertEqual(commit, again)
            self.assertTrue(first.name.startswith("sim-snap-"))

    def test_a_dirty_repo_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._repo(tmp)
            (repo / "b.txt").write_text("dirty\n", encoding="utf-8")
            with self.assertRaises(CR.SpecError):
                CR.snapshot_repo(repo, "HEAD", Path(tmp) / "snaps")


class Charts(unittest.TestCase):
    def test_one_svg_per_headline_metric_with_a_line_per_arm(self):
        spec = _spec(tool="campaign")
        means = {
            "standard": {
                "a": {"delivery_ratio": 0.5, "collisions": 1, "relays": 3},
                "b": {"delivery_ratio": 0.4, "collisions": 2, "relays": 4},
            },
            "damaged": {
                "a": {"delivery_ratio": 0.3, "collisions": 5, "relays": 7},
                "b": {"delivery_ratio": 0.2, "collisions": 6, "relays": 8},
            },
        }
        with tempfile.TemporaryDirectory() as tmp:
            paths = CR.render_charts(spec, means, tmp)
            names = {path.name for path in paths}
            self.assertIn("delivery_ratio.svg", names)
            self.assertIn("collisions.svg", names)
            text = (Path(tmp) / "figures" / "delivery_ratio.svg").read_text(encoding="utf-8")
            self.assertIn("Text delivery ratio", text)
            self.assertIn("standard", text)
            self.assertIn("damaged", text)


class MixDefaults(unittest.TestCase):
    def test_the_default_mix_is_the_firmware_hour(self):
        from . import campaign as C
        from . import traffic as T

        for mix in (C.MIX, T.DEFAULT_MIX):
            by = {cls.name: cls for cls in mix}
            self.assertEqual(by["position"].per_hour, 1.0, "firmware 1 h position")
            self.assertEqual(by["telemetry"].per_hour, 1.0, "firmware 1 h telemetry")
            self.assertAlmostEqual(by["nodeinfo"].per_hour, 0.33, places=2, msg="3 h nodeinfo")
            self.assertFalse(by["nodeinfo"].congestion_scaled)
            self.assertFalse(by["dm"].congestion_scaled, "a DM is a person, like text")
            self.assertAlmostEqual(by["position"].router_per_hour, 1.0 / 12, msg="12 h router position")
            self.assertAlmostEqual(by["telemetry"].router_per_hour, 1.0 / 12, msg="12 h router telemetry")
        ns = C.build_parser(length_defaults="legacy").parse_args([])
        # The flags stay unset and inherit the mix: no second stale default to drift.
        self.assertIsNone(ns.position_interval_s)
        self.assertIsNone(ns.telemetry_interval_s)
        self.assertEqual(C.build_parser(length_defaults="legacy").parse_args(["--density", "2"]).density, 2.0)


class PresetLoadSpec(unittest.TestCase):
    def test_every_sf_cell_parses_for_the_campaign_tool(self):
        """The preflight check the batch lacked: one cell per SF under the spec's own tool."""
        from . import campaign as C

        spec = json.loads(
            (ROOT / "sfpp" / "campaigns" / "preset-load.json").read_text(encoding="utf-8")
        )
        self.assertEqual(spec["tool"], "campaign")
        self.assertFalse(
            "--scenario" in spec["base"] and "--topology-file" in spec["base"],
            "--topology-file and --scenario are alternatives in the campaign",
        )
        parser = C.build_parser(length_defaults="legacy")
        seen = set()
        for cell, extra in spec["cells"].items():
            sf = cell.split("-")[0]
            if sf in seen:
                continue
            seen.add(sf)
            _ns, unknown = parser.parse_known_args(spec["base"] + extra)
            self.assertEqual(unknown, [], f"{cell}: unknown {unknown}")
        self.assertEqual(len(seen), 6)

    def test_a_paired_campaign_tool_spec_is_refused(self):
        # A paired off control is a bench --roles-from run; the campaign parser has no such flag.
        spec = json.loads(
            (ROOT / "sfpp" / "campaigns" / "preset-load.json").read_text(encoding="utf-8")
        )
        spec["paired"] = True
        with self.assertRaises(CR.SpecError):
            CR.normalize(spec)


class HashSeed(unittest.TestCase):
    def test_the_job_environment_pins_the_hash_seed(self):
        self.assertEqual(CR.job_env()["PYTHONHASHSEED"], "0")
class RunReuse(unittest.TestCase):
    def _spec(self):
        return CR.normalize(CR.load_spec(ROOT / "sfpp" / "campaigns" / "hop-limits.json"))

    def test_a_paired_campaign_links_the_no_sfpp_run_to_the_shared_control(self):
        spec = self._spec()
        jobs = CR.plan(spec, Path("/tmp/out"), "abc", [])
        links = [job for job in jobs if job.get("kind") == "link"]
        self.assertTrue(links)
        self.assertEqual({job["arm"] for job in links}, {"no-sfpp"})
        self.assertTrue(
            any(str(job["source"]).endswith("off/standard__s01__off.json") for job in links)
        )
        self.assertFalse(any(job.get("kind") == "link" for job in CR.pending(spec, jobs)))

    def test_materialize_links_writes_the_role_path_with_linked_from(self):
        spec = self._spec()
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            jobs = CR.plan(spec, out, "abc", [])
            links = [job for job in jobs if job.get("kind") == "link"]
            self.assertTrue(links)
            for link in links:
                source = Path(link["source"])
                source.parent.mkdir(parents=True, exist_ok=True)
                source.write_text(
                    json.dumps({"sim_version": "1", "scenario": "T2", "invalid": False})
                )
            self.assertEqual(CR.materialize_links(spec, jobs), [])
            link = links[0]
            target = Path(link["path"])
            self.assertTrue(target.is_file())
            self.assertEqual(
                json.loads(target.read_text())["linked_from"], str(link["source"])
            )
            for link in links:
                target = Path(link["path"])
                source = Path(link["source"])
                if target.exists():
                    target.unlink()
                source.unlink()
            failures = CR.materialize_links(spec, jobs)
            self.assertEqual(len(failures), len(links))
            self.assertIn("link source missing", failures[0]["reason"])


class StoreReuse(unittest.TestCase):
    def test_the_store_links_a_matching_run_and_records_a_finished_one(self):
        spec = CR.normalize(CR.load_spec(ROOT / "sfpp" / "campaigns" / "hop-limits.json"))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            spec["run_store"] = str(root / "store.json")
            jobs = CR.plan(spec, root / "out", "abc", [])
            manifest = {"content_sha256": "c"}
            world = {"sha256": "w"}
            on = [job for job in jobs if job["kind"] == "on"][0]
            existing = root / "existing.json"
            existing.write_text(
                json.dumps({"sim_version": "1", "scenario": "T2", "invalid": False})
            )
            Path(spec["run_store"]).write_text(
                json.dumps({CR.run_key(manifest, world, on): str(existing)})
            )
            CR.apply_store(spec, jobs, manifest, world)
            self.assertEqual(on["kind"], "link")
            self.assertEqual(on["source"], existing)

            other = [job for job in jobs if job["kind"] == "on"][0]
            target = Path(other["path"])
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(
                json.dumps({"sim_version": "1", "scenario": "T2", "invalid": False})
            )
            CR.record_store(spec, jobs, manifest, world)
            store = json.loads(Path(spec["run_store"]).read_text())
            self.assertEqual(
                store[CR.run_key(manifest, world, other)], str(target)
            )


class RunReuseKey(unittest.TestCase):
    def test_the_3_1_shape_links_to_its_control(self):
        spec = CR.normalize(CR.load_spec(ROOT / "sfpp" / "campaigns" / "retry-jitter.json"))
        jobs = CR.plan(spec, Path("/tmp/out"), "abc", [])
        links = [job for job in jobs if job.get("kind") == "link"]
        self.assertTrue(links)
        self.assertEqual({job["arm"] for job in links}, {"no-sfpp"})

    def test_a_control_flag_that_changes_the_run_does_not_link(self):
        spec = CR.normalize(CR.load_spec(ROOT / "sfpp" / "campaigns" / "hop-limits.json"))
        spec = dict(spec)
        spec["arms"] = dict(spec["arms"])
        spec["arms"]["fixed"] = ["--text-per-hour", "2"]
        jobs = CR.plan(spec, Path("/tmp/out"), "abc", [])
        self.assertFalse([job for job in jobs if job.get("kind") == "link"])


if __name__ == "__main__":
    unittest.main()


class LinkIsACopy(unittest.TestCase):
    def test_materialize_links_leaves_the_source_bytes_unchanged(self):
        spec = CR.normalize(CR.load_spec(ROOT / "sfpp" / "campaigns" / "hop-limits.json"))
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out"
            jobs = CR.plan(spec, out, "abc", [])
            links = [job for job in jobs if job.get("kind") == "link"]
            before = {}
            for index, link in enumerate(links):
                source = Path(link["source"])
                source.parent.mkdir(parents=True, exist_ok=True)
                source.write_text(
                    json.dumps(
                        {
                            "sim_version": "1",
                            "scenario": "T2",
                            "invalid": False,
                            "mark": index,
                        }
                    )
                )
                before[source] = source.read_bytes()
            self.assertEqual(CR.materialize_links(spec, jobs), [])
            for source, payload in before.items():
                self.assertEqual(source.read_bytes(), payload)
            for link in links:
                target = Path(link["path"])
                self.assertEqual(
                    json.loads(target.read_text())["linked_from"], str(link["source"])
                )
