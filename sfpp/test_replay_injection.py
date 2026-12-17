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


class _CloneOut:
    _next = 1

    def __init__(self, **kwargs):
        self.id = _CloneOut._next
        _CloneOut._next += 1
        self.proxy = bool(kwargs.get("proxy", False))
        self.tail = bool(kwargs.get("tail", False))
        self.synthetic = bool(kwargs.get("synthetic", False))
        self.invisible = bool(kwargs.get("invisible", False))
        self.origin_class = kwargs.get("origin_class")


class _CloneMesh:
    def __init__(self):
        self.events = []
        self.calls = []

    def at(self, when, callback):
        self.events.append((when, callback))

    def node_origin_class(self, node):
        return "in_world"

    def originate(self, node, portnum, length, **kwargs):
        self.calls.append({"node": node, "portnum": portnum, "length": length, **kwargs})
        return _CloneOut(**kwargs)


class _CloneGenerator:
    def __init__(self, packets):
        import random
        self.mesh = _CloneMesh()
        self.replay = {"window": [1000.0, 10000.0], "packets": packets}
        self.warmup_until_ms = 0
        self.warmup_ids = set()
        self.counted = []
        self.rng = random.Random(17)

    def _count(self, kind, source):
        self.counted.append((kind, source))


def _outside_data():
    return [
        {"t": 1000.5, "src": 3, "portnum": 4, "length": 50, "hop_limit": 3},
        {"t": 1000.7, "src": 5, "portnum": 67, "length": 60, "hop_limit": 4,
         "proxy": True, "source_id": "ps-1", "position_key": "ps-1",
         "position_change_share": 0.2},
        {"t": 1000.9, "src": 6, "portnum": 3, "length": 26, "hop_limit": 2,
         "tail": True, "source_id": "ps-2"},
        {"t": 1001.1, "src": 7, "portnum": 1, "length": 32, "hop_limit": 1,
         "proxy": True, "source_id": "ps-3"},
    ]


class OutsideInvisibleClones(unittest.TestCase):
    def _run(self, scale=None, packets=None):
        generator = _CloneGenerator(packets or _outside_data())
        if scale is None:
            R.schedule_proxy_tail(generator, 3_600_000.0)
        else:
            R.schedule_proxy_tail(generator, 3_600_000.0, invisible_scale=scale)
        events = list(generator.mesh.events)
        for _when, callback in events:
            callback()
        return generator, events

    def test_scale_zero_is_the_legacy_schedule(self):
        base_gen, base_events = self._run()
        off_gen, off_events = self._run(0.0)
        self.assertEqual([w for w, _ in base_events], [w for w, _ in off_events])
        self.assertEqual(base_gen.mesh.calls, off_gen.mesh.calls)
        self.assertEqual(base_gen.counted, off_gen.counted)
        self.assertEqual(len(off_gen.mesh.calls), 3)
        self.assertTrue(all(not call["invisible"] for call in off_gen.mesh.calls))
        self.assertEqual(
            [call["replay_row"] for call in off_gen.mesh.calls], [1, 2, 3]
        )

    def test_scale_one_clones_every_outside_row_with_source_and_host(self):
        generator, _events = self._run(scale=1.0)
        calls = generator.mesh.calls
        self.assertEqual(len(calls), 6)
        visible = [call for call in calls if not call["invisible"]]
        invisible = [call for call in calls if call["invisible"]]
        self.assertEqual(len(visible), 3)
        self.assertEqual(len(invisible), 3)
        for vis, clone in zip(visible, invisible):
            self.assertEqual(clone["node"], vis["node"])
            self.assertEqual(clone["portnum"], vis["portnum"])
            self.assertEqual(clone["length"], vis["length"])
            self.assertEqual(clone["hop_limit"], vis["hop_limit"])
            self.assertEqual(clone["source_ref"], vis["source_ref"])
            self.assertEqual(clone.get("position_key"), vis.get("position_key"))
            self.assertEqual(clone.get("position_change_share"),
                             vis.get("position_change_share"))
            self.assertTrue(clone["proxy"] or clone["tail"])
            self.assertEqual(clone["origin_class"], "invisible")
            self.assertIsNone(clone["replay_row"])
        self.assertEqual(len(generator.counted), 3)

    def test_fractional_and_multiples_are_deterministic(self):
        packets = []
        for i in range(20):
            packets.append({
                "t": 1001.0 + i, "src": 3 + (i % 3), "portnum": 3,
                "length": 26, "hop_limit": 2,
                "proxy": i % 2 == 0, "tail": i % 2 == 1,
                "source_id": "src-%d" % (i % 5),
                "capture_packet_id": 500 + i,
            })
        first, _ = self._run(scale=0.5, packets=packets)
        second, _ = self._run(scale=0.5, packets=packets)
        self.assertEqual(first.mesh.calls, second.mesh.calls)
        clones = [c for c in first.mesh.calls if c["invisible"]]
        self.assertGreater(len(clones), 0)
        self.assertLess(len(clones), 20)
        one_half, _ = self._run(scale=1.5, packets=packets)
        clones15 = [c for c in one_half.mesh.calls if c["invisible"]]
        self.assertGreater(len(clones15), 20)
        self.assertLessEqual(len(clones15), 40)

    def test_fractional_clones_key_on_stable_capture_identity_only(self):
        def packets(reverse=False, mutate=False):
            rows = []
            for i in range(24):
                row = {
                    "t": 2000.0 + i * 0.25, "src": 2 + (i % 4),
                    "portnum": 3, "length": 26, "hop_limit": 2,
                    "proxy": True, "source_id": "src-%d" % (i % 4),
                    "capture_packet_id": 100 + i,
                }
                if mutate:
                    row.update({
                        "src": 30 + (i % 7), "length": 70 + i,
                        "hop_limit": 1 + (i % 4), "tail": True, "proxy": False,
                        "position_key": "field-%d" % i,
                        "position_change_share": 0.1 * (i % 5),
                    })
                rows.append(row)
            if reverse:
                rows.reverse()
            return rows

        def clone_count(rows, scale):
            generator = _CloneGenerator(rows)
            R.schedule_proxy_tail(generator, 3_600_000.0, invisible_scale=scale)
            for _when, callback in list(generator.mesh.events):
                callback()
            return sum(1 for call in generator.mesh.calls if call["invisible"])

        base = clone_count(packets(), 0.5)
        self.assertGreater(base, 0)
        self.assertLess(base, 24)
        self.assertEqual(clone_count(packets(reverse=True, mutate=True), 0.5), base)

    def test_the_shared_rng_is_never_touched(self):
        generator = _CloneGenerator(_outside_data())
        before = generator.rng.getstate()
        R.schedule_proxy_tail(generator, 3_600_000.0, invisible_scale=2.5)
        self.assertEqual(generator.rng.getstate(), before)
        for _when, callback in generator.mesh.events:
            callback()
        self.assertEqual(generator.rng.getstate(), before)
        self.assertGreater(
            sum(1 for call in generator.mesh.calls if call["invisible"]), 0
        )
