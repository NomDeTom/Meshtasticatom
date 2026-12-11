"""A replay can supply only the outside rows while the generator supplies the in-world traffic."""

import unittest

from sfpp import replay as R


class FakeMesh:
    def __init__(self):
        self.events = []

    def at(self, when, callback):
        self.events.append((when, callback))


class FakeGenerator:
    def __init__(self, packets):
        self.replay = {"window": [0.0, 3600.0], "packets": packets}
        self.mesh = FakeMesh()


class ScheduleSelection(unittest.TestCase):
    def _select(self, packets, function):
        generator = FakeGenerator(packets)
        original = R.emit
        emitted = []
        R.emit = lambda gen, packet: emitted.append(packet["src"])
        try:
            function(generator, 3_600_000.0)
            for _when, callback in generator.mesh.events:
                callback()
        finally:
            R.emit = original
        return emitted

    def test_full_schedule_emits_every_row(self):
        packets = [
            {"t": 10.0, "src": 0},
            {"t": 20.0, "src": 1, "proxy": True},
            {"t": 30.0, "src": 2, "tail": True},
        ]
        self.assertEqual(self._select(packets, R.schedule), [0, 1, 2])

    def test_proxy_tail_injection_drops_the_in_world_rows(self):
        packets = [
            {"t": 10.0, "src": 0},
            {"t": 20.0, "src": 1, "proxy": True},
            {"t": 30.0, "src": 2, "tail": True},
        ]
        self.assertEqual(self._select(packets, R.schedule_proxy_tail), [1, 2])


if __name__ == "__main__":
    unittest.main()
