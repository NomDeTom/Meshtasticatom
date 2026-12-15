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
        R.emit = lambda gen, packet, replay_row=None: emitted.append(packet["src"])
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


class _Out:
    pass


class _EmitMesh:
    def __init__(self):
        self.arguments = None
        self.out = None

    def node_origin_class(self, node):
        return "in_world"

    def originate(self, node, portnum, length, **kwargs):
        self.arguments = dict(node=node, portnum=portnum, length=length, **kwargs)
        self.out = _Out()
        self.out.proxy = bool(kwargs.get("proxy", False))
        self.out.tail = bool(kwargs.get("tail", False))
        self.out.synthetic = bool(kwargs.get("synthetic", False))
        self.out.invisible = bool(kwargs.get("invisible", False))
        self.out.origin_class = kwargs.get("origin_class")
        self.out.source_ref = kwargs.get("source_ref")
        self.out.replay_row = kwargs.get("replay_row")
        return self.out


class _EmitGenerator:
    def __init__(self):
        self.mesh = _EmitMesh()
        self.warmup_until_ms = 0
        self.warmup_ids = set()
        self.counted = []

    def _count(self, kind, source):
        self.counted.append((kind, source))


class SyntheticRow(unittest.TestCase):
    """A synthetic replay row is carried as a flag to the mesh and the run document."""

    def test_the_flag_reaches_the_packet(self):
        generator = _EmitGenerator()
        R.emit(generator, {"t": 1.0, "src": 5, "portnum": 1, "length": 40,
                           "hop_limit": 2, "synthetic": True})
        self.assertTrue(generator.mesh.arguments["synthetic"])
        self.assertTrue(generator.mesh.out.synthetic)
        self.assertFalse(generator.mesh.out.proxy)
        self.assertFalse(generator.mesh.out.tail)

    def test_a_plain_row_is_not_synthetic(self):
        generator = _EmitGenerator()
        R.emit(generator, {"t": 1.0, "src": 5, "portnum": 1, "length": 40, "hop_limit": 2})
        self.assertFalse(generator.mesh.arguments["synthetic"])
        self.assertFalse(generator.mesh.out.synthetic)
