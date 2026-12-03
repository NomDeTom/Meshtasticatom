"""Per-row facts are computed once per (server, message_hash) and reused."""

import types
import unittest

from . import campaign as C


def _object():
    return types.SimpleNamespace(stamp_ms=1000.0, rx_time=500.0, age_margin_ms=7.0)


class RowFacts(unittest.TestCase):
    def _campaign(self):
        fake = types.SimpleNamespace(
            object_time="stamped",
            generator=types.SimpleNamespace(objects={"h": _object()}),
            mesh=types.SimpleNamespace(now=9999.0),
            row_facts={},
            checksum_cache={},
            window_margin_ms=300.0,
        )
        fake.calls = 0

        def noise(server, message_hash):
            fake.calls += 1
            return 2.0

        fake._age_noise_ms = noise
        return fake

    def test_object_time_is_cached_per_server(self):
        fake = self._campaign()
        one = types.SimpleNamespace(index=1, clock_offset_ms=0.0)
        two = types.SimpleNamespace(index=2, clock_offset_ms=0.0)
        self.assertEqual(C.Campaign._object_time_ms(fake, one, "h"), 1002.0)
        self.assertEqual(C.Campaign._object_time_ms(fake, one, "h"), 1002.0)
        self.assertEqual(fake.calls, 1)
        C.Campaign._object_time_ms(fake, two, "h")
        self.assertEqual(fake.calls, 2)

    def test_a_rewritten_stamp_invalidates_the_time(self):
        fake = self._campaign()
        server = types.SimpleNamespace(index=1, clock_offset_ms=0.0)
        self.assertEqual(C.Campaign._object_time_ms(fake, server, "h"), 1002.0)
        fake.generator.objects["h"].stamp_ms = 2000.0
        self.assertEqual(C.Campaign._object_time_ms(fake, server, "h"), 2002.0)

    def test_age_margin_is_cached(self):
        fake = self._campaign()
        server = types.SimpleNamespace(index=1, clock_offset_ms=0.0)
        self.assertEqual(C.Campaign._row_age_margin_ms(fake, server, "h"), 307.0)
        self.assertEqual(C.Campaign._row_age_margin_ms(fake, server, "h"), 307.0)

    def test_checksum_is_cached_globally(self):
        fake = self._campaign()
        calls = []

        def contribution(message_hash):
            calls.append(message_hash)
            return 42

        original = C.checksum_contribution
        C.checksum_contribution = contribution
        try:
            self.assertEqual(C.Campaign._checksum(fake, "h"), 42)
            self.assertEqual(C.Campaign._checksum(fake, "h"), 42)
            self.assertEqual(calls, ["h"])
        finally:
            C.checksum_contribution = original
