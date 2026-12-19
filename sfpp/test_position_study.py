"""Common position truth, priming to a treatment boundary, and per-pair position freshness."""

import random
import unittest

from . import campaign as C
from . import mesh as M
from . import position_freshness as PF
from .test_stationary_demand import _chain, _position

HOUR_MS = 3_600_000


def _primed_chain(relay_role=M.ROUTER, relay_dedup=True, floor=False, share=1.0, priming=True):
    mesh = _chain(relay_role, floor=floor, relay_dedup=relay_dedup)
    mesh.firmware_position_relay_dedup_share = share
    mesh._priming_active = priming
    return mesh


class Priming(unittest.TestCase):
    def test_nothing_is_dropped_while_priming_and_the_relay_keeps_a_history(self):
        mesh = _primed_chain()
        first = _position(mesh)
        mesh.run(mesh.now + 60_000)
        second = _position(mesh)
        mesh.run(mesh.now + 120_000)
        self.assertIn(first.id, mesh.nodes[2].seen)
        self.assertIn(second.id, mesh.nodes[2].seen)
        self.assertEqual(mesh.stats["position_dedup_drops"], 0)
        self.assertGreaterEqual(mesh.stats["position_dedup_shadow_hits"], 1)
        self.assertEqual(len(mesh.nodes[1].tm_position), 1)

    def test_a_primed_relay_drops_a_repeat_the_moment_priming_ends(self):
        mesh = _primed_chain()
        _position(mesh)
        mesh.run(mesh.now + 60_000)
        mesh.end_priming()
        repeat = _position(mesh)
        mesh.run(mesh.now + 120_000)
        self.assertNotIn(repeat.id, mesh.nodes[2].seen)
        self.assertEqual(mesh.stats["position_dedup_drops"], 1)

    def test_an_unprimed_relay_has_no_history_to_drop_from(self):
        mesh = _primed_chain(priming=False)
        mesh.run(mesh.now + 10)
        _position(mesh)
        mesh.run(mesh.now + 60_000)
        self.assertEqual(len(mesh.nodes[1].tm_position), 1)

    def test_relays_outside_the_enforcing_arm_are_primed_too(self):
        for kwargs in ({"relay_dedup": False}, {"share": 0.0}):
            with self.subTest(kwargs):
                mesh = _primed_chain(**kwargs)
                _position(mesh)
                mesh.run(mesh.now + 60_000)
                self.assertEqual(len(mesh.nodes[1].tm_position), 1)
                mesh.end_priming()
                repeat = _position(mesh)
                mesh.run(mesh.now + 120_000)
                self.assertIn(repeat.id, mesh.nodes[2].seen, "this arm does not enforce")

    def test_a_muted_node_keeps_no_history(self):
        mesh = _primed_chain(relay_role=M.CLIENT_MUTE)
        _position(mesh)
        mesh.run(mesh.now + 60_000)
        self.assertEqual(len(mesh.nodes[1].tm_position), 0)

    def test_the_sender_floor_waits_for_the_boundary_but_remembers_the_priming_send(self):
        for floor in (True, False):
            mesh = _primed_chain(floor=floor)
            _position(mesh, interval_s=900)
            mesh.run(mesh.now + 60_000)
            self.assertIsNotNone(_position(mesh, interval_s=900), "priming never holds a send back")
            mesh.run(mesh.now + 60_000)
            mesh.end_priming()
            held = _position(mesh, interval_s=900)
            self.assertEqual(held is None, floor)

    def test_a_boundary_with_everything_off_changes_nothing(self):
        def run(priming):
            mesh = _primed_chain(relay_dedup=False, floor=False, priming=priming)
            for step in range(6):
                _position(mesh, interval_s=900)
                mesh.run(mesh.now + 300_000)
                if step == 2 and priming:
                    mesh.end_priming()
            mesh.run(mesh.now + 600_000)
            keep = {k: v for k, v in mesh.stats.items() if k != "position_dedup_shadow_hits"}
            return keep, [sorted(n.seen) for n in mesh.nodes]

        self.assertEqual(run(True), run(False))


