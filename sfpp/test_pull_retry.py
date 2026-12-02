"""Tests for Q6's failed-pull retry with capped backoff."""

import unittest
from unittest.mock import patch

from . import bench


class PullRetry(unittest.TestCase):
    def _campaign(self, retry):
        extra = ["--window-hours", "72"]
        if retry:
            extra.append("--pull-retry")
        return bench._campaign("enum", "SHORT_FAST", 1.0, 1, 60, extra=extra)

    def test_backoff_doubles_to_five_minutes_and_gives_up_after_eight(self):
        c = self._campaign(True)
        try:
            server = next(iter(c.servers.values()))
            peer = next(i for i in c.servers if i != server.index)
            c._queue_failed_pull(server, peer, 0)
            delays = []
            for _ in range(7):
                state = server.failed_pulls[(peer, 0)]
                delays.append(state["next_ms"] - c.mesh.now)
                c.mesh.now = state["next_ms"]
                c._queue_failed_pull(server, peer, 0)
            self.assertEqual(delays[0], 30_000.0)
            self.assertEqual(delays[2], 120_000.0)
            self.assertEqual(delays[-1], 300_000.0)
            c._queue_failed_pull(server, peer, 0)
            self.assertNotIn((peer, 0), server.failed_pulls)
            self.assertNotIn((peer, 0), server.pending_exchanges)
        finally:
            c.close()

    def test_a_failed_pull_gives_up_past_the_window(self):
        c = self._campaign(True)
        try:
            c.window_ms = 3600_000.0
            server = next(iter(c.servers.values()))
            peer = next(i for i in c.servers if i != server.index)
            c._queue_failed_pull(server, peer, 0)
            c.mesh.now = 2 * 3600_000.0
            c._queue_failed_pull(server, peer, 0)
            self.assertNotIn((peer, 0), server.failed_pulls)
        finally:
            c.close()

    def test_resend_missing_only_sends_the_missing_ids(self):
        c = bench._campaign("enum", "SHORT_FAST", 1.0, 1, 60, extra=["--resend-missing-only"])
        try:
            server = next(iter(c.servers.values()))
            peer = next(i for i in c.servers if i != server.index)
            server.enum_pending_items[(peer, 0)] = {
                "ids": {2},
                "wanted": {1, 2},
                "retries": 0,
            }
            with patch.object(c, "_send_item_request", return_value=True) as send:
                c._retry_enum_items(server, peer, 0)
            self.assertEqual(send.call_args[0][3], [2])
            self.assertEqual(c.counters.resend_missing_only, 1)
        finally:
            c.close()

    def test_the_flag_off_keeps_one_retry(self):
        c = self._campaign(False)
        try:
            server = next(iter(c.servers.values()))
            peer = next(i for i in c.servers if i != server.index)
            server.pending_exchanges[(peer, 0)] = c.mesh.now + 30_000.0
            before = c.counters.enum_retries
            c._retry_enum_pull(server, peer, 0)
            self.assertEqual(c.counters.enum_retries, before + 1)
            c._retry_enum_pull(server, peer, 0)
            self.assertNotIn((peer, 0), server.pending_exchanges)
            self.assertEqual(c.counters.enum_retries, before + 1)
        finally:
            c.close()


if __name__ == "__main__":
    unittest.main()
