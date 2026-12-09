"""The proxy-cluster builder: proxies on a parent, observer false, no relaying, no intra-cluster links."""

import unittest

from . import build_proxy_clusters as B


def world():
    return {
        "nodes": [
            {"index": 0, "role": "ROUTER", "observer": True, "x": 0.0, "y": 0.0},
            {"index": 1, "role": "CLIENT", "observer": False, "x": 1.0, "y": 0.0},
            {"index": 2, "role": "CLIENT", "observer": False, "x": 2.0, "y": 0.0},
        ],
        "links": [
            {"a": 0, "b": 1, "snr": 5.0},
            {"a": 1, "b": 0, "snr": 5.0},
            {"a": 1, "b": 2, "snr": 2.0},
            {"a": 2, "b": 1, "snr": 2.0},
        ],
    }


class Build(unittest.TestCase):
    def test_every_proxy_is_a_non_relaying_observer_false_node(self):
        for placement in ("near", "far"):
            out = B.build_proxy_world(
                world(), placement=placement, scale=1.0, roles="census",
                near_weights={0: 1}, count_1x=3,
            )
            proxies = [n for n in out["nodes"] if n.get("position_source") == "proxy"]
            self.assertEqual(len(proxies), 3)
            for node in proxies:
                self.assertFalse(node["observer"])
                self.assertEqual(node["rebroadcast_mode"], "NONE")
            self.assertEqual(
                B.assert_no_proxy_relays(out),
                {"proxies": 3, "relaying": 0, "observer_true": 0},
            )

    def test_no_intra_cluster_links(self):
        out = B.build_proxy_world(
            world(), placement="far", scale=1.0, roles="mute",
            near_weights={0: 1}, count_1x=3,
        )
        proxies = [n for n in out["nodes"] if n.get("position_source") == "proxy"]
        pset = {n["index"] for n in proxies}
        for link in out["links"]:
            if link["a"] in pset and link["b"] in pset:
                self.fail("intra-cluster link")
        for node in proxies:
            others = {
                l["b"] if l["a"] == node["index"] else l["a"]
                for l in out["links"] if node["index"] in (l["a"], l["b"])
            }
            self.assertNotIn(node["proxy_parent"], others)

    def test_far_rank_prefers_more_hops_then_lower_degree(self):
        self.assertEqual(B.far_parent_order(world(), observers=[0]), [2, 1])

    def test_distribute_uses_largest_remainder(self):
        got = B.distribute(10, {0: 3, 1: 1, 2: 0})
        self.assertEqual(sum(got.values()), 10)
        self.assertEqual(got[2], 0)
        self.assertGreater(got[0], got[1])


if __name__ == "__main__":
    unittest.main()