class BoundaryDigest(unittest.TestCase):
    def _reach_boundary(self, **kwargs):
        mesh = _primed_chain(**kwargs)
        for _ in range(3):
            _position(mesh, interval_s=900)
            mesh.run(mesh.now + 300_000)
        return mesh

    def test_arms_that_differ_only_in_the_treatment_reach_one_digest(self):
        digests = {self._reach_boundary(**kw).state_digest() for kw in (
            {"relay_dedup": True, "floor": True}, {"relay_dedup": False, "floor": False},
            {"share": 0.5, "floor": True}, {"share": 0.0})}
        self.assertEqual(len(digests), 1)

    def test_the_digest_sees_the_clock_a_history_entry_and_a_queued_event(self):
        base = self._reach_boundary().state_digest()
        later = self._reach_boundary()
        later.run(later.now + 1)
        self.assertNotEqual(base, later.state_digest())
        history = self._reach_boundary()
        history.nodes[1].tm_position["x"] = (1, 2)
        self.assertNotEqual(base, history.state_digest())
        queued = self._reach_boundary()
        queued.at(queued.now + 5, lambda: None)
        self.assertNotEqual(base, queued.state_digest())

    def test_a_diverged_pre_boundary_history_is_caught_by_the_group_check(self):
        rows = [dict(world="w", lead="l", seed=7, digest="a"), dict(world="w", lead="l", seed=7, digest="a"),
                dict(world="w", lead="l", seed=11, digest="b")]
        self.assertEqual(PF.check_common_boundary(rows), 2)
        with self.assertRaises(ValueError):
            PF.check_common_boundary(rows + [dict(world="w", lead="l", seed=11, digest="c")])
        with self.assertRaises(ValueError):
            PF.check_common_boundary([dict(world="w", lead="l", seed=7, digest=None)])


class CommonTruth(unittest.TestCase):
    def _cells(self, truth, floor, steps=40):
        mesh = _chain(M.ROUTER, floor=floor, relay_dedup=True)
        mesh.position_truth = truth
        mesh.nodes[0].position_change_share = 0.5
        log = []
        mesh.on_position_truth = lambda key, cell, now, ordinal, changed: log.append((key, ordinal, cell))
        sent = []
        for _ in range(steps):
            packet = _position(mesh, interval_s=900)
            sent.append(packet is not None)
            mesh.run(mesh.now + 60_000)
        return log, sent, mesh

    def test_the_truth_stream_ignores_which_sends_the_floor_held_back(self):
        on, sent_on, _ = self._cells("common", True)
        off, sent_off, _ = self._cells("common", False)
        self.assertEqual(on, off)
        self.assertLess(sum(sent_on), sum(sent_off), "the floor really held sends back")
        self.assertEqual(len(on), 40)

    def test_the_packet_draw_moves_when_sends_are_suppressed(self):
        def cells(floor):
            _, _, mesh = self._cells("packet", floor)
            return mesh.position_cell[0]
        self.assertNotEqual(cells(True), cells(False))

    def test_the_cell_a_packet_carries_is_the_truth_when_it_is_sent(self):
        mesh = _chain(M.ROUTER, relay_dedup=False)
        mesh.position_truth = "common"
        mesh.nodes[0].position_change_share = 1.0
        a = _position(mesh)
        mesh.run(mesh.now + 60_000)
        b = _position(mesh)
        self.assertNotEqual(a.position_cell, b.position_cell)
        self.assertEqual(b.position_cell, mesh.position_truth_cell[0])
        self.assertEqual((a.fix_ms, b.fix_ms), (0.0, 60_000.0))

    def test_default_mode_is_untouched(self):
        mesh = _chain(M.ROUTER)
        self.assertEqual(mesh.position_truth, "packet")
        _position(mesh)
        self.assertEqual(mesh.position_truth_cell, {})


