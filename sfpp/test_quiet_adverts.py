"""Tests for quieter whole-window adverts: suppression, back-off and the advert hop limit."""

import unittest
from unittest import mock

from . import bench
from . import campaign as C


def _campaign(**flags):
    extra = ["--object-time", "stamped", "--advert-arm", "W", "--window-hours", "24"]
    for key, value in flags.items():
        name = "--" + key.replace("_", "-")
        if value is True:
            extra.append(name)
        elif value is not None:
            extra += [name, str(value)]
    return bench._campaign("enum", "SHORT_FAST", 6.0, 1, 60, extra=extra)


def _matching(c, server, src):
    count, checksum = c._range_digest(server, *c._window_bounds())
    return {"src": src, "count": count, "checksum": checksum}


class Suppression(unittest.TestCase):
    def test_skips_after_k_matching_adverts_and_not_after_k_minus_one(self):
        c = _campaign(advert_suppress=2)
        try:
            server = c.servers[sorted(c.servers)[0]]
            peer = sorted(c.servers)[1]
            c._note_advert_heard(server, _matching(c, server, peer))
            self.assertFalse(c._advert_quieted(server))
            c._note_advert_heard(server, _matching(c, server, peer))
            self.assertTrue(c._advert_quieted(server))
        finally:
            c.close()

    def test_a_different_summary_does_not_count(self):
        c = _campaign(advert_suppress=1)
        try:
            server = c.servers[sorted(c.servers)[0]]
            payload = _matching(c, server, sorted(c.servers)[1])
            payload["count"] += 1
            c._note_advert_heard(server, payload)
            self.assertFalse(c._advert_quieted(server))
        finally:
            c.close()

    def test_a_local_change_voids_the_matches_heard(self):
        c = _campaign(advert_suppress=1)
        try:
            server = c.servers[sorted(c.servers)[0]]
            c._note_advert_heard(server, _matching(c, server, sorted(c.servers)[1]))
            self.assertTrue(c._advert_quieted(server))
            c._mark_bucket_changed(server, 0)
            self.assertFalse(c._advert_quieted(server))
        finally:
            c.close()

    def test_tick_skips_the_advert_and_the_next_interval_starts_clean(self):
        c = _campaign(advert_suppress=1)
        try:
            server = c.servers[sorted(c.servers)[0]]
            c._note_advert_heard(server, _matching(c, server, sorted(c.servers)[1]))
            before = c.counters.whole_window_adverts
            c._tick(server)
            self.assertEqual(c.counters.whole_window_adverts, before)
            self.assertEqual(c.quiet["suppressed"], 1)
            c._tick(server)
            self.assertEqual(c.counters.whole_window_adverts, before + 1)
        finally:
            c.close()

    def test_off_by_default(self):
        c = _campaign()
        try:
            server = c.servers[sorted(c.servers)[0]]
            server.matches_heard = 9
            self.assertFalse(c._advert_quieted(server))
        finally:
            c.close()


class Backoff(unittest.TestCase):
    def test_doubles_caps_and_resets_on_change(self):
        c = _campaign(advert_interval_s=3600, advert_backoff=10000)
        try:
            server = c.servers[sorted(c.servers)[0]]
            base = server.interval_ms
            c._close_advert_interval(server)
            self.assertEqual(server.interval_ms, 2 * base)
            c._close_advert_interval(server)
            self.assertEqual(server.interval_ms, 10000 * 1000.0)
            c._close_advert_interval(server)
            self.assertEqual(server.interval_ms, 10000 * 1000.0)
            self.assertEqual(c.quiet["doublings"], 2)
            epoch = server.tick_epoch
            c._mark_bucket_changed(server, 0)
            self.assertEqual(server.interval_ms, base)
            self.assertEqual(server.tick_epoch, epoch + 1)
            self.assertEqual(c.quiet["resets"], 1)
        finally:
            c.close()

    def test_a_change_inside_the_interval_keeps_the_base_interval(self):
        c = _campaign(advert_interval_s=3600, advert_backoff=10000)
        try:
            server = c.servers[sorted(c.servers)[0]]
            base = server.interval_ms
            c._mark_bucket_changed(server, 0)
            c._close_advert_interval(server)
            self.assertEqual(server.interval_ms, base)
            c._close_advert_interval(server)
            self.assertEqual(server.interval_ms, 2 * base)
        finally:
            c.close()

    def test_the_replaced_tick_chain_does_nothing_when_it_fires(self):
        c = _campaign(advert_interval_s=3600, advert_backoff=10000)
        try:
            server = c.servers[sorted(c.servers)[0]]
            stale = server.tick_epoch
            c._close_advert_interval(server)
            c._mark_bucket_changed(server, 0)
            before = c.counters.whole_window_adverts
            c._tick(server, stale)
            self.assertEqual(c.counters.whole_window_adverts, before)
        finally:
            c.close()

    def test_the_cap_cannot_sit_below_the_base_interval(self):
        with self.assertRaises(ValueError):
            _campaign(advert_interval_s=3600, advert_backoff=60)

    def test_off_by_default(self):
        c = _campaign()
        try:
            server = c.servers[sorted(c.servers)[0]]
            base = server.interval_ms
            c._close_advert_interval(server)
            self.assertEqual(server.interval_ms, base)
        finally:
            c.close()


