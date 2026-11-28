"""Tests for the whole-window exchange timeout and what a failed exchange leaves behind."""

import unittest

from . import bench


def _campaign(mode, extra=None):
    additions = [
        "--object-time", "stamped", "--advert-arm", "W", "--window-hours", "24",
        "--window-exchange", mode,
    ]
    if extra:
        additions += list(extra)
    return bench._campaign("enum", "SHORT_FAST", 6.0, 1, 60, extra=additions)


def _advert(c, server, peer, count=None):
    """A whole-window advert whose sketch is missing, so the handler starts a range."""
    t0, t1 = c._window_bounds()
    local = c._range_summary(server, t0, t1, 48)
    return {
        "src": peer,
        "whole_window": True,
        "count": local.count + 1 if count is None else count,
        "checksum": 0xBEEF,
        "c": 48,
        "sketch": None,
        "t0": int(t0 // 1000.0),
        "t1": int(t1 // 1000.0),
    }


class FailedExchange(unittest.TestCase):
    """An exchange that goes idle for 15 min ends; the firmware then pulls the same summary again."""

    def _fail_one_exchange(self, c):
        server = next(iter(c.servers.values()))
        payload = {"src": server.index + 1, "count": 12, "checksum": 0xBEEF}
        self.assertFalse(c._window_suppressed(server, payload))
        c.window_exchange_deadline[server.index] = c.mesh.now - 1.0
        self.assertFalse(c._window_busy(server, payload["src"]))
        self.assertEqual(c.window_exchange_expired, 1)
        return server, payload

    def test_per_node_pulls_the_same_summary_again_after_a_timeout(self):
        c = _campaign("per-node")
        try:
            server, payload = self._fail_one_exchange(c)
            self.assertFalse(c._window_suppressed(server, payload))
            self.assertEqual(c.window_summaries_suppressed, 0)
        finally:
            c.close()

    def test_per_node_suppress_reproduces_sim_1_53_0(self):
        c = _campaign("per-node-suppress")
        try:
            server, payload = self._fail_one_exchange(c)
            self.assertTrue(c._window_suppressed(server, payload))
            self.assertEqual(c.window_summaries_suppressed, 1)
            changed = dict(payload, count=13)
            self.assertFalse(c._window_suppressed(server, changed))
        finally:
            c.close()

    def test_a_live_exchange_still_blocks_other_adverts(self):
        c = _campaign("per-node")
        try:
            server = next(iter(c.servers.values()))
            c.window_exchange_deadline[server.index] = c.mesh.now + 60_000.0
            self.assertTrue(c._window_busy(server, server.index + 1))
            self.assertEqual(c.window_exchange_expired, 0)
        finally:
            c.close()

    def test_range_send_refreshes_the_idle_deadline_in_every_non_global_mode(self):
        for mode in ("per-node", "per-node-suppress"):
            c = _campaign(mode)
            try:
                server = next(iter(c.servers.values()))
                peer = next(i for i in c.servers if i != server.index)
                t0, t1 = c._window_bounds()
                c._start_window_range(server, peer, t0, t1, 4)
                state = c.range_state[server.index]
                c.window_exchange_deadline[server.index] = c.mesh.now
                c.mesh.now += c.window_exchange_idle_ms / 2.0
                c._range_send(state, peer, t0, t1, 4, 0)
                self.assertEqual(
                    c.window_exchange_deadline[server.index],
                    c.mesh.now + c.window_exchange_idle_ms,
                    f"{mode} must refresh the deadline on every send",
                )
            finally:
                c.close()
        c = _campaign("global")
        try:
            server = next(iter(c.servers.values()))
            peer = next(i for i in c.servers if i != server.index)
            t0, t1 = c._window_bounds()
            c._start_window_range(server, peer, t0, t1, 4)
            state = c.range_state[server.index]
            sentinel = c.mesh.now + 123.0
            c.window_exchange_deadline[server.index] = sentinel
            c._range_send(state, peer, t0, t1, 4, 0)
            self.assertEqual(c.window_exchange_deadline[server.index], sentinel)
        finally:
            c.close()

    def test_window_timeout_pulls_again_through_the_advert_handler(self):
        c = _campaign("per-node")
        try:
            server = next(iter(c.servers.values()))
            peer = next(i for i in c.servers if i != server.index)
            payload = _advert(c, server, peer)
            c._recv_whole_window_advert(server, payload)
            self.assertIn(server.index, c.window_exchange_deadline)
            before = c.counters.range_requests
            c.window_exchange_deadline[server.index] = c.mesh.now - 1.0
            c._recv_whole_window_advert(server, payload)
            self.assertEqual(c.window_exchange_expired, 1)
            self.assertEqual(c.counters.range_requests, before + 1)
            self.assertEqual(c.window_summaries_suppressed, 0)
            self.assertIn(server.index, c.window_exchange_deadline)
        finally:
            c.close()

    def test_per_node_suppress_refuses_the_same_summary_through_the_advert_handler(self):
        c = _campaign("per-node-suppress")
        try:
            server = next(iter(c.servers.values()))
            peer = next(i for i in c.servers if i != server.index)
            payload = _advert(c, server, peer)
            c._recv_whole_window_advert(server, payload)
            before = c.counters.range_requests
            c.window_exchange_deadline[server.index] = c.mesh.now - 1.0
            c._recv_whole_window_advert(server, payload)
            self.assertEqual(c.window_exchange_expired, 1)
            self.assertEqual(c.counters.range_requests, before)
            self.assertEqual(c.window_summaries_suppressed, 1)
            changed = dict(payload, count=payload["count"] + 1)
            c._recv_whole_window_advert(server, changed)
            self.assertEqual(c.counters.range_requests, before + 1)
        finally:
            c.close()

    def test_pull_retry_with_a_window_advert_is_modelled_or_refused(self):
        with self.assertRaises(SystemExit):
            _campaign("per-node", extra=["--pull-retry"])


if __name__ == "__main__":
    unittest.main()
