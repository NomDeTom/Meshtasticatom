"""Outside replay rows carry real remaining hop budgets, not hop_start or null.

Bug 6: build_pooled_v42.py never filled per[src]['entry'], so proxy rows carried
hop_limit null (falling back to the in-world host mode) and tail rows carried
max(hop_start).  The capture's outside rows in the 48 h fit pool have remaining
hop_limit 2.087 mean over their 168,653 hearing rows (observation-weighted); at
the replay's grain (one row per packet) the 16,517 outside packets have per-packet
median remaining hop_limit 3.1292 (p90 6), and the 728 outside sources have median
remaining hop_limit 1.8173 mean.  These constants pin the rebuilt replay's outside
rows to the capture at the same grain within 20 %.
"""

import collections
import json
import statistics
import unittest
from pathlib import Path

REPLAYS = Path(__file__).resolve().parent / "replays"
TOLERANCE = 0.20
CAPTURE_PACKET_HOP_MEAN = 3.1292
CAPTURE_PACKET_HOP_P90 = 6
CAPTURE_SOURCE_MEDIAN_MEAN = 1.8173
POOLED = (
    "v4-2-pooled-0006.json",
    "v4-2b-pooled-0006-all44.json",
    "v4-3-pooled-0006.json",
    "v4-3-pooled-0006-slot1.json",
    "v4-3-pooled-0006-all44.json",
    "v4-3-pooled-0006-all44-slot1.json",
)


def outside_rows(doc):
    return [
        row for row in doc["packets"]
        if row.get("proxy") or row.get("tail") or row.get("synthetic")
        or row.get("hidden_host")
    ]


class OutsideHopLimits(unittest.TestCase):
    def check(self, name, doc):
        rows = outside_rows(doc)
        self.assertTrue(rows, name)
        missing = [row for row in rows if row.get("hop_limit") is None]
        self.assertEqual(missing, [], "%s outside rows without hop_limit" % name)
        values = [int(row["hop_limit"]) for row in rows]
        mean = statistics.mean(values)
        self.assertLessEqual(
            abs(mean / CAPTURE_PACKET_HOP_MEAN - 1.0), TOLERANCE,
            "%s outside hop mean %.3f vs capture packet mean %.4f"
            % (name, mean, CAPTURE_PACKET_HOP_MEAN),
        )
        ordered = sorted(values)
        p90 = ordered[min(len(ordered) - 1, int(round(0.9 * (len(ordered) - 1))))]
        self.assertLessEqual(p90, CAPTURE_PACKET_HOP_P90, "%s outside hop p90" % name)
        by_source = collections.defaultdict(list)
        for row in rows:
            if row.get("source_id"):
                by_source[row["source_id"]].append(int(row["hop_limit"]))
        medians = [
            sorted(vals)[(len(vals) - 1) // 2] for vals in by_source.values()
        ]
        self.assertTrue(medians, name)
        source_mean = statistics.mean(medians)
        self.assertLessEqual(
            abs(source_mean / CAPTURE_SOURCE_MEDIAN_MEAN - 1.0), TOLERANCE,
            "%s outside source-median mean %.3f vs capture %.4f"
            % (name, source_mean, CAPTURE_SOURCE_MEDIAN_MEAN),
        )

    def test_pooled_replays_have_real_outside_hop_limits(self):
        for name in POOLED:
            self.check(name, json.loads((REPLAYS / name).read_text()))

    def test_hidden_host_replays_have_real_outside_hop_limits(self):
        for path in sorted(REPLAYS.glob("v4-3-hidden-hosts-k*-all44-slot1.json")):
            self.check(path.name, json.loads(path.read_text()))


if __name__ == "__main__":
    unittest.main()
