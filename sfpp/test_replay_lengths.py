"""Measured class lengths in the pooled replays, including the outside rows.

The old pooled-replay builder wrote the hard-coded class FALLBACK lengths (NodeInfo 40 B,
text 47 B) into every row, so proxy and tail frames were far shorter than the capture.
The capture's decoded MediumFast Data lengths over the 48 h fit pool (2026-12-03, 12-06,
12-08..13, 00:00-06:00 UTC) average 25.796 B position, 144.736 B nodeinfo, 18.150 B
telemetry and 32.498 B text.  These constants pin the replay's outside class means to
those capture means within 2 %.
"""

import json
import statistics
import unittest
from pathlib import Path

REPLAYS = Path(__file__).resolve().parent / "replays"
TOLERANCE = 0.02
CAPTURE_CLASS_MEANS = {
    3: ("position", 25.796),
    4: ("nodeinfo", 144.736),
    67: ("telemetry", 18.150),
    1: ("text", 32.498),
}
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


class OutsideClassLengths(unittest.TestCase):
    def check_outside(self, name, doc):
        rows = outside_rows(doc)
        self.assertTrue(rows, name)
        for portnum, (label, capture_mean) in CAPTURE_CLASS_MEANS.items():
            lengths = [row["length"] for row in rows if int(row["portnum"]) == portnum]
            self.assertTrue(lengths, (name, label))
            got = statistics.mean(lengths)
            self.assertLessEqual(
                abs(got / capture_mean - 1.0), TOLERANCE,
                "%s %s outside mean %.2f B vs capture %.3f B"
                % (name, label, got, capture_mean),
            )

    def test_pooled_replays_match_the_capture_class_means(self):
        for name in POOLED:
            doc = json.loads((REPLAYS / name).read_text())
            self.check_outside(name, doc)

    def test_hidden_host_replays_match_the_capture_class_means(self):
        for path in sorted(REPLAYS.glob("v4-3-hidden-hosts-k*-all44-slot1.json")):
            doc = json.loads(path.read_text())
            self.check_outside(path.name, doc)


if __name__ == "__main__":
    unittest.main()
