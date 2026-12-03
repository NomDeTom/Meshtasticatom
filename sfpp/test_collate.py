"""Tests for the scheduled run's digest and the results file built from it.

The reports here are hand-built rather than produced by a campaign run: a collator checked against
the simulator's own output only proves the two agree, and the cases that matter are the ones a real
run produces once a month - a silent loss, a block whose job never wrote a file, an arm that moved
nothing. Each is built directly.

The inert check has its own regression: the first version compared only the metrics the digest
displays and called `SF-signed` inert, when that arm moves `advert_bytes` by 43% and nothing else.
`test_inert_sees_a_metric_it_does_not_display` is that case.

Run from `sim/`:  python3 -m unittest sfpp.test_collate -v
"""

import contextlib
import io
import json
import os
import tempfile
import unittest

from . import collate as C
from . import version as V


def report(block="B-arm", arm="arm", value=1, seed=7, held=0.8, text=0.7, **overrides):
    """One cell report, shaped like the campaign's but only as deep as these tests read."""
    r = {
        "block": block,
        "arm": arm,
        "value": value,
        "seed": seed,
        "grid": [],
        "transport": "abc1234",
        "sim_version": V.SIM_VERSION,
        "wall_seconds": 68.6,
        "opts": {"nodes": 60, "scenario": None, "signed": bool(value)},
        "mesh": {"nodes": 60, "mean_degree": 9.5, "connected": True},
        "baseline": {
            "text_reception_mean": text,
            "text_reception_min": text - 0.2,
            "reach_ceiling_mean": 0.94,
        },
        "traffic": {
            "transmissions": 10000,
            "queue_drops": 100,
            # Aggregate demand, a multiple with no ceiling. Never a utilisation.
            "channel_utilisation": 1.7,
            "node_channel_util_percent": {"p90": 33.5, "max": 40.8},
            "node_air_util_tx_percent": {"p90": 7.1, "max": 7.7},
            "bytes_on_air": 500000,
        },
        "ground": None,
        "dm": {
            "reception": 0.966,
            "composed": 120,
            "no_key": 0,
            "no_addressable_peer": 0,
        },
        "admin": {"1": {"sessions": 40, "session_completed": 32}},
        "sfpp": {
            "held_fraction_mean": held,
            "held_fraction_min": held - 0.1,
            "union_fraction": held + 0.02,
            "sr_airtime_share": 0.026,
            "objects_moved": 229,
            "adverts": 81,
            "advert_bytes": 12555,
            "sr_bytes": 36212,
            "escalations": 0,
            "decode_failures": 0,
            "misdecodes": 0,
            "silent_losses": 0,
            "audit_checksum_agrees_sets_differ": 0,
            "servers_requested": 3,
            "servers_placed": 3,
            "held_per_server": [0.79, 0.80, 0.81],
        },
    }
    for path, v in overrides.items():
        section, _, field = path.partition("__")
        if field:
            r[section][field] = v
        else:
            r[section] = v
    return r


def quietly(main, argv):
    """Run a module's main() without its progress lines landing in the test output."""
    with contextlib.redirect_stdout(io.StringIO()):
        return main(argv)


def write_run(directory, blocks):
    """{block name: [reports]} on disk, the way sweep.py leaves a run."""
    os.makedirs(directory, exist_ok=True)
    for name, reports in blocks.items():
        with open(os.path.join(directory, f"{name}.json"), "w") as f:
            json.dump(reports, f)
    return directory


class NumericLeaves(unittest.TestCase):
    def test_walks_dicts_and_lists(self):
        leaves = C.numeric_leaves({"a": {"b": 1}, "c": [2, {"d": 3.5}]})
        self.assertEqual(leaves["/a/b"], 1)
        self.assertEqual(leaves["/c[0]"], 2)
        self.assertEqual(leaves["/c[1]/d"], 3.5)

    def test_bools_are_not_measurements(self):
        # `connected` flipping is a different mesh, not a different measurement of one, and a bool
        # compared as 0/1 would put every fragmented run's block on the leaderboard.
        self.assertEqual(
            C.numeric_leaves({"connected": True, "nodes": 60}), {"/nodes": 60}
        )


