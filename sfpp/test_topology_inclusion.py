"""Central-body inclusion: identify, count, and optionally filter before the mesh is built."""
import unittest

from . import mesh as M
from . import terrain as TR
from .campaign import _central_body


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


class CentralBodyInclusion(unittest.TestCase):
    def setUp(self):
        self.conf = M.make_config(preset="MEDIUM_FAST")

    def test_central_counts_and_filters(self):
        filtered, meta = _central_body(scenario(), self.conf, "central")
        self.assertEqual(meta["nodes_before"], 5)
        self.assertEqual(meta["nodes_included"], 4)
        self.assertEqual(meta["nodes_excluded"], 1)
        self.assertEqual(meta["excluded_if_central"], [4])
        self.assertEqual(len(filtered.points), 4)
        self.assertEqual(len(filtered.roles), 4)
        self.assertEqual(len(filtered.ignore_relays), 4)
        self.assertEqual(filtered.archives, [0])
        self.assertNotIn((3, 4), filtered.links)
        self.assertNotIn((4, 3), filtered.links)

    def test_all_keeps_every_node_but_reports(self):
        meta = _central_body(scenario(), self.conf, "all")
        self.assertEqual(meta["nodes_before"], 5)
        self.assertEqual(meta["nodes_included"], 5)
        self.assertEqual(meta["nodes_excluded"], 0)
        self.assertEqual(meta["central_body_nodes"], 4)

    def test_archive_outside_central_body_is_refused(self):
        with self.assertRaises(SystemExit):
            _central_body(scenario(archive=4), self.conf, "central")

    def test_central_requires_explicit_links(self):
        synthetic = TR.Scenario(name="synthetic", points=[(0, 0), (1, 0)], antenna_height=[1.5, 1.5])
        with self.assertRaises(SystemExit):
            _central_body(synthetic, self.conf, "central")


if __name__ == "__main__":
    unittest.main()
