"""Central-body inclusion: identify, count, and optionally filter before the mesh is built."""
import random
import unittest
from pathlib import Path

from . import mesh as M
from . import terrain as TR
from .campaign import _central_body, build_parser
from .topology_real import load_topology


def scenario(archive=0):
    return TR.Scenario(
        name="central-test",
        points=[(0, 0), (10, 0), (20, 0), (30, 0), (1000, 1000)],
        antenna_height=[1.5] * 5,
        roles=["ROUTER", "CLIENT", "CLIENT", "CLIENT", "CLIENT"],
        archives=[archive],
        ignore_relays=[[] for _ in range(5)],
        foreign=[{} for _ in range(5)],
        links={
            (0, 1): 0.0, (1, 0): 0.0,
            (1, 2): 0.0, (2, 1): 0.0,
            (2, 3): 0.0, (3, 2): 0.0,
        },
        fixed_geometry=True,
        link_reference_preset="MEDIUM_FAST",
    )


def middle_scenario():
    """The excluded node is in the middle, so reindexing is not the identity."""
    return TR.Scenario(
        name="central-middle",
        points=[(0, 0), (10, 0), (20, 0), (30, 0), (40, 0)],
        antenna_height=[1.5] * 5,
        roles=["ROUTER", "CLIENT", "CLIENT", "CLIENT", "CLIENT"],
        archives=[0],
        ignore_relays=[[] for _ in range(5)],
        foreign=[{} for _ in range(5)],
        links={
            (0, 1): 0.0, (1, 0): 0.0,
            (1, 3): 0.0, (3, 1): 0.0,
            (3, 4): 0.0, (4, 3): 0.0,
        },
        fixed_geometry=True,
        link_reference_preset="MEDIUM_FAST",
    )


def probe(fixture, preset="MEDIUM_FAST"):
    conf = M.make_config(preset=preset)
    TR.apply(conf, fixture)
    return M.build(
        conf,
        len(fixture.points),
        2000.0,
        random.Random(7),
        scenario=fixture,
        terrain=None,
        fixed_links=fixture.links,
        link_reference_preset=fixture.link_reference_preset,
    )


class CentralBodyInclusion(unittest.TestCase):
    def setUp(self):
        self.conf = M.make_config(preset="MEDIUM_FAST")

    def test_central_counts_and_filters(self):
        filtered, meta = _central_body(scenario(), probe(scenario()), "central")
        self.assertEqual(meta["nodes_before"], 5)
        self.assertEqual(meta["nodes_included"], 4)
        self.assertEqual(meta["nodes_excluded"], 1)
        self.assertEqual(meta["excluded_if_central"], [4])
        self.assertEqual(meta["excluded_reasons"], {"4": "isolated"})
        self.assertEqual(len(filtered.points), 4)
        self.assertEqual(len(filtered.roles), 4)
        self.assertEqual(len(filtered.ignore_relays), 4)
        self.assertEqual(filtered.archives, [0])
        self.assertNotIn((3, 4), filtered.links)
        self.assertNotIn((4, 3), filtered.links)

    def test_excluded_middle_node_reindexes_links(self):
        fixture = middle_scenario()
        filtered, meta = _central_body(fixture, probe(fixture), "central")
        self.assertEqual(meta["excluded_if_central"], [2])
        self.assertEqual(filtered.points, [(0, 0), (10, 0), (30, 0), (40, 0)])
        self.assertIn((1, 2), filtered.links)
        self.assertIn((2, 1), filtered.links)
        self.assertIn((2, 3), filtered.links)
        self.assertEqual(meta["min_degree_included"], 1)

    def test_all_keeps_every_node_but_reports(self):
        _, meta = _central_body(scenario(), probe(scenario()), "all")
        self.assertEqual(meta["nodes_before"], 5)
        self.assertEqual(meta["nodes_included"], 5)
        self.assertEqual(meta["nodes_excluded"], 0)
        self.assertEqual(meta["central_body_nodes"], 4)
        self.assertEqual(meta["excluded_if_central"], [4])

    def test_archive_outside_central_body_is_refused(self):
        fixture = scenario(archive=4)
        with self.assertRaises(SystemExit):
            _central_body(fixture, probe(fixture), "central")

    def test_synthetic_world_is_a_noop_not_an_error(self):
        synthetic = TR.Scenario(
            name="synthetic", points=[(0, 0), (1, 0)], antenna_height=[1.5, 1.5]
        )
        kept, meta = _central_body(synthetic, None, "central")
        self.assertIs(kept, synthetic)
        self.assertFalse(meta["applied"])
        self.assertEqual(meta["nodes_included"], 2)

    def test_central_is_the_default(self):
        self.assertEqual(
            build_parser().parse_args([]).topology_inclusion, "central"
        )
        self.assertEqual(
            build_parser().parse_args(["--topology-inclusion", "all"]).topology_inclusion,
            "all",
        )

    def test_a_one_way_link_does_not_keep_a_node(self):
        fixture = scenario()
        fixture.links[(2, 1)] = -100.0
        filtered, meta = _central_body(fixture, probe(fixture), "central")
        self.assertEqual(meta["excluded_if_central"], [2, 3, 4])
        self.assertEqual(filtered.points, [(0, 0), (10, 0)])
        self.assertIn((0, 1), filtered.links)

    def test_below_threshold_links_split_the_body(self):
        fixture = scenario()
        fixture.links[(1, 2)] = -100.0
        fixture.links[(2, 1)] = -100.0
        filtered, meta = _central_body(fixture, probe(fixture), "central")
        self.assertEqual(meta["excluded_if_central"], [2, 3, 4])
        self.assertEqual(len(filtered.points), 2)
        self.assertGreater(meta["components_before"], 1)


    def test_a_one_way_table_is_not_cut_to_one_node(self):
        fixture = scenario()
        fixture.links = {
            (0, 1): 0.0, (1, 2): 0.0, (2, 3): 0.0, (3, 4): 0.0,
        }
        filtered, meta = _central_body(fixture, probe(fixture), "central")
        self.assertTrue(meta["one_way_table"])
        self.assertEqual(meta["link_rule"], "weak")
        self.assertEqual(meta["nodes_included"], 5)
        self.assertFalse(meta["applied"])
        self.assertIn("one-way link table", meta["warning"])
        self.assertEqual(len(filtered.points), 5)

    def test_the_real_364_world_counts(self):
        path = (
            Path(__file__).resolve().parent
            / "worlds"
            / "westcoast-mesh-observed-anon"
            / "westcoast-mesh-observed-anon-topology.json"
        )
        fixture = load_topology(path)
        for preset, included, excluded in (
            ("MEDIUM_FAST", 353, 11),
            ("SHORT_FAST", 249, 115),
        ):
            with self.subTest(preset=preset):
                _, meta = _central_body(fixture, probe(fixture, preset), "central")
                self.assertEqual(meta["nodes_included"], included)
                self.assertEqual(meta["nodes_excluded"], excluded)
                self.assertEqual(meta["components_included"], 1)
                self.assertGreaterEqual(meta["min_degree_included"], 1)


if __name__ == "__main__":
    unittest.main()