class Inert(unittest.TestCase):
    def test_identical_cells_are_inert(self):
        grouped = {"False": [report(value=False)], "True": [report(value=True)]}
        self.assertTrue(C._inert(grouped))

    def test_inert_sees_a_metric_it_does_not_display(self):
        # SF-signed: held, text, airtime and every displayed metric identical; only the byte counters
        # move. The arm is live and must not be reported as inert.
        grouped = {
            "False": [report(value=False)],
            "True": [report(value=True, sfpp__advert_bytes=17901)],
        }
        self.assertFalse(C._inert(grouped))

    def test_a_difference_inside_a_list_counts(self):
        grouped = {
            "a": [report(value="a")],
            "b": [report(value="b", sfpp__held_per_server=[0.79, 0.80, 0.99])],
        }
        self.assertFalse(C._inert(grouped))

    def test_timing_and_seed_are_not_evidence(self):
        # Two identical cells always differ in wall_seconds, and the seed is the draw rather than a
        # measurement of it. Neither may rescue an inert arm.
        grouped = {
            "False": [report(value=False, wall_seconds=68.6, seed=1)],
            "True": [report(value=True, wall_seconds=71.2, seed=1)],
        }
        self.assertTrue(C._inert(grouped))

    def test_a_numeric_arm_can_be_reported_inert(self):
        """The blind spot that disabled this check for 40 of the 87 blocks - TRAPS 11.

        It kept working for string-valued arms, which is why nobody noticed.
        """
        self.assertTrue(C._inert({1: [report(value=1)], 2: [report(value=2)]}))

    def test_a_numeric_arm_with_a_real_difference_is_still_not_inert(self):
        """The other direction, or the fix above would just switch the check off."""
        self.assertFalse(
            C._inert({1: [report(value=1, held=0.80)], 2: [report(value=2, held=0.50)]})
        )

    def test_the_arms_own_value_is_not_evidence_that_it_did_something(self):
        self.assertIn("value", C.NOT_A_MEASUREMENT)

    def test_a_single_value_is_never_inert(self):
        self.assertFalse(C._inert({"only": [report()]}))


class Cells(unittest.TestCase):
    def test_seeds_are_averaged_and_spread_recorded(self):
        cells = C.cells_of([report(seed=1, held=0.7), report(seed=2, held=0.9)])
        self.assertEqual(len(cells), 1)
        self.assertAlmostEqual(cells[0]["metrics"]["held"], 0.8)
        self.assertEqual(cells[0]["seeds"], [1, 2])
        self.assertIn("held", cells[0]["sd"])

    def test_values_keep_the_order_the_block_declares(self):
        reports = [report(value=v) for v in ("bucket", "interval", "aimd")]
        self.assertEqual(
            [c["value"] for c in C.cells_of(reports)], ["bucket", "interval", "aimd"]
        )


