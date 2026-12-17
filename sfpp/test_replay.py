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
        self.details = []

    def at(self, when, fn):
        self.times.append(when)
        self.scheduled.append(fn)

    def node_origin_class(self, node):
        return "in_world"

    def originate(self, node, portnum, length, kind=None, hop_limit=None,
                  skip_hop_policy=False, destination=None, want_ack=False,
                  want_response=False, no_lora=False, reply_id=0, proxy=False,
                  tail=False, synthetic=False, origin_class=None,
                  source_ref=None, replay_row=None, invisible=False, refusal=None):
        self.emitted.append((node, portnum, length, kind, hop_limit, skip_hop_policy))
        self.details.append({
            "destination": destination, "want_ack": want_ack,
            "want_response": want_response, "no_lora": no_lora, "reply_id": reply_id,
        })
        packet = FakePacket()
        packet.proxy = bool(proxy)
        packet.tail = bool(tail)
        packet.synthetic = bool(synthetic)
        packet.invisible = bool(invisible)
        packet.origin_class = origin_class
        packet.source_ref = source_ref
        packet.replay_row = replay_row
        return packet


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
    def test_originate_sets_the_proxy_tag_before_delivery(self):
        import random
        from . import mesh as M

        mesh = M.build(M.make_config(), 3, 1000.0, random.Random(1), hop_limit=3, profile="2.8")
        packet = mesh.originate(0, 3, 20, proxy=True, tail=True)
        self.assertIsNotNone(packet)
        self.assertTrue(packet.proxy)
        self.assertTrue(packet.tail)

    def test_a_relay_copy_keeps_the_replay_flags(self):
        import random
        from . import mesh as M

        mesh = M.build(M.make_config(), 3, 1000.0, random.Random(1), hop_limit=3, profile="2.8")
        packet = mesh.originate(
            0, 3, 20, kind="position", proxy=True, tail=True, synthetic=True
        )
        clone = packet.copy()
        self.assertTrue(clone.proxy)
        self.assertTrue(clone.tail)
        self.assertTrue(clone.synthetic)
        self.assertEqual(clone.position_cell, packet.position_cell)

    def test_a_proxy_packet_is_tagged_proxy_and_tail(self):
        mesh = FakeMesh()
        generator = FakeGenerator(mesh, {})
        returned = []
        original = mesh.originate

        def cap(*args, **kwargs):
            packet = original(*args, **kwargs)
            returned.append(packet)
            return packet

        mesh.originate = cap
        replay.emit(generator, {"t": 0.0, "src": 3, "portnum": 3, "length": 20,
                                "proxy": True, "tail": False, "hop_limit": 3})
        self.assertTrue(returned[0].proxy)
        self.assertFalse(returned[0].tail)

    def test_a_rehomed_tail_row_keeps_the_canonical_tail_class(self):
        mesh = FakeMesh()
        generator = FakeGenerator(mesh, {})
        returned = []
        original = mesh.originate

        def cap(*args, **kwargs):
            packet = original(*args, **kwargs)
            returned.append(packet)
            return packet

        mesh.originate = cap
        row = {"t": 0.0, "src": 7, "portnum": 3, "length": 20,
               "proxy": True, "tail": False, "hidden_host": True,
               "hop_limit": 3}
        self.assertEqual(replay.row_origin_class(mesh, row), "tail")
        replay.emit(generator, row)
        self.assertEqual(returned[0].origin_class, "tail")
        self.assertFalse(returned[0].proxy)
        self.assertTrue(returned[0].tail)
        explicit = dict(row, origin_class="proxy")
        self.assertEqual(replay.row_origin_class(mesh, explicit), "proxy")

    def test_an_unlisted_kind_is_counted_not_a_key_error(self):
        gen = SimpleNamespace(
            originated={}, originated_by_role={}, originated_by_sender={},
            warmup_until_ms=0, bin_ms=0,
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
        self.assertEqual(mesh.emitted, [(3, 4, 50, "nodeinfo", None, True),
                                        (5, 67, 60, "telemetry", 4, True),
                                        (7, 3, 40, "position", None, True)])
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
        self.assertEqual(mesh.emitted, [(3, 1, 60, "text", None, True),
                                        (4, 71, 42, "neighbourinfo", None, True)])

    def test_a_directed_replay_keeps_its_destination_and_kind(self):
        mesh = FakeMesh()
        replay_data = {"window": [1000.0, 1001.0], "packets": [
            {"t": 1000.5, "src": 3, "portnum": 4, "length": 50, "dst": 9,
             "kind": "nodeinfo_reply"},
        ]}
        gen = FakeGenerator(mesh, replay_data)
        replay.schedule(gen, 2 * 3600 * 1000)
        for fn in mesh.scheduled:
            fn()
        self.assertEqual(mesh.details[0]["destination"], 9)
        self.assertFalse(mesh.details[0]["no_lora"])
        self.assertEqual(gen.counted, [("nodeinfo_reply", 3)])

    def test_a_nolora_replay_is_marked_as_not_flooded(self):
        mesh = FakeMesh()
        replay_data = {"window": [1000.0, 1001.0], "packets": [
            {"t": 1000.5, "src": 3, "portnum": 71, "length": 42,
             "kind": "neighbourinfo_nolora", "nolora": True},
        ]}
        gen = FakeGenerator(mesh, replay_data)
        replay.schedule(gen, 2 * 3600 * 1000)
        for fn in mesh.scheduled:
            fn()
        self.assertTrue(mesh.details[0]["no_lora"])
        self.assertEqual(gen.counted, [("neighbourinfo_nolora", 3)])

    def test_a_refused_packet_is_not_counted_as_originated(self):
        class Refusing(FakeMesh):
            def originate(self, node, portnum, length, kind=None, hop_limit=None,
                          skip_hop_policy=False, **kwargs):
                return None
        mesh = Refusing()
        gen = FakeGenerator(mesh, {"window": [1000.0, 1001.0], "packets": [
            {"t": 1000.5, "src": 3, "portnum": 4, "length": 50},
        ]})
        replay.schedule(gen, 2 * 3600 * 1000)
        for fn in mesh.scheduled:
            fn()
        self.assertEqual(gen.counted, [])

    def test_mask_observers_are_integer_world_indices(self):
        self.assertEqual(replay.mask_observers({"3": [], "9": []}), {3, 9})
        self.assertEqual(replay.mask_observers(None), set())

    def test_packets_outside_the_run_are_dropped(self):
        mesh = FakeMesh()
        gen = FakeGenerator(mesh, data())
        replay.schedule(gen, 1000)
        self.assertEqual(mesh.times, [500.0])


class ReplayOrigination(unittest.TestCase):
    def test_an_unheard_packet_is_seeded_with_no_observers(self):
        from . import campaign
        from types import SimpleNamespace
        fake = SimpleNamespace(
            observer_mask={}, observer_by_class={},
            mesh=SimpleNamespace(now=123.0),
        )
        packet = SimpleNamespace(
            destination=campaign.M.BROADCAST, kind="position", portnum=3,
            id=9, origin=4,
        )
        campaign.Campaign._note_replay_origination(fake, 4, packet)
        entry = fake.observer_by_class["position"][9]
        self.assertEqual(entry["observers"], set())
        self.assertEqual(entry["sender"], 4)
        self.assertEqual(entry["sim_t"], 123.0)
        self.assertFalse(entry["proxy"])

    def test_a_proxy_seed_carries_the_proxy_tag(self):
        from . import campaign
        from types import SimpleNamespace
        fake = SimpleNamespace(observer_mask={}, observer_by_class={}, mesh=SimpleNamespace(now=1.0))
        packet = SimpleNamespace(destination=campaign.M.BROADCAST, kind="position", portnum=3,
                                 id=10, origin=4, proxy=True, tail=True)
        campaign.Campaign._note_replay_origination(fake, 4, packet)
        entry = fake.observer_by_class["position"][10]
        self.assertTrue(entry["proxy"])
        self.assertTrue(entry["tail"])

    def test_no_seed_without_a_mask(self):
        from . import campaign
        from types import SimpleNamespace
        fake = SimpleNamespace(
            observer_mask=None, observer_by_class={},
            mesh=SimpleNamespace(now=123.0),
        )
        packet = SimpleNamespace(
            destination=campaign.M.BROADCAST, kind="position", portnum=3,
            id=9, origin=4,
        )
        campaign.Campaign._note_replay_origination(fake, 4, packet)
        self.assertEqual(fake.observer_by_class, {})


if __name__ == "__main__":
    unittest.main()
