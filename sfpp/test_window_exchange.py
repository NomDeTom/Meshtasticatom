"""Tests for the whole-window exchange timeout and what a failed exchange leaves behind."""

import unittest

from . import bench


def _campaign(mode):
    extra = ["--object-time", "stamped", "--advert-arm", "W", "--window-exchange", mode]
    return bench._campaign("enum", "SHORT_FAST", 6.0, 1, 60, extra=extra)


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


if __name__ == "__main__":
    unittest.main()
