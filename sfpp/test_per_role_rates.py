"""RED first: each role's send rate follows the observed per-sender distribution, deterministically."""

import random
import unittest

from . import campaign as C
from . import mesh as M
from . import traffic as T

HOUR_MS = 3_600_000.0
OBSERVED = {
    "position": {
        "CLIENT": (0.68, 0.17, 1.18, 6.6, 0.294),
        "CLIENT_BASE": (0.75, 0.17, 1.57, 11.2, 0.524),
        "CLIENT_MUTE": (0.47, 0.15, 0.62, 1.5, 0.126),
        "ROUTER": (0.61, 0.08, 0.15, 1.1, 0.077),
        "ROUTER_LATE": (0.67, 0.08, 1.27, 2.0, 0.243),
    },
    "telemetry": {
        "CLIENT": (0.33, 0.15, 0.59, 2.1, 0.093),
        "CLIENT_BASE": (0.39, 0.17, 0.64, 1.4, 0.111),
        "CLIENT_MUTE": (0.26, 0.10, 0.52, 1.7, 0.050),
        "ROUTER": (0.47, 0.17, 0.50, 2.0, 0.140),
        "ROUTER_LATE": (0.49, 0.08, 0.46, 0.6, 0.092),
    },
    "nodeinfo": {
        "CLIENT": (0.98, 0.12, 0.32, 1.7, 0.155),
        "CLIENT_BASE": (0.99, 0.17, 0.33, 0.9, 0.191),
        "CLIENT_MUTE": (0.96, 0.14, 0.32, 0.8, 0.165),
        "ROUTER": (0.98, 0.27, 0.34, 1.9, 0.275),
        "ROUTER_LATE": (0.95, 0.16, 0.33, 0.5, 0.171),
    },
}


def _mesh(nodes=360, seed=11):
    mesh = M.build(M.make_config(), nodes, 20000.0, random.Random(seed), hop_limit=3, profile="2.8")
    for i in range(nodes):
        mesh.nodes[i].role = M.CLIENT
    for i in range(0, nodes, 10):
        mesh.nodes[i].role = M.ROUTER
    return mesh


def _position():
    return next(c for c in T.mix_for_profile("westcoast") if c.name == "position")


class ObservedRoleSpread(unittest.TestCase):
    def test_the_westcoast_profile_carries_the_observed_spread(self):
        mix = {c.name: c for c in T.mix_for_profile("westcoast")}
        for name, table in OBSERVED.items():
            with self.subTest(name=name):
                spread = dict(mix[name].role_spread)
                for role, values in table.items():
                    self.assertEqual(spread[role], values)

    def test_the_assigned_distribution_matches_share_quantiles_and_mean(self):
        mesh = _mesh()
        gen = T.Generator(mesh, random.Random(1), bytes(range(16)), mix=(_position(),))
        for role in ("CLIENT", "ROUTER"):
            with self.subTest(role=role):
                got = gen.role_rate_setup["position"][role]
                share, p50, p90, mx, mean = OBSERVED["position"][role]
                self.assertAlmostEqual(got["share"], share, delta=1.0 / got["nodes"])
                self.assertAlmostEqual(got["p50"], p50)
                self.assertAlmostEqual(got["p90"], p90)
                self.assertAlmostEqual(got["max"], mx)
                self.assertAlmostEqual(got["mean"], mean, places=5)
                self.assertEqual(got["senders"], round(got["share"] * got["nodes"]))

    def test_the_rates_do_not_depend_on_the_seed(self):
        mesh = _mesh()
        one = T.Generator(mesh, random.Random(1), bytes(range(16)), mix=(_position(),))
        two = T.Generator(mesh, random.Random(2), bytes(range(16)), mix=(_position(),))
        self.assertEqual(one.rate_by_node, two.rate_by_node)
        self.assertEqual(one.role_rate_setup, two.role_rate_setup)

    def test_non_senders_get_a_zero_rate(self):
        mesh = _mesh()
        gen = T.Generator(mesh, random.Random(1), bytes(range(16)), mix=(_position(),))
        clients = [i for i, n in enumerate(mesh.nodes) if n.role == M.CLIENT]
        zeros = [i for i in clients if gen.rate_by_node["position"][i] == 0.0]
        setup = gen.role_rate_setup["position"]["CLIENT"]
        self.assertEqual(len(clients) - len(zeros), setup["senders"])

    def test_the_flag_attaches_the_spread_to_the_plain_mix(self):
        opts = C.build_parser(length_defaults="legacy").parse_args(["--observed-per-role-rates"])
        self.assertTrue(opts.observed_per_role_rates)
        position = next(c for c in C.MIX if c.name == "position")
        tuned = C._traffic_class(opts, position)
        self.assertEqual(dict(tuned.role_spread)["CLIENT"], OBSERVED["position"]["CLIENT"])
        self.assertEqual(tuned.per_hour, position.per_hour)

    def test_an_explicit_interval_overrides_the_spread(self):
        opts = C.build_parser(length_defaults="legacy").parse_args(
            ["--observed-per-role-rates", "--position-interval-s", "3600"]
        )
        position = next(c for c in C.MIX if c.name == "position")
        tuned = C._traffic_class(opts, position)
        self.assertEqual(tuned.role_spread, ())
        self.assertAlmostEqual(tuned.per_hour, 1.0)

    def test_originated_counts_are_kept_per_role(self):
        mesh = _mesh()
        gen = T.Generator(mesh, random.Random(7), bytes(range(16)), mix=(_position(),))
        gen.schedule(24 * HOUR_MS)
        mesh.run(24 * HOUR_MS)
        self.assertEqual(
            sum(gen.originated_by_role.get("position", {}).values()),
            gen.originated["position"],
        )
        self.assertEqual(gen.role_counts().get(M.ROUTER, 0), 36)


if __name__ == "__main__":
    unittest.main()