class SilentOverTheWrap(unittest.TestCase):
    """The 6-minute tick is eight bits: a record untouched for 25 h 36 min looks young again."""

    def _second_send(self, gap_ms):
        mesh = _chain(M.ROUTER)
        first = _position(mesh)
        mesh.run(mesh.now + 60_000)
        mesh.run(mesh.now + gap_ms)
        second = _position(mesh)
        mesh.run(mesh.now + 120_000)
        return first, second, mesh

    def test_a_gap_over_the_window_passes(self):
        for hours in (6.5, 12.0, 23.0):
            _, second, mesh = self._second_send(int(hours * HOUR_MS))
            self.assertIn(second.id, mesh.nodes[2].seen, hours)

    def test_a_gap_past_the_ttl_passes_and_one_at_the_wrap_is_dropped_as_the_firmware_does(self):
        _, second, mesh = self._second_send(int(24.5 * HOUR_MS))
        self.assertIn(second.id, mesh.nodes[2].seen, "expired by the 24 h TTL")
        _, second, mesh = self._second_send(int(25.7 * HOUR_MS))
        self.assertNotIn(second.id, mesh.nodes[2].seen, "tick difference wrapped to a few ticks")
        _, second, mesh = self._second_send(int(26.5 * HOUR_MS))
        self.assertNotIn(second.id, mesh.nodes[2].seen, "still inside the wrapped 6 h window")
        _, second, mesh = self._second_send(int(32 * HOUR_MS))
        self.assertIn(second.id, mesh.nodes[2].seen, "wrapped difference now over the window")


class Freshness(unittest.TestCase):
    def _tracker(self):
        t = PF.PositionFreshness([0, 1, 2, 3], {"weak": [3]}, check_every_s=900)
        for key in ("a", "b"):
            t.on_truth(key, 10, 0.0, 1, True)
        t.on_received(0, "a", 10, 0.0, 1000.0)
        t.on_received(1, "a", 10, 0.0, 2000.0)
        return t

    def test_pairs_split_into_pre_existing_joined_and_never_reached(self):
        t = self._tracker()
        t.start_measurement(10_000.0)
        t.on_received(2, "a", 10, 0.0, 400_000.0)
        t.finish(900_000.0)
        out = t.report()["strata"]["all"]
        self.assertEqual((out["pairs"], out["pairs_pre_existing"], out["pairs_joined"]), (8, 2, 1))
        self.assertEqual(out["pairs_never_reached"], 5)
        self.assertEqual(out["first_fix_delay_s"]["n"], 1)
        self.assertAlmostEqual(out["first_fix_delay_s"]["p50"], 390.0, places=3)

    def test_age_runs_from_the_fix_time_and_missing_fixes_stay_in_the_denominator(self):
        t = self._tracker()
        t.start_measurement(0.0)
        t.on_received(0, "b", 10, 3_600_000.0, 3_650_000.0)  # a 1 h old fix
        t.check(4_000_000.0)
        out = t.report()["strata"]["all"]
        # fixes held: (0,a) 4000 s old, (1,a) 4000 s old, (0,b) 400 s old; 8 pairs in all
        self.assertEqual(out["pair_checks"], 8)
        self.assertAlmostEqual(out["missing_fix_share"], 5 / 8)
        self.assertAlmostEqual(out["young_share"]["900"], 1 / 8)
        self.assertAlmostEqual(out["young_share"]["21600"], 3 / 8)
        self.assertAlmostEqual(out["young_share"]["86400"], 3 / 8)

    def test_a_stale_arrival_does_not_age_a_newer_fix(self):
        t = PF.PositionFreshness([0])
        t.on_truth("a", 1, 0.0, 1, True)
        t.on_received(0, "a", 1, 5000.0, 6000.0)
        t.on_received(0, "a", 1, 1000.0, 7000.0)
        self.assertEqual(t.fixes[0]["a"], 5000.0)

    def test_changed_positions_report_delay_and_right_censoring_by_stratum(self):
        t = self._tracker()
        t.start_measurement(0.0)
        t.on_truth("a", 99, 100_000.0, 2, True)
        t.on_received(0, "a", 99, 100_000.0, 160_000.0)
        t.on_received(1, "a", 10, 0.0, 170_000.0)  # an old fix does not satisfy the change
        t.finish(900_000.0)
        report = t.report()["strata"]
        self.assertEqual(report["all"]["changes"]["events"], 1)
        self.assertEqual(report["all"]["changes"]["pair_events"], 4)
        self.assertEqual(report["all"]["changes"]["delivered"], 1)
        self.assertEqual(report["all"]["changes"]["censored"], 3)
        self.assertEqual(report["all"]["changes"]["delay_s"]["p50"], 60.0)
        self.assertEqual(report["weak"]["changes"]["censored"], 1)
        self.assertEqual(report["weak"]["pairs"], 2)

    def test_an_intermittent_origin_is_counted_from_its_first_candidate(self):
        t = PF.PositionFreshness([0, 1])
        t.start_measurement(0.0)
        t.check(900_000.0)
        self.assertEqual(t.report()["strata"]["all"]["pair_checks"], 0)
        t.on_truth("late", 1, 1_000_000.0, 1, False)
        t.check(1_800_000.0)
        self.assertEqual(t.report()["strata"]["all"]["pair_checks"], 2)

    def test_the_reserved_stratum_name_is_refused(self):
        with self.assertRaises(ValueError):
            PF.PositionFreshness([0], {"all": [0]})


