"""Exact busy-time union: nested frames must not lose the longer frame's prefix (bug 15)."""

import random
import unittest

from . import campaign as C
from . import mesh as M


def merge_union(intervals):
    """Independent oracle: sort by start and merge overlapping intervals."""
    total = 0.0
    cur = None
    for start, end in sorted(intervals):
        if cur is None or start > cur[1]:
            if cur is not None:
                total += cur[1] - cur[0]
            cur = [start, end]
        else:
            cur[1] = max(cur[1], end)
    if cur is not None:
        total += cur[1] - cur[0]
    return total


def _exact_channel(history_ms=40000.0):
    return M.RadioChannel(busy_union=True, history_ms=history_ms)


def _mesh(**kwargs):
    conf = M.make_config(preset="MEDIUM_FAST", region="US")
    return M.build(
        conf, 2, 2000.0, random.Random(1), min_dist=10.0,
        fixed_links={(0, 1): 20.0, (1, 0): 20.0}, **kwargs
    )


class BusyUnionScenarios(unittest.TestCase):
    def test_the_reviewer_nested_case_gives_150_ms(self):
        ch = _exact_channel()
        first = ch.sense_busy(50.0, 100.0)
        second = ch.sense_busy(0.0, 150.0)
        self.assertEqual(first, 50.0)
        self.assertEqual(second, 100.0)
        self.assertEqual(sum(ch.util_ring), 150.0)

    def test_legacy_channel_keeps_the_old_latest_end_behaviour(self):
        ch = M.RadioChannel()
        self.assertEqual(ch.sense_busy(50.0, 100.0), 50.0)
        self.assertEqual(ch.sense_busy(0.0, 150.0), 50.0)
        self.assertEqual(sum(ch.util_ring), 100.0)

    def test_interval_shapes_match_the_sorted_merge(self):
        shapes = {
            "disjoint": [(0, 50), (100, 150)],
            "adjacent": [(0, 50), (50, 100)],
            "duplicate": [(0, 50), (0, 50)],
            "partial": [(0, 100), (50, 150)],
            "nested": [(50, 100), (0, 150)],
            "nested-reverse": [(0, 150), (50, 100)],
            "equal-end": [(0, 100), (50, 100)],
            "long-over-shorts": [(10, 20), (30, 40), (50, 60), (0, 100)],
        }
        for name, intervals in shapes.items():
            with self.subTest(shape=name):
                ch = _exact_channel()
                for start, end in intervals:
                    ch.sense_busy(start, end)
                self.assertEqual(sum(ch.util_ring), merge_union(intervals))

    def test_a_frame_spanning_buckets_credits_each_millisecond_to_its_bucket(self):
        ch = _exact_channel()
        ch.sense_busy(5000.0, 15000.0)
        self.assertEqual(ch.util_ring[:3], [5000.0, 5000.0, 0.0])
        ch = _exact_channel()
        ch.sense_busy(12000.0, 13000.0)
        ch.sense_busy(8000.0, 14000.0)
        self.assertEqual(ch.util_ring[:3], [2000.0, 4000.0, 0.0])
        self.assertEqual(sum(ch.util_ring), merge_union([(12000, 13000), (8000, 14000)]))

    def test_nested_frame_after_bucket_rollover_still_unions(self):
        ch = _exact_channel()
        ch.sense_busy(5000.0, 12000.0)
        ch.sense_busy(20500.0, 21000.0)
        ch.sense_busy(4000.0, 13000.0)
        self.assertEqual(sum(ch.util_ring),
                         merge_union([(5000, 12000), (20500, 21000), (4000, 13000)]))

    def test_category_credit_partitions_the_union(self):
        ch = _exact_channel()
        ch.sense_busy(50.0, 100.0, kind="rx_first")
        ch.sense_busy(0.0, 150.0, kind="rx_dup")
        self.assertEqual(sum(ch.util_ring), 150.0)
        self.assertEqual(sum(ch.util_cat["rx_first"]), 50.0)
        self.assertEqual(sum(ch.util_cat["rx_dup"]), 100.0)
        self.assertEqual(sum(sum(ring) for ring in ch.util_cat.values()), 150.0)

    def test_bounded_history_drops_old_intervals(self):
        ch = _exact_channel(history_ms=1000.0)
        ch.sense_busy(0.0, 100.0)
        ch.sense_busy(2000.0, 2100.0)
        self.assertEqual(len(ch._busy_intervals), 1)
        self.assertEqual(ch._busy_intervals[0][0], 2000.0)
        ch.sense_busy(2050.0, 2200.0)
        self.assertEqual(sum(ch.util_ring),
                         merge_union([(0, 100), (2000, 2100), (2050, 2200)]))

    def test_node_channel_a_uses_the_same_exact_union_and_categories(self):
        mesh = _mesh(busy_union="exact")
        node = mesh.nodes[1]
        node.sense_busy(0.0, 5000.0, kind="rx_first")
        node.sense_busy(4000.0, 9000.0, kind="rx_dup")
        self.assertEqual(sum(node.util_ring), 9000.0)
        self.assertEqual(sum(node.util_cat["rx_first"]), 5000.0)
        self.assertEqual(sum(node.util_cat["rx_dup"]), 4000.0)
        self.assertEqual(node.channel_utilization_percent(9000.0),
                         9000.0 / 60000.0 * 100.0)

    def test_node_default_is_exact(self):
        mesh = _mesh()
        node = mesh.nodes[1]
        self.assertEqual(node.sense_busy(50.0, 100.0), 50.0)
        self.assertEqual(node.sense_busy(0.0, 150.0), 100.0)
        self.assertEqual(sum(node.util_ring), 150.0)

    def test_node_legacy_mode_keeps_the_latest_end_rule(self):
        mesh = _mesh(busy_union="legacy")
        node = mesh.nodes[1]
        self.assertEqual(node.sense_busy(50.0, 100.0), 50.0)
        self.assertEqual(node.sense_busy(0.0, 150.0), 50.0)
        self.assertEqual(sum(node.util_ring), 100.0)

    def test_the_cli_and_build_accept_the_flag(self):
        opts = C.build_parser(length_defaults="legacy").parse_args([])
        self.assertEqual(opts.busy_union, "exact")
        opts = C.build_parser(length_defaults="legacy").parse_args(["--busy-union", "legacy"])
        self.assertEqual(opts.busy_union, "legacy")
        self.assertEqual(_mesh(busy_union="exact").busy_union, "exact")
        with self.assertRaises(ValueError):
            _mesh(busy_union="bogus")


if __name__ == "__main__":
    unittest.main()
