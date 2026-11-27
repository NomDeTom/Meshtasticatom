"""Tests for pushing a decoded whole-window gap instead of waiting to be asked."""

import unittest

from . import bench
from . import campaign as C
from . import mesh as M


NOW = 10_000_000.0


class _Base(unittest.TestCase):
    def _campaign(self, *flags):
        args = ["--object-time", "stamped", "--window-hours", "24", "--advert-arm", "W"]
        args += list(flags)
        c = bench._campaign("enum", "SHORT_FAST", 6.0, 1, 60, extra=args)
        c.mesh.now = NOW
        self.scheduled = []
        self.sent = []
        self.requested = []
        c.mesh.at = lambda when, fn: self.scheduled.append((when, fn))
        c._send_object = lambda server, dst, h, **kw: self.sent.append((server.index, dst, h, kw))
        c._range_request_items = lambda state, peer, difference: self.requested.append(
            (state["node"], peer, list(difference))
        )
        return c

    def _give(self, c, server, count, base=1_000_000):
        out = []
        for i in range(count):
            obj = c.generator._make_object(0, c.mesh.new_packet_id(), 10)
            obj.stamp_ms = base + i * 1000
            c.generator.objects[obj.message_hash] = obj
            self._store(server, obj, len(server.held) + 1)
            out.append(obj.message_hash)
        return out

    def _store(self, server, obj, counter):
        server.held[obj.message_hash] = counter
        server.bucket[obj.message_hash] = 0

    def _advert(self, c, sender, capacity=48):
        t0, t1 = c._window_bounds()
        summary = c._range_summary(sender, t0, t1, capacity)
        return {
            "src": sender.index,
            "c": capacity,
            "count": summary.count,
            "checksum": summary.checksum,
            "sketch": summary,
        }

    def _three(self, c):
        a, b, d = list(c.servers.values())[:3]
        return a, b, d

    def _run_scheduled(self):
        due, self.scheduled = self.scheduled, []
        for _, fn in due:
            fn()


