"""A gate-refused advert is tried again 60 s later, not a whole interval later.

Hand-computed from StoreForwardPlusPlusModule::runOnce and SfppInternal.h kAdvertRetryMs.
"""

import unittest

from . import bench


def _campaign(*flags):
    return bench._campaign(
        "enum",
        "SHORT_FAST",
        0.1,
        1,
        60,
        extra=["--window-hours", "24", "--object-time", "stamped", *flags],
    )


class Refused(unittest.TestCase):
    def setUp(self):
        self.c = _campaign("--mvp", "--advert-arm", "W")
        self.c.mesh.now = 0.0
        self.server = next(iter(self.c.servers.values()))

    def tearDown(self):
        self.c.close()

    def test_a_refused_advert_is_reported_and_not_counted(self):
        self.c._tx_allowed = lambda *args, **kwargs: False
        self.assertTrue(self.c._advertise_whole_window(self.server))
        self.assertEqual(self.c.counters.adverts, 0)
        self.assertEqual(self.c.counters.whole_window_adverts, 0)
        self.c._tx_allowed = lambda *args, **kwargs: True
        self.assertFalse(self.c._advertise_whole_window(self.server))
        self.assertEqual(self.c.counters.adverts, 1)

    def test_the_tick_retries_a_refused_advert_after_sixty_seconds(self):
        self.server.interval_ms = 3_600_000.0
        self.c.rng.uniform = lambda low, high: 1.0
        self.c._advertise_whole_window = lambda server: True
        calls = []
        original = self.c.mesh.at
        self.c.mesh.at = lambda when, fn: calls.append(when) or original(when, fn)
        self.c._tick(self.server)
        self.assertEqual(calls[-1], 60_000.0)

    def test_a_sent_advert_keeps_the_full_interval(self):
        self.server.interval_ms = 3_600_000.0
        self.c.rng.uniform = lambda low, high: 1.0
        self.c._advertise_whole_window = lambda server: False
        calls = []
        original = self.c.mesh.at
        self.c.mesh.at = lambda when, fn: calls.append(when) or original(when, fn)
        self.c._tick(self.server)
        self.assertEqual(calls[-1], 3_600_000.0)

    def test_without_the_preset_a_refusal_keeps_the_full_interval(self):
        c = _campaign("--util-gate", "--advert-arm", "W")
        try:
            c.mesh.now = 0.0
            server = next(iter(c.servers.values()))
            server.interval_ms = 3_600_000.0
            c.rng.uniform = lambda low, high: 1.0
            c._advertise_whole_window = lambda target: True
            calls = []
            original = c.mesh.at
            c.mesh.at = lambda when, fn: calls.append(when) or original(when, fn)
            c._tick(server)
            self.assertEqual(calls[-1], 3_600_000.0)
        finally:
            c.close()


if __name__ == "__main__":
    unittest.main()