def _campaign(extra, hours=0.4):
    opts = C.build_parser(length_defaults="legacy").parse_args([
        "--nodes", "6", "--area", "1500", "--min-dist", "10", "--servers", "1",
        "--protocol", "none", "--hours", str(hours), "--no-charts",
        "--preset", "SHORT_FAST", "--region", "US", *extra])
    return C.Campaign(opts, 7)


class CampaignWiring(unittest.TestCase):
    def test_defaults_leave_a_run_without_the_new_blocks(self):
        parse = C.build_parser(length_defaults="legacy").parse_args
        opts = parse([])
        self.assertEqual((opts.position_truth, opts.position_priming, opts.position_freshness),
                         ("packet", False, False))
        c = _campaign([], 0.1)
        self.addCleanup(c.close)
        report = c.run()
        for key in ("treatment_boundary", "position_freshness"):
            self.assertNotIn(key, report)
        for key in ("position_truth", "position_priming", "position_freshness", "position_freshness_check_s"):
            self.assertNotIn(key, report["opts"])

    def test_freshness_needs_the_common_truth_and_priming_needs_a_warm_up(self):
        with self.assertRaises(ValueError):
            _campaign(["--position-freshness"])
        with self.assertRaises(ValueError):
            _campaign(["--position-priming"])

    def test_a_primed_run_records_one_boundary_and_a_freshness_report(self):
        c = _campaign(["--position-truth", "common", "--position-priming", "--position-freshness",
                       "--warmup-hours", "0.1", "--position-freshness-check-s", "300"])
        self.addCleanup(c.close)
        report = c.run()
        boundary = report["treatment_boundary"]
        self.assertEqual(boundary["ms"], 360_000.0)
        self.assertTrue(boundary["primed"])
        self.assertEqual(len(boundary["digest"]), 64)
        fresh = report["position_freshness"]
        self.assertEqual(fresh["measure_start_ms"], 360_000.0)
        self.assertEqual(fresh["checks"], 3)
        self.assertGreater(fresh["origins"], 0)
        self.assertEqual(set(fresh["strata"]), {"all", "weak"})
        self.assertFalse(c.mesh._priming_active)

    def test_arms_differing_in_dedup_and_floor_share_the_boundary_digest(self):
        digests = set()
        for arm in (["--position-relay-dedup", "--position-floor"],
                    ["--no-position-relay-dedup", "--no-position-floor"],
                    ["--position-relay-dedup", "--position-relay-dedup-share", "0.5", "--no-position-floor"]):
            c = _campaign(["--position-priming", "--warmup-hours", "0.1", *arm])
            self.addCleanup(c.close)
            digests.add(c.run()["treatment_boundary"]["digest"])
        self.assertEqual(len(digests), 1)


if __name__ == "__main__":
    unittest.main()
