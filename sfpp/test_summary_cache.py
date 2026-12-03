"""The window-summary cache is reused until the server's held state changes."""

import types
import unittest

from . import campaign as C


class SummaryCache(unittest.TestCase):
    def _fake(self):
        fake = types.SimpleNamespace(
            summary_cache={},
            summary_cache_hits=0,
            summary_cache_misses=0,
            summary_cache_invalidations=0,
            _range_members=lambda server, t0, t1: {"h"},
            _sid=lambda message_hash, salt=0: 7,
        )
        return fake

    def test_a_repeated_summary_is_a_hit_and_a_copy(self):
        fake = self._fake()
        server = types.SimpleNamespace(index=1, summary_version=0, settled_quarantined=[])
        original = C.checksum_contribution
        C.checksum_contribution = lambda h: 3
        try:
            one = C.Campaign._range_summary(fake, server, 0, 1000, 8)
            two = C.Campaign._range_summary(fake, server, 0, 1000, 8)
            self.assertEqual(fake.summary_cache_hits, 1)
            self.assertEqual(fake.summary_cache_misses, 1)
            self.assertIsNot(one, two)
            self.assertEqual(one.checksum, two.checksum)
            C.Campaign._bump_summary(fake, server)
            C.Campaign._range_summary(fake, server, 0, 1000, 8)
            self.assertEqual(fake.summary_cache_misses, 2)  # a mutation rebuilds
            self.assertEqual(fake.summary_cache_invalidations, 1)
        finally:
            C.checksum_contribution = original