class PushOnAdvert(_Base):
    def test_the_gap_is_pushed_once_it_decodes(self):
        c = self._campaign("--push-on-advert")
        try:
            a, b, _ = self._three(c)
            held = self._give(c, b, 3)
            c._recv_whole_window_advert(b, self._advert(c, a))
            self._run_scheduled()
            pushed = [(src, dst, h) for src, dst, h, kw in self.sent if kw.get("push")]
            self.assertEqual(sorted(pushed), sorted((b.index, a.index, h) for h in held))
            self.assertEqual(c.counters.pushed_objects, 3)
        finally:
            c.close()

    def test_a_gap_past_the_capacity_is_pulled_not_pushed(self):
        c = self._campaign("--push-on-advert")
        try:
            a, b, _ = self._three(c)
            self._give(c, b, 12)
            c._range_send = lambda *args: None
            c._recv_whole_window_advert(b, self._advert(c, a, capacity=4))
            self._run_scheduled()
            self.assertEqual(self.sent, [])
            self.assertEqual(c.counters.pushed_objects, 0)
            self.assertIn(b.index, c.range_state)
        finally:
            c.close()

    def test_a_push_stops_at_the_budget_and_sends_the_newest(self):
        c = self._campaign("--push-on-advert", "--push-budget", "2")
        try:
            a, b, _ = self._three(c)
            held = self._give(c, b, 5)
            c._recv_whole_window_advert(b, self._advert(c, a))
            self._run_scheduled()
            self.assertEqual([h for _, _, h, _ in self.sent], held[::-1][:2])
            self.assertEqual(c.counters.push_over_budget, 3)
        finally:
            c.close()

    def test_the_default_budget_is_the_advert_capacity(self):
        c = self._campaign("--push-on-advert")
        try:
            a, b, _ = self._three(c)
            self._give(c, b, 6)
            c._recv_whole_window_advert(b, self._advert(c, a, capacity=8))
            self._run_scheduled()
            self.assertEqual(len(self.sent), 6)
            self.assertEqual(c.counters.push_over_budget, 0)
        finally:
            c.close()

    def test_a_pusher_does_not_push_what_the_receiver_already_holds(self):
        c = self._campaign("--push-on-advert")
        try:
            a, b, _ = self._three(c)
            self._give(c, b, 2)
            shared = self._give(c, a, 1, base=5_000_000)[0]
            self._store(b, c.generator.objects[shared], 9)
            c._recv_whole_window_advert(b, self._advert(c, a))
            self._run_scheduled()
            self.assertNotIn(shared, [h for _, _, h, _ in self.sent])
            self.assertEqual(len(self.sent), 2)
        finally:
            c.close()

    def test_an_overheard_push_cancels_the_same_object(self):
        c = self._campaign("--push-on-advert")
        try:
            a, b, d = self._three(c)
            held = self._give(c, b, 2)
            for h in held:
                self._store(d, c.generator.objects[h], len(d.held) + 1)
            advert = self._advert(c, a)
            c._recv_whole_window_advert(b, advert)
            c._recv_whole_window_advert(d, advert)
            c._overheard_push(d.index, {"src": b.index, "hash": held[0], "push_to": a.index})
            self._run_scheduled()
            from_d = [h for src, _, h, _ in self.sent if src == d.index]
            self.assertEqual(from_d, [held[1]])
            self.assertEqual(c.counters.push_cancelled, 1)
        finally:
            c.close()

    def test_a_push_to_someone_else_cancels_nothing(self):
        c = self._campaign("--push-on-advert")
        try:
            a, b, d = self._three(c)
            held = self._give(c, b, 1)
            c._recv_whole_window_advert(b, self._advert(c, a))
            c._overheard_push(b.index, {"src": d.index, "hash": held[0], "push_to": d.index})
            self._run_scheduled()
            self.assertEqual(len(self.sent), 1)
            self.assertEqual(c.counters.push_cancelled, 0)
        finally:
            c.close()

    def test_the_same_advert_does_not_queue_a_second_push(self):
        c = self._campaign("--push-on-advert")
        try:
            a, b, _ = self._three(c)
            self._give(c, b, 2)
            advert = self._advert(c, a)
            c._recv_whole_window_advert(b, advert)
            c._recv_whole_window_advert(b, advert)
            self._run_scheduled()
            self.assertEqual(len(self.sent), 2)
            c._recv_whole_window_advert(b, advert)
            self._run_scheduled()
            self.assertEqual(len(self.sent), 2)
        finally:
            c.close()

    def test_pushers_wait_by_rank_inside_the_grace_period(self):
        c = self._campaign("--push-on-advert", "--push-grace-s", "100")
        try:
            a, b, d = self._three(c)
            advert = self._advert(c, a)
            ranks = {c._push_rank(i, a.index, advert) for i in (b.index, d.index)}
            self.assertEqual(len(ranks), 2)
            for rank in ranks:
                self.assertTrue(0.0 <= rank < 1.0)
            self._give(c, b, 1)
            c._recv_whole_window_advert(b, advert)
            when = [w for w, _ in self.scheduled if w != NOW + 100_000.0]
            self.assertEqual(len(when), 1)
            self.assertTrue(NOW <= when[0] < NOW + 100_000.0)
        finally:
            c.close()

    def test_a_pushed_frame_is_marked_and_can_be_broadcast(self):
        for transport, dst in (("dm", 1), ("broadcast", None)):
            c = bench._campaign(
                "enum", "SHORT_FAST", 6.0, 1, 60,
                extra=["--object-time", "stamped", "--window-hours", "24", "--push-on-advert",
                       "--push-transport", transport],
            )
            try:
                server = next(iter(c.servers.values()))
                peer = next(i for i in c.servers if i != server.index)
                obj = c.generator._make_object(0, c.mesh.new_packet_id(), 10)
                c.generator.objects[obj.message_hash] = obj
                seen = []
                c._send_served = lambda s, kind, payload, length, dst=None: seen.append(
                    (payload, dst)
                )
                c._send_object(server, peer, obj.message_hash, push=True)
                payload, sent_to = seen[0]
                self.assertTrue(payload["push"])
                self.assertEqual(payload["push_to"], peer)
                self.assertEqual(sent_to, peer if transport == "dm" else None)
                self.assertEqual(c.counters.push_frames, len(seen))
            finally:
                c.close()

    def test_an_ordinary_reply_is_not_marked_as_a_push(self):
        c = bench._campaign(
            "enum", "SHORT_FAST", 6.0, 1, 60,
            extra=["--object-time", "stamped", "--window-hours", "24", "--push-on-advert",
                   "--push-transport", "broadcast"],
        )
        try:
            server = next(iter(c.servers.values()))
            peer = next(i for i in c.servers if i != server.index)
            obj = c.generator._make_object(0, c.mesh.new_packet_id(), 10)
            c.generator.objects[obj.message_hash] = obj
            seen = []
            c._send_served = lambda s, kind, payload, length, dst=None: seen.append(
                (payload, dst)
            )
            c._send_object(server, peer, obj.message_hash)
            payload, sent_to = seen[0]
            self.assertNotIn("push", payload)
            self.assertEqual(sent_to, peer)
            self.assertEqual(c.counters.push_frames, 0)
        finally:
            c.close()


