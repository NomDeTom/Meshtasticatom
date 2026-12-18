"""Periodic interval helpers return seconds and honour explicit overrides first."""

import random
import unittest

from . import mesh as M
from . import traffic as T


def _mesh(role=M.ROUTER):
    conf = M.make_config(preset="MEDIUM_FAST", region="US")
    mesh = M.build(conf, 4, 3000.0, random.Random(1), min_dist=10.0)
    mesh.nodes[0].role = role
    return mesh


def _gen(mesh, interval_s=None, units="firmware"):
    return T.Generator(
        mesh, random.Random(1), b"x" * 32,
        broadcast_interval_s=interval_s, interval_units=units,
    )


class IntervalUnits(unittest.TestCase):
    def test_router_default_position_and_telemetry_intervals_are_seconds(self):
        gen = _gen(_mesh())
        self.assertEqual(gen.position_interval_s(0), 43200.0)
        self.assertEqual(gen.telemetry_interval_s(0), 43200.0)

    def test_explicit_override_wins_over_router_defaults(self):
        gen = _gen(_mesh(), interval_s=43200.0)
        self.assertEqual(gen.position_interval_s(0), 43200.0)
        self.assertEqual(gen.telemetry_interval_s(0), 43200.0)
        gen = _gen(_mesh(), interval_s=7200.0)
        self.assertEqual(gen.position_interval_s(0), 43200.0)
        self.assertEqual(gen.telemetry_interval_s(0), 7200.0)

    def test_moved_router_uses_the_configured_interval_not_twelve_seconds(self):
        mesh = M.build(
            M.make_config(preset="MEDIUM_FAST", region="US"), 4, 3000.0,
            random.Random(1), min_dist=10.0, position_dedup_order="off",
        )
        mesh.nodes[0].role = M.ROUTER
        gen = _gen(mesh)
        mesh.now = 0.0
        first = mesh.originate(
            0, T.POSITION_APP, 20, kind="position",
            position_interval_s=gen.position_interval_s(0),
        )
        self.assertIsNotNone(first)
        mesh.nodes[0].x += 500.0
        mesh.now = 60_000.0
        second = mesh.originate(
            0, T.POSITION_APP, 20, kind="position",
            position_interval_s=gen.position_interval_s(0),
        )
        self.assertIsNone(second)

    def test_default_off_keeps_the_legacy_helper(self):
        gen = _gen(_mesh(), interval_s=43200.0, units="off")
        self.assertEqual(gen.position_interval_s(0), 43200.0)
        self.assertEqual(gen.telemetry_interval_s(0), 12.0)


if __name__ == "__main__":
    unittest.main()
