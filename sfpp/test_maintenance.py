"""Fix 18: one bounded maintenance slice per tick, and a clock probe that starts a heal sweep.

Hand-computed from SfppInternal.h:124-126, SfppStore.cpp:529-670 and SfppScheduler.cpp:34-101.
"""

import unittest

from . import bench
from .campaign import (
    HOST_CLOCK_PROBE_MS,
    MAINTENANCE_INTERVAL_MS,
    MAINTENANCE_SLICE_ROWS,
)

HOUR = 3600_000.0
OBSERVER = 4


def _campaign(*flags):
    return bench._campaign(
        "enum", "SHORT_FAST", 6.0, 1, 60, extra=["--mvp", *flags]
    )


class MaintenanceSlice(unittest.TestCase):
    def _fill(self, c, server, count, size=10):
        hashes = []
        for n in range(count):
            obj = c.generator._make_object(0, c.mesh.new_packet_id(), size)
            obj.rx_time = 0
            c.generator.objects[obj.message_hash] = obj
            server.held[obj.message_hash] = n + 1
            server.bucket[obj.message_hash] = 0
            server.insert_order.append(obj.message_hash)
            hashes.append(obj.message_hash)
        return hashes

    def test_the_row_cap_advances_at_most_thirty_two_rows_per_slice(self):
        c = _campaign("--retention-rows", "10")
        try:
            server = c.servers[OBSERVER]
            self._fill(c, server, 70)
            c.mesh.now = 1_000_000.0
            self.assertEqual(len(server.held), 70)
            c._maintenance_tick(server)
            self.assertEqual(len(server.held), 70)
            c._maintenance_tick(server)
            self.assertEqual(len(server.held), 70)
            c._maintenance_tick(server)
            self.assertEqual(len(server.held), 70 - MAINTENANCE_SLICE_ROWS)
            c._maintenance_tick(server)
            self.assertEqual(len(server.held), 10)
            self.assertEqual(server.cap_excess, 0)
            self.assertEqual(
                server.next_maintenance_ms,
                c.mesh.now + MAINTENANCE_INTERVAL_MS,
            )
        finally:
            c.close()

    def test_retention_is_swept_in_bounded_slices_before_the_cap(self):
        c = _campaign("--retention-rows", "0")
        try:
            server = c.servers[OBSERVER]
            server.retention_ms = 1_000.0
            self._fill(c, server, 40)
            c.mesh.now = 10_000.0
            c._maintenance_tick(server)
            self.assertEqual(len(server.held), 8)
            self.assertTrue(server.sweep_active)
            c._maintenance_tick(server)
            self.assertEqual(len(server.held), 0)
            self.assertFalse(server.sweep_active)
        finally:
            c.close()

    def test_a_clock_rise_starts_a_heal_sweep_in_bounded_slices(self):
        c = _campaign("--clock-rise-h", "2", "--retention-rows", "0")
        try:
            server = c.servers[OBSERVER]
            hashes = self._fill(c, server, 40)
            for message_hash in hashes:
                server.row_reference[message_hash] = False

            c.mesh.now = 1 * HOUR
            c._clock_probe_tick(server)
            self.assertEqual(server.clock_probes, 1)
            self.assertFalse(server.clock_good)
            self.assertEqual(server.next_probe_ms, 1 * HOUR + HOST_CLOCK_PROBE_MS)

            c.mesh.now = 2 * HOUR
            c._clock_probe_tick(server)
            self.assertTrue(server.clock_good)
            self.assertTrue(server.heal_pending)

            c._maintenance_tick(server)
            healed = sum(
                1 for message_hash in hashes if server.row_reference.get(message_hash)
            )
            self.assertEqual(healed, MAINTENANCE_SLICE_ROWS)
            c._maintenance_tick(server)
            healed = sum(
                1 for message_hash in hashes if server.row_reference.get(message_hash)
            )
            self.assertEqual(healed, len(hashes))
            self.assertFalse(server.heal_pending)
        finally:
            c.close()

    def test_without_the_preset_the_old_trim_still_runs(self):
        c = bench._campaign(
            "enum", "SHORT_FAST", 1.0, 1, 60, extra=["--retention-rows", "10"]
        )
        try:
            server = c.servers[OBSERVER]
            self._fill(c, server, 20)
            c.mesh.now = 1_000_000.0
            self.assertEqual(server.next_maintenance_ms, 0.0)
            c._trim_server(server)
            self.assertEqual(len(server.held), 10)
        finally:
            c.close()


    def test_the_first_sweep_runs_on_the_first_tick_and_heals_a_boot_row(self):
        c = _campaign("--retention-rows", "0")
        try:
            server = c.servers[OBSERVER]
            hashes = self._fill(c, server, 1)
            server.row_reference[hashes[0]] = False
            self.assertEqual(server.next_maintenance_ms, c.mesh.now)
            self.assertTrue(server.heal_pending)
            c.mesh.run(c.mesh.now)
            self.assertTrue(server.row_reference.get(hashes[0]))
        finally:
            c.close()

    def test_retention_drops_a_row_at_exactly_the_retention_age(self):
        c = _campaign("--retention-rows", "0")
        try:
            server = c.servers[OBSERVER]
            server.retention_ms = 1_000.0
            hashes = self._fill(c, server, 1)
            c.mesh.now = 1_000.0
            c._maintenance_tick(server)
            self.assertNotIn(hashes[0], server.held)
        finally:
            c.close()

    def test_a_clock_rise_heals_and_prunes_the_settled_set(self):
        c = _campaign("--retention-rows", "0", "--clock-rise-h", "2")
        try:
            server = c.servers[OBSERVER]
            server.retention_ms = 3_600_000.0
            c.mesh.now = 2 * HOUR
            server.settled_quarantined = [
                {
                    "sid": 1,
                    "checksum": 1,
                    "stamp_ms": c.mesh.now - 1_000.0,
                    "has_reference": False,
                    "reason": "quarantined",
                },
                {
                    "sid": 2,
                    "checksum": 2,
                    "stamp_ms": c.mesh.now - 3_600_000.0,
                    "has_reference": True,
                    "reason": "evicted",
                },
            ]
            server.clock_good = True
            server.heal_pending = True
            c._maintenance_tick(server)
            sids = [row["sid"] for row in server.settled_quarantined]
            self.assertNotIn(2, sids)
            self.assertEqual(sids, [1])
            self.assertTrue(server.settled_quarantined[0]["has_reference"])
        finally:
            c.close()


if __name__ == "__main__":
    unittest.main()
