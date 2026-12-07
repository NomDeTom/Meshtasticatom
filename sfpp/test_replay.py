"""Packet replay: schedule captured packets with their times, classes and entry hop limits."""

import unittest
from types import SimpleNamespace

from . import replay
from . import traffic as T


class FakePacket:
    id = 1


class FakeMesh:
    def __init__(self):
        self.times = []
        self.scheduled = []
        self.emitted = []

    def at(self, when, fn):
        self.times.append(when)
        self.scheduled.append(fn)

    def originate(self, node, portnum, length, kind=None, hop_limit=None):
        self.emitted.append((node, portnum, length, kind, hop_limit))
        return FakePacket()


class FakeGenerator:
    warmup_until_ms = 0
    warmup_ids = set()

    def __init__(self, mesh, data):
        self.mesh = mesh
        self.replay = data
        self.counted = []

    def _count(self, kind, node):
        self.counted.append((kind, node))


def data():
    return {
        "window": [1000.0, 1003.0],
        "packets": [
            {"t": 1000.5, "src": 3, "portnum": 4, "length": 50, "proxy": False},
            {"t": 1002.7, "src": 5, "portnum": 67, "length": 60, "proxy": True,
             "hop_limit": 4},
            {"t": 1003.5, "src": 7, "portnum": 3, "length": 40, "proxy": False},
        ],
    }


class Count(unittest.TestCase):
    def test_an_unlisted_kind_is_counted_not_a_key_error(self):
        gen = SimpleNamespace(
            originated={}, originated_by_role={}, warmup_until_ms=0, bin_ms=0,
            mesh=SimpleNamespace(now=0.0, nodes=[SimpleNamespace(role="CLIENT")]),
            _note_origination=lambda name: None,
        )
        T.Generator._count(gen, "neighbourinfo", 0)
        self.assertEqual(gen.originated["neighbourinfo"], 1)
        self.assertEqual(gen.originated_by_role["neighbourinfo"], {"CLIENT": 1})


class Replay(unittest.TestCase):
    def test_schedule_maps_capture_times_and_keeps_proxy_hop_limit(self):
        mesh = FakeMesh()
        gen = FakeGenerator(mesh, data())
        replay.schedule(gen, 2 * 3600 * 1000)
        self.assertEqual(mesh.times, [500.0, 2700.0, 3500.0])
        for fn in mesh.scheduled:
            fn()
        self.assertEqual(mesh.emitted, [(3, 4, 50, "nodeinfo", None),
                                        (5, 67, 60, "telemetry", 4),
                                        (7, 3, 40, "position", None)])
        self.assertEqual(gen.counted, [("nodeinfo", 3), ("telemetry", 5),
                                       ("position", 7)])

    def test_text_and_neighbourinfo_replay_with_their_classes(self):
        mesh = FakeMesh()
        replay_data = {"window": [1000.0, 1001.0], "packets": [
            {"t": 1000.5, "src": 3, "portnum": 1, "length": 60},
            {"t": 1000.6, "src": 4, "portnum": 71, "length": 42},
        ]}
        gen = FakeGenerator(mesh, replay_data)
        replay.schedule(gen, 2 * 3600 * 1000)
        for fn in mesh.scheduled:
            fn()
        self.assertEqual(mesh.emitted, [(3, 1, 60, "text", None),
                                        (4, 71, 42, "neighbourinfo", None)])

    def test_packets_outside_the_run_are_dropped(self):
        mesh = FakeMesh()
        gen = FakeGenerator(mesh, data())
        replay.schedule(gen, 1000)
        self.assertEqual(mesh.times, [500.0])


if __name__ == "__main__":
    unittest.main()