class HopLimit(unittest.TestCase):
    def _sent(self, c, kind):
        server = sorted(c.servers)[0]
        with mock.patch.object(c.mesh, "originate") as originate:
            c._sr_send(server, kind, {"src": server, "dst": None}, 40)
        return originate.call_args.kwargs["hop_limit"]

    def test_applies_to_adverts_and_to_nothing_else(self):
        c = _campaign(advert_hop_limit=1)
        try:
            self.assertEqual(self._sent(c, "sr:advert"), 1)
            for kind in ("sr:enum_request", "sr:item_request", "sr:enum_provide"):
                self.assertIsNone(self._sent(c, kind))
        finally:
            c.close()

    def test_unset_leaves_adverts_at_the_mesh_default(self):
        c = _campaign()
        try:
            self.assertIsNone(self._sent(c, "sr:advert"))
        finally:
            c.close()

    def test_a_limit_outside_zero_to_seven_is_refused(self):
        with self.assertRaises(ValueError):
            _campaign(advert_hop_limit=8)

    def test_a_shorter_limit_reaches_fewer_archives(self):
        reached = {}
        for limit in (0, 1, 3):
            c = _campaign(
                advert_hop_limit=limit,
                topology="line",
                nodes=12,
                servers=4,
            )
            try:
                got = set()
                with mock.patch.object(
                    c, "_recv_whole_window_advert", side_effect=lambda s, p: got.add(s.index)
                ):
                    c._advertise_whole_window(c.servers[0])
                    c.mesh.run(c.mesh.now + 600_000)
                reached[limit] = got
            finally:
                c.close()
        self.assertEqual(reached, {0: {1}, 1: {1, 2}, 3: {1, 2, 3}})


class Reach(unittest.TestCase):
    def test_hop_distances_follow_the_neighbour_graph(self):
        c = _campaign(advert_reach=True, topology="line", nodes=12, servers=4)
        try:
            hops = c.archive_hop_distances()
            self.assertEqual(hops[0], {1: 1, 2: 2, 3: 3})
            self.assertEqual(hops[2], {0: 2, 1: 1, 3: 1})
        finally:
            c.close()

    def test_first_advert_carrying_an_object_is_recorded_once_per_archive(self):
        c = _campaign(advert_reach=True)
        try:
            server = c.servers[sorted(c.servers)[0]]
            members = frozenset({b"a", b"b", b"c"})
            c._note_advert_reach(server, {"members": members})
            c._note_advert_reach(server, {"members": members})
            self.assertEqual(len(c.reach_delays), 3)
            self.assertTrue(all(lacked for _, _, lacked in c.reach_delays))
        finally:
            c.close()

    def test_a_returning_archive_is_timed_from_its_return(self):
        c = _campaign(advert_reach=True)
        try:
            server = c.servers[sorted(c.servers)[0]]
            obj = c.generator._make_object(server.index, c.mesh.new_packet_id(), 10)
            obj.stamp_ms = 1_000
            c.generator.objects[obj.message_hash] = obj
            c.mesh.now = 10_000.0
            server.reach_return_ms = 8_000.0
            c._note_advert_reach(server, {"members": frozenset({obj.message_hash})})
            self.assertEqual(c.reach_delays[0][1], 2.0)
            server.reach_return_ms = 0.0
            c.reach_heard.clear()
            c.reach_delays.clear()
            c._note_advert_reach(server, {"members": frozenset({obj.message_hash})})
            self.assertEqual(c.reach_delays[0][1], 9.0)
        finally:
            c.close()

    def test_needs_the_whole_window_arm(self):
        with self.assertRaises(ValueError):
            bench._campaign(
                "enum", "SHORT_FAST", 6.0, 1, 60, extra=["--advert-suppress", "2"]
            )


if __name__ == "__main__":
    unittest.main()