class GraceBeforeRequest(_Base):
    def test_nothing_is_requested_until_the_grace_ends(self):
        c = self._campaign("--push-on-advert", "--push-grace-s", "100")
        try:
            a, b, _ = self._three(c)
            self._give(c, b, 2)
            c._recv_whole_window_advert(a, self._advert(c, b))
            self.assertEqual(self.requested, [])
            expiry = max(w for w, _ in self.scheduled)
            self.assertEqual(expiry, NOW + 100_000.0)
        finally:
            c.close()

    def test_frames_that_arrive_in_the_grace_suppress_the_request(self):
        c = self._campaign("--push-on-advert", "--push-grace-s", "100")
        try:
            a, b, _ = self._three(c)
            held = self._give(c, b, 3)
            c._recv_whole_window_advert(a, self._advert(c, b))
            for h in held[:2]:
                self._store(a, c.generator.objects[h], len(a.held) + 1)
            self._run_scheduled()
            self.assertEqual(len(self.requested), 1)
            node, peer, ids = self.requested[0]
            self.assertEqual((node, peer), (a.index, b.index))
            self.assertEqual(ids, [c._sid(held[2])])
            self.assertEqual(c.counters.push_requests_saved, 2)
        finally:
            c.close()

    def test_an_object_whose_frames_have_started_is_not_requested(self):
        c = self._campaign("--push-on-advert", "--push-grace-s", "100")
        try:
            a, b, _ = self._three(c)
            held = self._give(c, b, 2)
            c._recv_whole_window_advert(a, self._advert(c, b))
            c._frame_slot(a.index, c._frame_key(held[0]), 3)
            self._run_scheduled()
            self.assertEqual(self.requested[0][2], [c._sid(held[1])])
        finally:
            c.close()

    def test_the_request_follows_the_order_of_the_decoded_gap(self):
        c = self._campaign("--push-on-advert", "--push-grace-s", "100")
        try:
            a, b, _ = self._three(c)
            held = self._give(c, b, 6)
            t0, t1 = c._window_bounds()
            sids = sorted((c._sid(h) for h in held), reverse=True)
            for order in (sids, sids[::-1]):
                self.requested.clear()
                c._window_gap(a, b.index, {"c": 48}, t0, t1, list(order))
                self._run_scheduled()
                self.assertEqual(self.requested[0][2], order)
        finally:
            c.close()

    def test_with_the_flag_off_the_request_is_immediate(self):
        c = self._campaign()
        try:
            a, b, _ = self._three(c)
            self._give(c, b, 2)
            c._recv_whole_window_advert(a, self._advert(c, b))
            self.assertEqual(len(self.requested), 1)
            self.assertEqual(self.scheduled, [])
            self.assertEqual(c.counters.pushed_objects, 0)
        finally:
            c.close()


class OverhearingAnAddressedPush(unittest.TestCase):
    def test_a_neighbour_with_the_same_push_queued_hears_the_hop(self):
        c = bench._campaign(
            "enum", "SHORT_FAST", 6.0, 1, 60,
            extra=["--object-time", "stamped", "--window-hours", "24", "--push-on-advert"],
        )
        try:
            hop = next(
                (a, n)
                for a in c.servers
                for n in c.mesh.neighbours[a]
                if n in c.servers and n != a
            )
            sender, listener = hop
            receiver = next(i for i in c.servers if i not in hop)
            h = b"x" * 16
            c.push_pending.add((listener, receiver, h))
            c.mesh._lost_to_phy = lambda rssi, length: False
            queued = []
            c.mesh.at = lambda when, fn: queued.append(fn)
            payload = {"src": sender, "hash": h, "push_to": receiver, "push": True}
            c._overhear_unicast_push(sender, receiver, payload, 30, 100.0)
            for fn in queued:
                fn()
            self.assertNotIn((listener, receiver, h), c.push_pending)
            self.assertEqual(c.counters.push_cancelled, 1)
        finally:
            c.close()



class OverhearingABroadcastPush(_Base):
    def test_a_broadcast_push_reaches_a_pusher_through_the_mesh_receive_path(self):
        c = self._campaign("--push-on-advert", "--push-transport", "broadcast")
        try:
            a, b, d = self._three(c)
            held = self._give(c, b, 1)
            self._store(d, c.generator.objects[held[0]], 1)
            c._recv_whole_window_advert(d, self._advert(c, a))
            self.assertIn((d.index, a.index, held[0]), c.push_pending)
            frame = {"src": b.index, "dst": a.index, "hash": held[0], "push": True,
                     "push_to": a.index, "part": b"x", "index": 0, "total": 1, "meta": False}
            packet = M.Packet(
                c.mesh.new_packet_id(), b.index, C.STORE_FORWARD_PLUSPLUS_APP, 30,
                hop_limit=3, kind="sr:item_frame", payload=frame, destination=M.BROADCAST,
            )
            c._on_receive(c.mesh.nodes[d.index], packet, -100.0, 5.0)
            self.assertNotIn((d.index, a.index, held[0]), c.push_pending)
            self.assertEqual(c.counters.push_cancelled, 1)
        finally:
            c.close()


class Reported(unittest.TestCase):
    def test_the_report_carries_the_push_and_duplicate_counters(self):
        c = bench._campaign("enum", "SHORT_FAST", 0.2, 1, 60)
        result = bench._result(c, "T2", "enum", "SHORT_FAST")
        for name in (
            "pushed_objects", "push_frames", "push_cancelled", "push_over_budget",
            "push_requests_saved", "duplicate_frames", "duplicate_objects",
        ):
            self.assertIn(name, result["sfpp"])


if __name__ == "__main__":
    unittest.main()
