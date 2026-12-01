"""The firmware's row-age rule: a per-row margin at the far edge and rows with no reference.

Hand-computed from SfppStore's rowWithinWindow, trimCanonByRetention and enforceRowCap.
"""

import unittest

from . import bench

NOW_MS = 100_000_000.0
WINDOW_MS = 86_400_000.0
MARGIN_MS = 300_000.0
# An object near the far edge inside the global margin but outside the row's own.


def _campaign(*flags):
    return bench._campaign(
        "enum",
        "SHORT_FAST",
        0.1,
        1,
        60,
        extra=[
            "--mvp",
            "--advert-arm",
            "W",
            "--window-hours",
            "24",
            "--object-time",
            "stamped",
            *flags,
        ],
    )


class RowAge(unittest.TestCase):
    def setUp(self):
        self.c = _campaign()
        self.c.mesh.now = NOW_MS
        self.server = next(iter(self.c.servers.values()))
        self.bounds = self.c._window_bounds()

    def tearDown(self):
        self.c.close()

    def _object(self, stamp, margin=0, has_reference=True):
        obj = self.c.generator._make_object(
            0, self.c.mesh.new_packet_id(), 10
        )
        obj.stamp_ms = stamp
        obj.age_margin_ms = margin
        obj.has_reference = has_reference
        self.c.generator.objects[obj.message_hash] = obj
        self.server.held[obj.message_hash] = len(self.server.held) + 1
        self.server.bucket[obj.message_hash] = 0
        self.server.insert_order.append(obj.message_hash)
        return obj

    def test_a_row_margin_narrows_the_far_edge(self):
        # age = W - 1 s, so a 2 s row margin puts it past W - margin; the global margin is met.
        obj = self._object(self.bounds[0] + MARGIN_MS + 1_000.0, margin=2_000)
        self.assertNotIn(
            obj.message_hash, self.c._range_members(self.server, *self.bounds)
        )
        without = self._object(self.bounds[0] + MARGIN_MS + 1_000.0, margin=0)
        self.assertIn(without.message_hash, self.c._range_members(self.server, *self.bounds))
        # The same object seen from another archive has the same margin and membership.
        other = next(i for i in self.c.servers if i != self.server.index)
        self.assertEqual(
            obj.message_hash in self.c._range_members(self.c.servers[other], *self.bounds),
            obj.message_hash in self.c._range_members(self.server, *self.bounds),
        )

    def test_the_row_margin_is_the_difference_at_the_far_edge(self):
        # (W - 1 s) + 2 s > W, so the row is outside the far edge the firmware draws.
        obj = self._object(self.bounds[0] + MARGIN_MS + 1_000.0, margin=2_000)
        t0, t1 = self.bounds
        self.assertFalse(self.c._row_in_window(self.server, obj.message_hash, t0, t1))
        obj.age_margin_ms = 500
        self.assertTrue(self.c._row_in_window(self.server, obj.message_hash, t0, t1))

    def test_a_row_with_no_reference_takes_part_in_no_window(self):
        obj = self._object(NOW_MS - 3_600_000.0, has_reference=False)
        self.assertNotIn(
            obj.message_hash, self.c._range_members(self.server, *self.bounds)
        )
        obj.has_reference = True
        self.assertIn(
            obj.message_hash, self.c._range_members(self.server, *self.bounds)
        )

    def test_a_row_with_no_reference_is_evicted_before_an_older_dated_row(self):
        dated = self._object(NOW_MS - 7_200_000.0)
        dateless = self._object(NOW_MS - 3_600_000.0, has_reference=False)
        self.server.retention_rows = 1
        # Without a good clock the boot heal cannot date the row, so the cap still sees it first.
        self.server.clock_good = False
        self.c._maintenance_tick(self.server)
        self.assertNotIn(dateless.message_hash, self.server.held)
        self.assertIn(dated.message_hash, self.server.held)

    def test_a_no_reference_settled_row_stops_matching(self):
        self.server.settled_quarantined.append(
            {
                "sid": 4242,
                "checksum": 0xBEEF,
                "stamp_ms": NOW_MS,
                "has_reference": False,
                "reason": "evicted",
            }
        )
        summary = self.c._range_summary(
            self.server,
            self.bounds[0],
            self.bounds[1],
            48,
            include_settled=True,
        )
        self.assertEqual(summary.count, 0)

    def test_a_quarantined_settled_row_uses_the_window_far_edge(self):
        # The firmware drops a quarantined row once its age passes the window's far edge, which is
        # the quantum-anchored t0, not the bare window: t0 is already inset by the global margin.
        t0, _ = self.bounds
        self.server.settled_quarantined.append(
            {
                "sid": 4242,
                "checksum": 0xBEEF,
                "stamp_ms": (NOW_MS - WINDOW_MS + t0) / 2.0,
                "has_reference": True,
                "reason": "quarantined",
            }
        )
        summary = self.c._range_summary(
            self.server,
            self.bounds[0],
            self.bounds[1],
            48,
            include_settled=True,
        )
        self.assertEqual(summary.count, 0)
        self.server.settled_quarantined[0]["stamp_ms"] = t0 + 1.0
        kept = self.c._range_summary(
            self.server,
            self.bounds[0],
            self.bounds[1],
            48,
            include_settled=True,
        )
        self.assertEqual(kept.count, 1)
        self.server.settled_quarantined[0]["stamp_ms"] = t0 - 1.0
        dropped = self.c._range_summary(
            self.server,
            self.bounds[0],
            self.bounds[1],
            48,
            include_settled=True,
        )
        self.assertEqual(dropped.count, 0)


if __name__ == "__main__":
    unittest.main()
