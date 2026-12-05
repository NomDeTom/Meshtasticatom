"""RED first: each role sends position, telemetry and NodeInfo at its observed frequency."""

import random
import unittest
from types import SimpleNamespace

from . import campaign as C
from . import mesh as M
from . import traffic as T

HOUR_MS = 3_600_000.0


def _mesh(nodes=12, seed=11):
    return M.build(M.make_config(), nodes, 6000.0, random.Random(seed), hop_limit=3, profile="2.8")


class ObservedRoleRates(unittest.TestCase):
    def test_the_westcoast_profile_carries_the_three_broadcast_tables(self):
        mix = {c.name: c for c in T.mix_for_profile("westcoast")}
        for name, expected in (
            ("position", {"CLIENT": 0.294, "CLIENT_BASE": 0.524, "CLIENT_MUTE": 0.126,
                          "ROUTER": 0.077, "ROUTER_LATE": 0.243}),
            ("telemetry", {"CLIENT": 0.093, "CLIENT_BASE": 0.111, "CLIENT_MUTE": 0.050,
                           "ROUTER": 0.140, "ROUTER_LATE": 0.092}),
            ("nodeinfo", {"CLIENT": 0.155, "CLIENT_BASE": 0.191, "CLIENT_MUTE": 0.165,
                          "ROUTER": 0.275, "ROUTER_LATE": 0.171}),
        ):
            with self.subTest(name=name):
                rates = dict(mix[name].role_rates)
                for role, rate in expected.items():
                    self.assertAlmostEqual(rates[role], rate)

    def test_the_generator_uses_the_broadcast_role_rate(self):
        mesh = _mesh()
        mesh.nodes[0].role = M.ROUTER
        mesh.nodes[1].role = M.CLIENT
        mesh.nodes[2].role = M.ROUTER_LATE
        position = next(c for c in T.mix_for_profile("westcoast") if c.name == "position")
        gen = T.Generator(mesh, random.Random(7), bytes(range(16)), mix=(position,))
        self.assertAlmostEqual(gen.class_rate("position", 0), 0.077)
        self.assertAlmostEqual(gen.class_rate("position", 1), 0.294)
        self.assertAlmostEqual(gen.class_rate("position", 2), 0.243)

    def test_the_flag_attaches_the_observed_tables_to_the_plain_mix(self):
        opts = C.build_parser().parse_args(["--observed-per-role-rates"])
        self.assertTrue(opts.observed_per_role_rates)
        position = next(c for c in C.MIX if c.name == "position")
        tuned = C._traffic_class(opts, position)
        rates = dict(tuned.role_rates)
        self.assertAlmostEqual(rates["CLIENT"], 0.294)
        self.assertAlmostEqual(rates["ROUTER"], 0.077)
        self.assertAlmostEqual(tuned.per_hour, position.per_hour)

    def test_an_explicit_interval_overrides_the_observed_rates(self):
        opts = C.build_parser().parse_args(
            ["--observed-per-role-rates", "--position-interval-s", "3600"]
        )
        position = next(c for c in C.MIX if c.name == "position")
        tuned = C._traffic_class(opts, position)
        self.assertEqual(tuned.role_rates, ())
        self.assertAlmostEqual(tuned.per_hour, 1.0)

    def test_originated_counts_are_kept_per_role(self):
        mesh = _mesh()
        mesh.nodes[0].role = M.ROUTER
        mesh.nodes[1].role = M.CLIENT
        position = next(c for c in T.mix_for_profile("westcoast") if c.name == "position")
        gen = T.Generator(mesh, random.Random(7), bytes(range(16)), mix=(position,))
        gen.schedule(24 * HOUR_MS)
        mesh.run(24 * HOUR_MS)
        self.assertEqual(
            sum(gen.originated_by_role.get("position", {}).values()),
            gen.originated["position"],
        )
        self.assertEqual(gen.role_counts().get(M.ROUTER, 0), 1)


if __name__ == "__main__":
    unittest.main()
