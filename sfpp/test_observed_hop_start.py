"""RED first: the configured base + HopScaling produces the hop_start matrix; the matrix is the target."""

import collections
import random
import unittest

from . import campaign as C
from . import mesh as M


def _build(nodes=1000, seed=11, profile="2.8"):
    return M.build(
        M.make_config(), nodes, 30000.0, random.Random(seed), hop_limit=3,
        profile=profile, hop_spread=True, hop_assign="observed",
    )


class ConfiguredHopBase(unittest.TestCase):
    def test_the_inferred_base_is_role_specific_and_from_the_maxima(self):
        self.assertEqual(
            M.OBSERVED_CONFIGURED_HOP_BASE[M.CLIENT],
            ((3, 18.9), (4, 13.6), (5, 16.4), (6, 8.6), (7, 42.5)),
        )
        self.assertEqual(
            M.OBSERVED_CONFIGURED_HOP_BASE[M.ROUTER_LATE],
            ((3, 16.1), (5, 12.9), (6, 3.2), (7, 67.8)),
        )

    def test_the_configured_base_is_deterministic_and_follows_the_role_input(self):
        one = _build(seed=1)
        two = _build(seed=2)
        self.assertEqual(one.node_hop_limit, two.node_hop_limit)
        self.assertAlmostEqual(one.configured_hop_base_setup["negative_drop_rate"], 0.216)
        self.assertEqual(one.configured_hop_base_setup["target_nodes"], 80)
        role_rows = [v for v in one.configured_hop_base_setup.values() if isinstance(v, dict) and "assigned" in v]
        self.assertTrue(role_rows)
        self.assertEqual(sum(v["nodes"] for v in role_rows), 1000)
        for row in role_rows:
            self.assertEqual(sum(row["assigned"].values()), row["nodes"])

    def test_a_broadcast_takes_the_recommendation_and_a_directed_packet_keeps_the_base(self):
        mesh = _build(nodes=200, profile="2.8")
        node = 0
        peer = 1
        mesh.note_heard(node, peer)
        mesh.nodes[node].required_hop = 2
        base = mesh.node_hop_limit[node]
        self.assertGreater(base, 2)
        broadcast = mesh.originate(node, 3, 20, kind="position")
        self.assertEqual(broadcast.hop_start, 2)
        directed = mesh.originate(
            node, M.TRACEROUTE_PORTNUM, 20, kind="traceroute", destination=peer
        )
        self.assertEqual(directed.hop_start, base)

    def test_neighbourinfo_finds_its_matrix_row(self):
        values, n, source, confidence = M._hop_distribution("CLIENT", "neighbourinfo")
        self.assertEqual(source, "row")
        self.assertEqual(n, 46)
        self.assertIn(3, values)
        self.assertAlmostEqual(values[3], 0.565, places=3)
        self.assertAlmostEqual(values[4], 0.196, places=3)

    def test_the_matrix_is_the_validation_target(self):
        self.assertEqual(
            M.OBSERVED_HOP_START_MATRIX[("ROUTER", "position")][1],
            {3: 59.6, 5: 10.6, 6: 2.1, 7: 27.7},
        )
        self.assertEqual(M.HOP_START_CLASS["nodeinfo_reply"], "nodeinfo")
        self.assertEqual(M.HOP_START_CLASS["traceroute_reply"], "traceroute")
        self.assertEqual(M.HOP_START_CLASS.get("text", "other"), "other")

    def test_the_parser_keeps_the_hop_experiment_opt_in(self):
        # The hearing-hop matrix did not pass its acceptance test, so the hop base is opt-in;
        # the observed per-role intervals are the default.
        opts = C.build_parser().parse_args([])
        self.assertEqual(opts.hop_assign, "centrality")
        self.assertEqual(opts.hop_target_nodes, M.HopScaling.TARGET_AFFECTED_NODES)
        self.assertTrue(opts.observed_per_role_rates)
        observed = C.build_parser().parse_args(["--hop-assign", "observed"])
        self.assertEqual(observed.hop_assign, "observed")

    def test_the_opt_out_restores_the_old_base(self):
        opts = C.build_parser().parse_args(
            ["--no-observed-per-role-rates", "--hop-assign", "centrality"]
        )
        self.assertFalse(opts.observed_per_role_rates)
        self.assertEqual(opts.hop_assign, "centrality")


if __name__ == "__main__":
    unittest.main()
