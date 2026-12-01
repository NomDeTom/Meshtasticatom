"""A quarantined hole settles into the summary, using the advert's matched window shift.

Hand-computed from SfppExchange's settleQuarantinedHoles and SfppStore's settled rows.
"""

import unittest

from . import bench
from .sketchindex import BucketSummary, checksum_contribution

NOW_MS = 3_010_000.0
EXTRA_SID = 424242
EXTRA_CHECKSUM = 0xABCDEF


def _campaign(*flags):
    return bench._campaign(
        "enum",
        "SHORT_FAST",
        0.1,
        1,
        60,
        extra=["--window-hours", "24", "--object-time", "stamped", *flags],
    )


class Settle(unittest.TestCase):
    def _world(self):
        c = _campaign("--mvp", "--advert-arm", "W")
        c.mesh.now = NOW_MS
        server = next(iter(c.servers.values()))
        peer = next(i for i in c.servers if i != server.index)
        obj = c.generator._make_object(0, c.mesh.new_packet_id(), 10)
        obj.stamp_ms = NOW_MS - 3_600_000.0
        c.generator.objects[obj.message_hash] = obj
        server.held[obj.message_hash] = 1
        server.bucket[obj.message_hash] = 0
        return c, server, peer

    def _peer_summary(self, c, server, t0, t1, capacity, extra=True):
        peer = BucketSummary(capacity)
        for message_hash in c._range_members(server, t0, t1):
            peer.add(c._sid(message_hash), checksum_contribution(message_hash))
        if extra:
            peer.add(EXTRA_SID, EXTRA_CHECKSUM)
        return peer

    def _advert(self, peer, summary, t0, t1, capacity):
        return {
            "src": peer,
            "whole_window": True,
            "count": summary.count,
            "checksum": summary.checksum,
            "c": capacity,
            "sketch": summary,
            "t0": int(t0 // 1000.0),
            "t1": int(t1 // 1000.0),
        }

    def test_a_quarantined_hole_settles_and_the_summary_matches(self):
        c, server, peer = self._world()
        try:
            capacity = 48
            t0, t1 = c._window_bounds()
            local = c._range_summary(server, t0, t1, capacity)
            summary = self._peer_summary(c, server, t0, t1, capacity)
            c._recv_whole_window_advert(
                server, self._advert(peer, summary, t0, t1, capacity)
            )
            ledger = c.hole_ledgers[server.index]
            self.assertIsNotNone(ledger.find(c.root_hash, EXTRA_SID))
            ledger.quarantine(c.root_hash, EXTRA_SID, c.mesh.now)
            before = ledger.size()
            c._settle_quarantined(server)
            self.assertEqual(len(server.settled_quarantined), 1)
            row = server.settled_quarantined[0]
            self.assertEqual(row["sid"], EXTRA_SID)
            self.assertEqual(row["checksum"], summary.checksum ^ local.checksum)
            settled = c._range_summary(
                server, t0, t1, capacity, include_settled=True
            )
            self.assertEqual(settled.count, summary.count)
            self.assertEqual(settled.checksum, summary.checksum)
            # A second advert now matches, so the hole count does not grow.
            c._recv_whole_window_advert(
                server, self._advert(peer, summary, t0, t1, capacity)
            )
            self.assertEqual(ledger.size(), before)
        finally:
            c.close()

    def test_the_settle_uses_the_advert_matched_shift(self):
        c, server, peer = self._world()
        try:
            capacity = 48
            # An object only the +1 quantum window covers makes shift 0 differ.
            late = c.generator._make_object(0, c.mesh.new_packet_id(), 10)
            late.stamp_ms = 2_800_000.0
            c.generator.objects[late.message_hash] = late
            server.held[late.message_hash] = 2
            server.bucket[late.message_hash] = 0
            t0, t1 = c._quantum_window_bounds(
                c.window_ms, c.window_margin_ms, 1
            )
            summary = self._peer_summary(c, server, t0, t1, capacity)
            c.peer_advert[(server.index, peer)] = {
                "count": summary.count,
                "checksum": summary.checksum,
                "sketch": summary,
                "shift": 1,
                "window_ms": c.window_ms,
                "capacity": capacity,
            }
            ledger = c.hole_ledgers.get(server.index) or c._ledger_for(
                server.index
            )
            ledger.note_hole(c.root_hash, EXTRA_SID, peer, 0, c.mesh.now)
            ledger.quarantine(c.root_hash, EXTRA_SID, c.mesh.now)
            c._settle_quarantined(server)
            self.assertEqual(len(server.settled_quarantined), 1)
        finally:
            c.close()

    def test_the_settle_uses_the_matched_candidate_window(self):
        c, server, peer = self._world()
        try:
            capacity = 48
            t0, t1 = c._window_bounds()
            # A real match: the advert is exactly our own window, with no extra difference.
            summary = self._peer_summary(
                c, server, t0, t1, capacity, extra=False
            )
            advert = self._advert(peer, summary, t0, t1, capacity)
            advert["window_ms"] = c.window_ms // 2
            c._recv_whole_window_advert(server, advert)
            # The summary matches our own window, so that is the candidate the settle uses; the
            # peer's declared window is only another candidate.
            self.assertEqual(
                c.peer_advert[(server.index, peer)]["window_ms"],
                c.window_ms,
            )
        finally:
            c.close()

    def test_a_revived_hole_is_no_longer_settled(self):
        c, server, peer = self._world()
        try:
            capacity = 48
            t0, t1 = c._window_bounds()
            summary = self._peer_summary(c, server, t0, t1, capacity)
            c._recv_whole_window_advert(
                server, self._advert(peer, summary, t0, t1, capacity)
            )
            ledger = c.hole_ledgers[server.index]
            ledger.quarantine(c.root_hash, EXTRA_SID, c.mesh.now)
            c._settle_quarantined(server)
            self.assertEqual(len(server.settled_quarantined), 1)
            # A new source reopens the hole, so the settled row goes.
            ledger.note_hole(c.root_hash, EXTRA_SID, peer + 1000, 0, c.mesh.now)
            c._settle_quarantined(server)
            self.assertEqual(server.settled_quarantined, [])
        finally:
            c.close()


if __name__ == "__main__":
    unittest.main()