class ShardedBlocks(unittest.TestCase):
    """A block that arrives in several files is one block, not several.

    Shards are named apart on disk and carry the same `block` - MODEL.md.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def shards(self, directory):
        os.makedirs(directory, exist_ok=True)
        for seed, text in ((7, 0.6), (11, 0.7), (13, 0.8)):
            reports = [
                report(block="X-arm", value="off", seed=seed, text=text, held=0.0),
                report(block="X-arm", value="spread x3", seed=seed, text=text, held=0.5),
            ]
            with open(os.path.join(directory, f"X-arm.s{seed}.json"), "w") as f:
                json.dump(reports, f)
        return directory

    def test_three_shards_are_one_block(self):
        summary = C.collate(self.shards(os.path.join(self.tmp.name, "sharded")))
        self.assertEqual([b["block"] for b in summary["blocks"]], ["X-arm"])

    def test_the_seeds_are_averaged_across_the_shards(self):
        summary = C.collate(self.shards(os.path.join(self.tmp.name, "avg")))
        cells = {c["value"]: c for c in summary["blocks"][0]["cells"]}
        self.assertEqual(sorted(cells["off"]["seeds"]), [7, 11, 13])
        # (0.6 + 0.7 + 0.8) / 3, which only exists if all three files reached one cell.
        self.assertAlmostEqual(cells["off"]["metrics"]["text"], 0.7, places=6)
        self.assertIn("text", cells["off"]["sd"])

    def test_a_sharded_block_is_not_reported_missing(self):
        summary = C.collate(
            self.shards(os.path.join(self.tmp.name, "expect")), expected=["X-arm"]
        )
        self.assertEqual(summary["missing_blocks"], [])


class Gate(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_a_silent_loss_fails_the_run(self):
        run = write_run(
            os.path.join(self.tmp.name, "r1"),
            {
                "B-arm": [
                    report(value=1),
                    report(value=2, sfpp__silent_losses=3, held=0.9),
                ]
            },
        )
        summary = C.collate(run)
        self.assertFalse(summary["gate"]["ok"])
        self.assertIn("SILENT LOSSES", summary["gate"]["failures"][0])

    def test_queue_drops_are_a_warning_not_a_failure(self):
        run = write_run(
            os.path.join(self.tmp.name, "r2"),
            {
                "B-arm": [
                    report(value=1),
                    report(value=2, traffic__queue_drops=9000, held=0.9),
                ]
            },
        )
        summary = C.collate(run)
        self.assertTrue(summary["gate"]["ok"])
        self.assertTrue(any("queue drops" in w for w in summary["gate"]["warnings"]))

    def test_a_block_that_never_ran_is_named(self):
        run = write_run(os.path.join(self.tmp.name, "r3"), {"B-arm": [report()]})
        summary = C.collate(run, expected={"B-arm", "B-missing"})
        self.assertEqual(summary["missing_blocks"], ["B-missing"])
        self.assertEqual(summary["gate"]["blocks_missing"], 1)

    def test_its_own_digest_is_not_read_back_as_a_block(self):
        run = write_run(os.path.join(self.tmp.name, "r4"), {"B-arm": [report()]})
        quietly(C.main, ["--runs", run])
        again = C.collate(run)
        self.assertEqual([b["block"] for b in again["blocks"]], ["B-arm"])


class Timing(unittest.TestCase):
    """The runtime comparison. TRAPS.md #7's missing check: `wall_seconds` was recorded and summed,
    and nothing compared it against a previous run."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def archive(self, rates, block="B-arm"):
        """A digest per prior run, each carrying one block at a given seconds-per-simulated-hour."""
        root = os.path.join(self.tmp.name, "archive")
        for i, rate in enumerate(rates):
            run = os.path.join(root, f"run-{i}")
            os.makedirs(run, exist_ok=True)
            with open(os.path.join(run, "summary.json"), "w") as f:
                json.dump(
                    {
                        "run_id": f"run-{i}",
                        "blocks": [{"block": block, "seconds_per_sim_hour": rate}],
                    },
                    f,
                )
        return root

    def run_at(self, seconds, hours, name="timing"):
        """One block whose cells each took `seconds` of wall-clock for `hours` of simulated time."""
        return write_run(
            os.path.join(self.tmp.name, name),
            {
                "B-arm": [
                    report(value=v, wall_seconds=seconds, opts={"nodes": 60, "hours": hours})
                    for v in (1, 2)
                ]
            },
        )

    def rate_of(self, summary, block="B-arm"):
        return next(b for b in summary["blocks"] if b["block"] == block)["seconds_per_sim_hour"]

    def drift(self, summary):
        """Only the timing kinds: these fixtures are two identical cells and legitimately inert too,
        so asserting on the whole warning list would fail for the wrong reason."""
        return {
            kind: counts
            for kind, counts in (summary["gate"]["warnings_by_kind"] or {}).items()
            if kind in ("slower", "faster")
        }

    def test_the_rate_is_wall_clock_over_simulated_hours(self):
        summary = C.collate(self.run_at(120.0, 24))
        # Two cells, 120 s each over 24 simulated hours each: 240 / 48.
        self.assertAlmostEqual(self.rate_of(summary), 5.0)

    def test_a_block_that_got_much_slower_is_flagged(self):
        summary = C.collate(
            self.run_at(1200.0, 24, name="slow"), history_dir=self.archive([5.0, 5.2, 4.9])
        )
        self.assertTrue(any("slower" in w for w in summary["gate"]["warnings"]))

    def test_a_slowdown_is_a_warning_not_a_failure(self):
        summary = C.collate(
            self.run_at(1200.0, 24, name="warnonly"), history_dir=self.archive([5.0, 5.2, 4.9])
        )
        self.assertTrue(summary["gate"]["ok"])
        self.assertEqual(summary["gate"]["failures"], [])

    def test_a_block_that_got_much_faster_is_also_flagged(self):
        # A fragmented mesh or an arm that stopped being read both cost less to simulate.
        summary = C.collate(
            self.run_at(12.0, 24, name="fast"), history_dir=self.archive([5.0, 5.2, 4.9])
        )
        self.assertTrue(any("faster" in w for w in summary["gate"]["warnings"]))

    def test_ordinary_runner_noise_is_not_flagged(self):
        summary = C.collate(
            self.run_at(150.0, 24, name="noise"), history_dir=self.archive([5.0, 5.2, 4.9])
        )
        self.assertEqual(self.drift(summary), {})

    def test_changing_hours_alone_does_not_read_as_a_regression(self):
        """The interaction that would have made this gate useless.

        Gating on raw wall_seconds would have flagged every block the night --hours was raised.
        """
        history = self.archive([5.0, 5.2, 4.9])
        # Three times the simulated hours, three times the wall clock: the same machine, same speed.
        summary = C.collate(self.run_at(360.0, 72, name="longer"), history_dir=history)
        self.assertAlmostEqual(self.rate_of(summary), 5.0)
        self.assertEqual(self.drift(summary), {})

    def test_a_block_new_to_the_archive_is_not_compared(self):
        summary = C.collate(
            self.run_at(9000.0, 24, name="new"), history_dir=self.archive([5.0], block="B-other")
        )
        self.assertEqual(self.drift(summary), {})

    def test_one_prior_run_is_not_enough_history(self):
        summary = C.collate(
            self.run_at(9000.0, 24, name="thin"), history_dir=self.archive([5.0])
        )
        self.assertEqual(self.drift(summary), {})

    def test_a_run_is_not_compared_against_itself(self):
        """A re-collate of the run in flight would otherwise find its own digest and never drift."""
        root = self.archive([5.0, 5.2, 4.9])
        mine = os.path.join(root, "mine")
        os.makedirs(mine, exist_ok=True)
        with open(os.path.join(mine, "summary.json"), "w") as f:
            json.dump(
                {"run_id": "mine", "blocks": [{"block": "B-arm", "seconds_per_sim_hour": 500.0}]}, f
            )
        summary = C.collate(
            self.run_at(1200.0, 24, name="self"), run_id="mine", history_dir=root
        )
        # Its own 500.0 excluded, the median is the archive's ~5 and the slowdown still shows.
        self.assertTrue(any("slower" in w for w in summary["gate"]["warnings"]))

    def test_a_cell_that_does_not_record_hours_is_not_rated(self):
        run = write_run(
            os.path.join(self.tmp.name, "nohours"),
            {"B-arm": [report(value=v, wall_seconds=99.0) for v in (1, 2)]},
        )
        summary = C.collate(run, history_dir=self.archive([5.0, 5.2, 4.9]))
        self.assertIsNone(self.rate_of(summary))
        self.assertEqual(self.drift(summary), {})

    def test_no_archive_means_no_comparison(self):
        summary = C.collate(self.run_at(9000.0, 24, name="noarchive"))
        self.assertEqual(self.drift(summary), {})

    def test_an_unreadable_digest_does_not_stop_the_comparison(self):
        root = self.archive([5.0, 5.2, 4.9])
        broken = os.path.join(root, "broken")
        os.makedirs(broken, exist_ok=True)
        with open(os.path.join(broken, "summary.json"), "w") as f:
            f.write("{not json")
        summary = C.collate(self.run_at(1200.0, 24, name="broken"), history_dir=root)
        self.assertTrue(any("slower" in w for w in summary["gate"]["warnings"]))

    def test_a_drift_flag_is_a_sentence_not_a_pair(self):
        """The bug the page build died on, and it died in integration rather than here.

        Every flag must be a plain string by the time it reaches the digest.
        """
        summary = C.collate(
            self.run_at(1200.0, 24, name="strflag"), history_dir=self.archive([5.0, 5.2, 4.9])
        )
        for block in summary["blocks"]:
            for flag in block["flags"]:
                self.assertIsInstance(flag, str, flag)
        # And it survives the JSON round trip the archive actually does.
        for block in json.loads(json.dumps(summary))["blocks"]:
            self.assertTrue(all(isinstance(f, str) for f in block["flags"]))

    def test_a_drift_flag_is_counted_in_the_kinds(self):
        """The other half of the same bug: the kind never reached `flag_kinds`, so the gate added to
        catch a runtime regression was itself invisible to the page that groups by kind."""
        summary = C.collate(
            self.run_at(1200.0, 24, name="kindflag"), history_dir=self.archive([5.0, 5.2, 4.9])
        )
        self.assertIn("slower", summary["gate"]["warnings_by_kind"])
        self.assertEqual(
            summary["gate"]["warnings_by_kind"]["slower"], {"flags": 1, "blocks": 1}
        )

    def test_the_trend_report_names_a_drifted_block(self):
        md = C.markdown(
            C.collate(self.run_at(1200.0, 24, name="md"), history_dir=self.archive([5.0, 5.2, 4.9]))
        )
        self.assertIn("Runtime against this block's own history", md)
        self.assertIn("B-arm", md)


