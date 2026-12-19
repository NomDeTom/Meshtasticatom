"""Deep review Test 2, controlled cases: a stationary sender's repeats, on a chain whose middle node
is the only relay between the sender and the listener.

Relay-side dedup must drop a fresh-ID repeat without cancelling the first report's pending relay;
the sender-side floor must refuse the repeat before it reaches the air, so the relay has nothing to
drop. A moving sender is never held by the floor.
"""

import json
import random
import unittest
from pathlib import Path

from . import campaign as C
from . import mesh as M

ROLES = (M.ROUTER, M.ROUTER_LATE, M.CLIENT)


def _chain(relay_role, floor=False, relay_dedup=True):
    """Nodes 0 - 1 - 2 on a line: 0 is heard only by 1, and 2 hears only 1."""
    conf = M.make_config(preset="MEDIUM_FAST", region="US", shadowing=False)
    mesh = M.build(
        conf, 3, 8000.0, random.Random(4242), hop_limit=3, topology="line", hop_spread=False,
        firmware_position_relay_dedup=relay_dedup, firmware_position_relay_dedup_share=1.0,
        position_dedup_order="firmware", firmware_position_floor=floor,
    )
    assert sorted(mesh.neighbours[0]) == [1] and sorted(mesh.neighbours[2]) == [1]
    mesh.nodes[1].role = relay_role
    return mesh


def _position(mesh, interval_s=None):
    return mesh.originate(0, M.POSITION_PORTNUM, 20, kind="position", payload=b"x",
                          position_interval_s=interval_s)


class SoleRelayKeepsTheFirstReport(unittest.TestCase):
    def test_a_fresh_id_repeat_queued_behind_the_first_never_cancels_it(self):
        for role in ROLES:
            mesh = _chain(role)
            first = _position(mesh)
            mesh.run(mesh.now + 400)
            second = _position(mesh)
            mesh.run(mesh.now + 120_000)
            self.assertIn(first.id, mesh.nodes[2].seen, role)
            self.assertNotIn(second.id, mesh.nodes[2].seen, role)
            self.assertEqual(mesh.stats["position_dedup_drops"], 1, role)

    def test_a_repeat_a_minute_later_is_dropped_at_the_relay_not_at_the_sender(self):
        for role in ROLES:
            mesh = _chain(role)
            first = _position(mesh)
            mesh.run(mesh.now + 60_000)
            second = _position(mesh)
            self.assertIsNotNone(second, "relay-side dedup alone must not stop the sender")
            mesh.run(mesh.now + 120_000)
            self.assertIn(first.id, mesh.nodes[2].seen, role)
            self.assertEqual(mesh.stats["position_dedup_drops"], 1, role)
            self.assertEqual(mesh.stats["position_floor_suppressed"], 0, role)

    def test_without_relay_dedup_the_listener_gets_both_reports(self):
        mesh = _chain(M.ROUTER, relay_dedup=False)
        first = _position(mesh)
        mesh.run(mesh.now + 60_000)
        second = _position(mesh)
        mesh.run(mesh.now + 120_000)
        self.assertIn(first.id, mesh.nodes[2].seen)
        self.assertIn(second.id, mesh.nodes[2].seen)


class SenderFloor(unittest.TestCase):
    def test_the_floor_refuses_an_unchanged_repeat_before_the_air(self):
        for role in ROLES:
            mesh = _chain(role, floor=True)
            first = _position(mesh, interval_s=900)
            mesh.run(mesh.now + 60_000)
            second = _position(mesh, interval_s=900)
            mesh.run(mesh.now + 120_000)
            self.assertIsNone(second, role)
            self.assertEqual(mesh.stats["position_floor_suppressed"], 1, role)
            self.assertEqual(mesh.stats["position_dedup_drops"], 0, "the relay had nothing to drop")
            self.assertIn(first.id, mesh.nodes[2].seen, role)

    def test_an_unchanged_sender_is_held_past_its_own_interval(self):
        mesh = _chain(M.ROUTER, floor=True)
        _position(mesh, interval_s=60)
        mesh.run(mesh.now + 120_000)
        self.assertIsNone(_position(mesh, interval_s=60), "stationary floor is longer than 60 s")

    def test_a_moving_sender_goes_out_at_its_own_interval(self):
        mesh = _chain(M.ROUTER, floor=True)
        _position(mesh, interval_s=60)
        mesh.run(mesh.now + 120_000)
        mesh.nodes[0].x += 500.0
        moved = _position(mesh, interval_s=60)
        self.assertIsNotNone(moved)
        mesh.run(mesh.now + 120_000)
        self.assertIn(moved.id, mesh.nodes[2].seen)


class LongTrialSpec(unittest.TestCase):
    def test_floor_arms_differ_only_by_the_floor_and_run_36_hours_without_a_replay(self):
        root = Path(__file__).resolve().parent / "campaigns"
        spec = json.loads((root / "v44m-test2-stationary.json").read_text())
        parser = C.build_parser(length_defaults="legacy")
        for cell, flags in spec["cells"].items():
            for lead in ("packet-m150-s100", "presence-m200-s100"):
                on = vars(parser.parse_args(spec["base"] + flags + spec["arms"][f"{lead}-floor-on"]))
                off = vars(parser.parse_args(spec["base"] + flags + spec["arms"][f"{lead}-floor-off"]))
                self.assertEqual({k for k in on if on[k] != off[k]}, {"position_floor"})
                self.assertTrue(on["position_floor"])
                self.assertEqual(on["hours"], 36.0)
                self.assertEqual(on["warmup_hours"], 6.0)
                self.assertIsNone(on["replay"])
                self.assertEqual(on["position_relay_dedup"], cell == "v44m-dd-r1")
        self.assertLessEqual(len(spec["cells"]) * len(spec["arms"]) * len(spec["seeds"]), 256)


if __name__ == "__main__":
    unittest.main()