class Trend(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_blocks_rank_by_how_far_held_travels(self):
        run = write_run(
            os.path.join(self.tmp.name, "r"),
            {
                "A-small": [
                    report(block="A-small", value=1, held=0.80),
                    report(block="A-small", value=2, held=0.81),
                ],
                "B-large": [
                    report(block="B-large", value=1, held=0.50),
                    report(block="B-large", value=2, held=0.90),
                ],
            },
        )
        md = C.markdown(C.collate(run))
        self.assertLess(md.index("`B-large`"), md.index("`A-small`"))

    def test_the_report_names_the_run_and_its_ground(self):
        run = write_run(os.path.join(self.tmp.name, "r"), {"B-arm": [report()]})
        md = C.markdown(
            C.collate(run, run_id="2026-08-19-4711", seed_base="4711", scenario="ridge")
        )
        self.assertIn("2026-08-19-4711", md)
        self.assertIn("ridge", md)
        self.assertIn("4711", md)

    def test_main_writes_both_artefacts(self):
        run = write_run(os.path.join(self.tmp.name, "r"), {"B-arm": [report()]})
        self.assertEqual(quietly(C.main, ["--runs", run, "--run-id", "x"]), 0)
        self.assertTrue(os.path.exists(os.path.join(run, "summary.json")))
        self.assertTrue(os.path.exists(os.path.join(run, "trend.md")))

    def test_fail_on_gate_is_the_only_non_zero_exit(self):
        run = write_run(
            os.path.join(self.tmp.name, "r"),
            {
                "B-arm": [
                    report(value=1),
                    report(value=2, sfpp__silent_losses=1, held=0.9),
                ]
            },
        )
        self.assertEqual(quietly(C.main, ["--runs", run]), 0)
        self.assertEqual(quietly(C.main, ["--runs", run, "--fail-on-gate"]), 1)


class NewGates(unittest.TestCase):
    """The gates the handover names, each against the defect it caught.

    Fatal means the run's other numbers cannot be trusted; everything else warns.
    """

    def _flags(self, **overrides):
        """(fatal, warn) as (kind, sentence) pairs, which is check_cell's contract."""
        return C.check_cell(report(**overrides), "arm=1")

    def kinds(self, entries):
        return [kind for kind, _ in entries]

    def sentences(self, entries):
        return [text for _, text in entries]

    def test_a_node_cannot_exceed_100_percent_channel_utilisation(self):
        # A receiver charging itself for every transmitter it collided with ran this to 184%.
        fatal, _ = self._flags(
            traffic__node_channel_util_percent={"p90": 90.0, "max": 184.0}
        )
        self.assertEqual(self.kinds(fatal), ["chutil-impossible"])
        self.assertTrue(any("physically impossible" in f for f in self.sentences(fatal)))

    def test_demand_above_one_is_not_a_failure(self):
        # Aggregate demand legitimately exceeds 1.0 and says nothing about local headroom. Gating on
        # it would fail every spatially extended mesh.
        fatal, warn = self._flags(traffic__channel_utilisation=9.55)
        self.assertEqual(fatal, [])
        self.assertEqual(warn, [])

    def test_a_scenario_that_recorded_no_ground_is_fatal(self):
        # The Scenario with no nodes was falsy, so the run came out flat under an alpine label.
        fatal, _ = self._flags(opts={"scenario": "alpine"}, ground=None)
        self.assertEqual(self.kinds(fatal), ["no-ground"])
        self.assertTrue(any("recorded no ground" in f for f in self.sentences(fatal)))

    def test_a_scenario_that_applied_no_terrain_warns(self):
        fatal, warn = self._flags(
            opts={"scenario": "alpine"},
            ground={"terrain_applied": False, "fixed_geometry": False},
        )
        self.assertEqual(fatal, [])
        self.assertEqual(self.kinds(warn), ["no-terrain"])
        self.assertTrue(any("applied no terrain" in w for w in self.sentences(warn)))

    def test_the_at_rest_audit_disagreeing_is_fatal(self):
        fatal, _ = self._flags(sfpp__audit_checksum_agrees_sets_differ=2)
        self.assertEqual(self.kinds(fatal), ["audit-disagrees"])
        self.assertTrue(any("at-rest audit" in f for f in self.sentences(fatal)))

    def test_a_capped_placement_is_named(self):
        # `routers` and `beside-router` cap at the router count, so a sweep over 2-6 servers can
        # produce three real rows and two repeats of the fourth.
        _, warn = self._flags(sfpp__servers_requested=6, sfpp__servers_placed=4)
        self.assertEqual(self.kinds(warn), ["placement-capped"])
        self.assertTrue(
            any("6 archives requested, 4 placed" in w for w in self.sentences(warn))
        )

    def test_pairs_outside_the_fit_envelope_are_named(self):
        _, warn = self._flags(
            ground={
                "link_calibration_loaded": True,
                "pairs_beyond_calibration": 812,
                "calibration_envelope_m": 23200,
                "terrain_applied": True,
            }
        )
        self.assertEqual(self.kinds(warn), ["beyond-envelope"])
        self.assertTrue(any("beyond the fit" in w for w in self.sentences(warn)))

    def test_a_clean_cell_raises_nothing(self):
        fatal, warn = self._flags()
        self.assertEqual((fatal, warn), ([], []))

    def test_every_kind_this_module_can_raise_is_in_the_vocabulary(self):
        """A check that invents a kind is a flag the run-health page silently will not group.

        Exercised through the reports that trigger each gate, not by reading the source.
        """
        triggers = [
            {"traffic__node_channel_util_percent": {"p90": 9.0, "max": 184.0}},
            {"opts": {"scenario": "alpine"}, "ground": None},
            {
                "opts": {"scenario": "alpine"},
                "ground": {"terrain_applied": False, "fixed_geometry": False},
            },
            {"sfpp__silent_losses": 3},
            {"sfpp__audit_checksum_agrees_sets_differ": 2},
            {
                "ground": {
                    "link_calibration_loaded": True,
                    "pairs_beyond_calibration": 812,
                    "calibration_envelope_m": 23200,
                    "terrain_applied": True,
                }
            },
            {"sfpp__servers_requested": 6, "sfpp__servers_placed": 4},
            {"traffic__transmissions": 100, "traffic__queue_drops": 40},
            {"sfpp__misdecodes": 2},
            {"sfpp__decode_failures": 5},
        ]
        raised = set()
        for override in triggers:
            fatal, warn = self._flags(**override)
            raised.update(self.kinds(fatal) + self.kinds(warn))
        self.assertEqual(sorted(raised - set(C.FLAG_KINDS)), [])
        # And every one of those gates actually fired, or the assertion above proves nothing.
        self.assertGreaterEqual(len(raised), 9)


class FourSuccesses(unittest.TestCase):
    def test_unfinished_admin_sessions_are_not_failures_or_observations(self):
        # RED before the fix: the success rate divided by the scheduled sessions, so a censored
        # session read as a failure and the 20-observation floor counted it as an observation.
        admin = {"1": {"sessions": 3, "session_completed": 2, "unfinished": 1}}
        self.assertEqual(C.admin_success_rate(admin), 1.0)
        self.assertEqual(C.admin_scored(admin), 2)
        # Older reports carry no unfinished: scored == scheduled, so they read as before.
        old = {"1": {"sessions": 3, "session_completed": 2}}
        self.assertEqual(C.admin_success_rate(old), round(2 / 3, 4))
        self.assertEqual(C.admin_scored(old), 3)
        self.assertFalse(C._has_denominator([{"metrics": {"admin_scored": 2}}], "admin"))
        self.assertTrue(C._has_denominator([{"metrics": {"admin_scored": 20}}], "admin"))

    def test_admin_is_weighted_by_sessions_not_averaged_over_hops(self):
        # Two hop distances, one with fifty sessions and one with two. Averaging the rates would
        # weight them equally: (1.0 + 0.0) / 2 = 0.5, against the true 50/52.
        rate = C.admin_success_rate(
            {
                "1": {"sessions": 50, "session_completed": 50},
                "5": {"sessions": 2, "session_completed": 0},
            }
        )
        self.assertAlmostEqual(rate, round(50 / 52, 4))

    def test_node_count_comes_from_a_fixed_geometry_scenario(self):
        # Batumi is 92 nodes whatever --nodes said, and recording the request instead has already
        # produced a wrong conclusion here.
        r = report(ground={"fixed_geometry": True, "nodes": 92}, mesh={"nodes": 60})
        self.assertEqual(C.metric(r, "nodes"), 92)

    def test_node_count_falls_back_to_the_built_mesh(self):
        self.assertEqual(C.metric(report(), "nodes"), 60)

    def test_the_block_names_which_measure_it_moved(self):
        # held is flat, DM success is not: the block moved DM and must be ranked and labelled on it.
        block = C.summarise_block(
            [
                report(
                    value=1,
                    dm={
                        "reception": 0.99,
                        "composed": 120,
                        "no_key": 0,
                        "no_addressable_peer": 0,
                    },
                ),
                report(
                    value=2,
                    dm={
                        "reception": 0.42,
                        "composed": 120,
                        "no_key": 0,
                        "no_addressable_peer": 0,
                    },
                ),
            ]
        )
        self.assertEqual(block["moved"], "dm")
        self.assertAlmostEqual(block["effect"]["dm"]["spread"], 0.57, places=6)

    def test_a_missing_measure_does_not_rank_the_block(self):
        # No DM traffic in the run at all: `dm` is null and must not be read as zero.
        block = C.summarise_block(
            [report(value=1, dm=None), report(value=2, dm=None, held=0.9)]
        )
        self.assertEqual(block["moved"], "held")
        self.assertNotIn("dm", block["effect"])


class ThinDenominators(unittest.TestCase):
    """A measure with almost no observations must not decide where a block ranks.

    Two sessions make one failure a 50% swing. Still reported, but it cannot win. MODEL.md.
    """

    def test_two_sessions_cannot_rank_a_block(self):
        block = C.summarise_block(
            [
                report(
                    value=1,
                    admin={"1": {"sessions": 2, "session_completed": 2}},
                    held=0.80,
                ),
                report(
                    value=2,
                    admin={"1": {"sessions": 2, "session_completed": 1}},
                    held=0.81,
                ),
            ]
        )
        self.assertIn("admin", block["thin"])
        self.assertEqual(block["moved"], "held")

    def test_a_real_denominator_can(self):
        block = C.summarise_block(
            [
                report(
                    value=1,
                    admin={"1": {"sessions": 60, "session_completed": 60}},
                    held=0.80,
                ),
                report(
                    value=2,
                    admin={"1": {"sessions": 60, "session_completed": 30}},
                    held=0.81,
                ),
            ]
        )
        self.assertEqual(block["thin"], [])
        self.assertEqual(block["moved"], "admin")

    def test_broadcast_reach_never_needs_a_denominator(self):
        # text is measured over every node of every broadcast; there is no small-sample case.
        block = C.summarise_block(
            [report(value=1, text=0.5), report(value=2, text=0.9)]
        )
        self.assertNotIn("text", block["thin"])


class PriceOfAnArm(unittest.TestCase):
    """An arm that holds delivery flat and moves what it spends has done something."""

    def _block(self, **second):
        return C.summarise_block([report(value="a"), report(value="b", **second)])

    def test_a_flat_arm_that_moves_bytes_is_priced(self):
        # SF-resolve: enum advertises with a fifth of sketch's bytes and delivers the same.
        block = self._block(sfpp__advert_bytes=2538)
        self.assertIsNone(block["moved"])
        self.assertEqual(block["cost"]["metric"], "advert_bytes")
        self.assertAlmostEqual(block["cost"]["ratio"], 12555 / 2538, places=6)

    def test_the_largest_ratio_wins(self):
        block = self._block(sfpp__advert_bytes=12555 * 2, sfpp__sr_bytes=36212 * 5)
        self.assertEqual(block["cost"]["metric"], "sr_bytes")

    def test_an_arm_that_costs_nothing_extra_is_not_priced(self):
        self.assertIsNone(self._block()["cost"])

    def test_a_zero_counter_is_not_a_ratio(self):
        # Dividing by a cell that spent nothing would report an infinite price.
        self.assertIsNone(self._block(sfpp__advert_bytes=0)["cost"])

    def test_the_report_says_what_a_flat_block_moved(self):
        run = write_run(
            os.path.join(tempfile.mkdtemp(), "r"),
            {"B-arm": [report(value="a"), report(value="b", sfpp__advert_bytes=2538)]},
        )
        md = C.markdown(C.collate(run))
        self.assertIn("Moved no delivery measure", md)
        self.assertIn("advert_bytes", md)
        self.assertNotIn("moved no delivery measure: `B-arm`.", md)


class AgainstControl(unittest.TestCase):
    """A cell that names a control is read as a difference from it, not as a bare number."""

    def _cells(self, *values):
        return C.cells_of([report(value=v, text=t, held=h) for v, t, h in values])

    def test_each_arm_is_differenced_against_the_control(self):
        cells = self._cells(("control", 0.700, 0.000), ("archive", 0.742, 0.860))
        C.against_control(cells)
        arm = next(c for c in cells if c["value"] == "archive")
        self.assertAlmostEqual(arm["vs_control"]["text"], 0.042, places=6)
        self.assertAlmostEqual(arm["vs_control"]["held"], 0.860, places=6)

    def test_the_control_keeps_a_row_reading_zero(self):
        # It has to stay visible: a table of differences with the thing differenced away is a table
        # nobody can check.
        cells = self._cells(("control", 0.700, 0.0), ("archive", 0.742, 0.86))
        C.against_control(cells)
        control = next(c for c in cells if c["value"] == "control")
        self.assertEqual(control["vs_control"]["text"], 0.0)

    def test_a_block_without_a_control_is_left_alone(self):
        # The block sweeps have no control arm; their arms are read against each other.
        cells = self._cells(("sketch", 0.7, 0.85), ("enum", 0.7, 0.86))
        C.against_control(cells)
        self.assertNotIn("vs_control", cells[0])

    def test_a_measure_the_control_never_recorded_is_not_differenced(self):
        # A DM figure needs DM traffic; subtracting from a null reads as a loss of the whole value.
        cells = C.cells_of(
            [
                report(value="control", dm=None),
                report(value="archive", dm={"reception": 0.9, "composed": 100}),
            ]
        )
        C.against_control(cells)
        arm = next(c for c in cells if c["value"] == "archive")
        self.assertNotIn("dm", arm["vs_control"])
        self.assertIn("text", arm["vs_control"])


