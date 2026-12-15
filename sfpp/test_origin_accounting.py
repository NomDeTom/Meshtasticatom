"""Exact origin accounting: packet metadata survives creation, copies, retries and relays."""

import json
import random
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from sfpp import campaign as C
from sfpp import mesh as M
from sfpp import replay
from sfpp import traffic as T


def _mesh(nodes=8, **kwargs):
    return M.build(
        M.make_config(),
        nodes,
        3000.0,
        random.Random(5),
        hop_limit=3,
        profile="2.8",
        **kwargs,
    )


def _campaign_stub(mesh):
    stub = SimpleNamespace(
        mesh=mesh,
        warmup_ms=0.0,
        observer_mask={},
        observer_by_class={},
        originated_hop_start={},
        originated_hop_start_by_kind={},
        class_campaigns={},
        archived_kinds={"text"},
        generator=SimpleNamespace(warmup_ids=set()),
        servers={},
    )
    stub._note_replay_origination = (
        lambda node, packet: C.Campaign._note_replay_origination(stub, node, packet)
    )
    stub._on_originate = lambda node, packet: C.Campaign._on_originate(stub, node, packet)
    return stub


class PacketFields(unittest.TestCase):
    def test_originate_sets_accounting_metadata_before_the_originate_hook(self):
        mesh = _mesh()
        mesh.no_bit_nodes = frozenset({1})
        seen = []
        mesh.on_originate = lambda node, packet: seen.append(packet)
        packet = mesh.originate(
            1, T.POSITION_APP, 20, kind="position",
            origin_class="proxy", source_ref="ps-1", replay_row=7, proxy=True,
        )
        self.assertIsNotNone(packet)
        hooked = seen[0]
        self.assertEqual(hooked.composer, 1)
        self.assertEqual(hooked.origin_class, "proxy")
        self.assertEqual(hooked.source_ref, "ps-1")
        self.assertEqual(hooked.replay_row, 7)
        self.assertFalse(hooked.relay)
        self.assertEqual(hooked.origin, 1)

    def test_node_class_follows_the_world_no_bit_set(self):
        mesh = _mesh()
        mesh.no_bit_nodes = frozenset({1})
        a = mesh.originate(0, T.POSITION_APP, 20, kind="position")
        b = mesh.originate(1, T.POSITION_APP, 20, kind="position")
        self.assertEqual(a.origin_class, "in_world")
        self.assertEqual(b.origin_class, "no_bit")

    def test_invisible_wins_and_spoofing_keeps_the_composer(self):
        mesh = _mesh()
        mesh.no_bit_nodes = frozenset({2})
        twin = mesh.originate(
            0, T.POSITION_APP, 20, kind="position_invisible", invisible=True
        )
        self.assertEqual(twin.origin_class, "invisible")
        self.assertTrue(twin.invisible)
        spoof = mesh.originate(
            2, T.NODEINFO_APP, 40, kind="nodeinfo_direct", spoof_origin=4
        )
        self.assertEqual(spoof.origin, 4)
        self.assertEqual(spoof.composer, 2)
        self.assertEqual(spoof.origin_class, "no_bit")

    def test_copy_preserves_all_accounting_fields(self):
        mesh = _mesh()
        packet = mesh.originate(
            0, T.POSITION_APP, 20, kind="position",
            origin_class="tail", source_ref="ps-2", replay_row=3, tail=True,
        )
        packet.relay = True
        clone = packet.copy()
        self.assertEqual(clone.composer, packet.composer)
        self.assertEqual(clone.origin_class, "tail")
        self.assertEqual(clone.source_ref, "ps-2")
        self.assertEqual(clone.replay_row, 3)
        self.assertTrue(clone.relay)
        self.assertTrue(clone.tail)


class GateRetry(unittest.TestCase):
    def test_refusal_reports_a_reason(self):
        mesh = _mesh()
        refusal = {}
        with mock.patch.object(M.Node, "channel_utilization_percent", lambda self, now: 30.0):
            with mock.patch.object(M.Node, "utilization_tx_percent", lambda self, now: 0.0):
                self.assertIsNone(
                    mesh.originate(1, T.TELEMETRY_APP, 24, kind="telemetry", refusal=refusal)
                )
        self.assertEqual(refusal["reason"], "gate")

    def test_gate_retry_forwards_every_accounting_and_send_field(self):
        mesh = _mesh(firmware_position_floor=False)
        sent = []
        mesh.on_originate = lambda node, packet: sent.append(packet)
        util = {"value": 30.0}
        with mock.patch.object(
            M.Node, "channel_utilization_percent", lambda self, now: util["value"]
        ), mock.patch.object(M.Node, "utilization_tx_percent", lambda self, now: 0.0):
            self.assertIsNone(
                mesh.originate(
                    1, T.TELEMETRY_APP, 24, kind="telemetry",
                    origin_class="proxy", source_ref="ps-3", replay_row=9,
                    invisible=True, proxy=True, tail=True, synthetic=True,
                    no_lora=True, channel=1, preset="X", periodic_interval_s=30.0,
                )
            )
            util["value"] = 0.0
            mesh.run(60_000)
        self.assertEqual(len(sent), 1)
        packet = sent[0]
        self.assertEqual(packet.composer, 1)
        self.assertEqual(packet.origin_class, "invisible")
        self.assertEqual(packet.source_ref, "ps-3")
        self.assertEqual(packet.replay_row, 9)
        self.assertTrue(packet.invisible)
        self.assertTrue(packet.proxy)
        self.assertTrue(packet.tail)
        self.assertTrue(packet.synthetic)
        self.assertTrue(packet.no_lora)
        self.assertEqual(packet.channel, 1)
        self.assertEqual(packet.preset, "X")


class RelaysAndRetries(unittest.TestCase):
    def test_broadcast_relay_copy_is_marked_relay_and_keeps_origin(self):
        mesh = _mesh()
        packet = mesh.originate(
            0, T.TEXT_MESSAGE_APP, 40, kind="text",
            origin_class="proxy", source_ref="ps-4", replay_row=11, proxy=True,
        )
        self.assertTrue(mesh.perhaps_rebroadcast(1, packet))
        relayed = mesh.nodes[1].queue[-1].packet
        self.assertTrue(relayed.relay)
        self.assertEqual(relayed.composer, 0)
        self.assertEqual(relayed.origin_class, "proxy")
        self.assertEqual(relayed.source_ref, "ps-4")
        self.assertEqual(relayed.replay_row, 11)
        self.assertTrue(relayed.proxy)

    def test_opaque_relay_copy_is_marked_relay_and_keeps_origin(self):
        mesh = _mesh()
        mesh.nodes[1].profile.opaque_relay = True
        packet = M.Packet(mesh.new_packet_id(), 0, T.TEXT_MESSAGE_APP, 40, kind="text")
        packet.opaque = True
        packet.composer = 0
        packet.origin_class = "tail"
        packet.source_ref = "ps-5"
        packet.replay_row = 12
        packet.tail = True
        mesh._relay_opaque(1, packet)
        relayed = mesh.nodes[1].queue[-1].packet
        self.assertTrue(relayed.relay)
        self.assertEqual(relayed.composer, 0)
        self.assertEqual(relayed.origin_class, "tail")
        self.assertEqual(relayed.source_ref, "ps-5")
        self.assertEqual(relayed.replay_row, 12)
        self.assertTrue(relayed.tail)

    def test_originator_and_relay_retries_keep_origin_and_role(self):
        mesh = _mesh()
        packet = mesh.originate(
            0, T.TEXT_MESSAGE_APP, 40, kind="text",
            origin_class="proxy", source_ref="ps-6", replay_row=13, proxy=True,
        )
        captured = []
        mesh.send = lambda node, pkt, token=None: captured.append((node, pkt))
        mesh.nodes[0].reliable[packet.id] = {
            "packet": packet, "left": 2, "initial": 2,
            "token": mesh.at(mesh.now + 1000, lambda: None),
        }
        mesh._do_retransmission(0, packet.id)
        retry = captured[0][1]
        self.assertFalse(retry.relay)
        self.assertEqual(retry.origin_class, "proxy")
        self.assertEqual(retry.source_ref, "ps-6")
        self.assertEqual(retry.replay_row, 13)

        relay = packet.copy()
        relay.relay = True
        captured.clear()
        mesh.nodes[1].reliable[relay.id] = {
            "packet": relay, "left": 2, "initial": 2,
            "token": mesh.at(mesh.now + 1000, lambda: None),
        }
        mesh._do_retransmission(1, relay.id)
        retried = captured[0][1]
        self.assertTrue(retried.relay)
        self.assertEqual(retried.source_ref, "ps-6")

    def test_queue_clamp_and_cancel_keep_the_same_packet_origin(self):
        mesh = _mesh()
        packet = mesh.originate(
            0, T.TEXT_MESSAGE_APP, 40, kind="text",
            origin_class="proxy", source_ref="ps-7", replay_row=14, proxy=True,
        )
        self.assertTrue(mesh.perhaps_rebroadcast(1, packet))
        self.assertTrue(mesh.clamp_to_late_rebroadcast_window(1, packet))
        entry = mesh._cancel_sending(1, packet.id)
        self.assertIsNotNone(entry)
        self.assertEqual(entry.packet.origin_class, "proxy")
        self.assertEqual(entry.packet.source_ref, "ps-7")
        self.assertEqual(entry.packet.replay_row, 14)
        self.assertTrue(entry.packet.relay)


class InvisibleTwins(unittest.TestCase):
    def test_invisible_twin_is_not_seeded_as_an_origination(self):
        mesh = _mesh(firmware_position_floor=False)
        stub = _campaign_stub(mesh)
        mesh.on_originate = stub._on_originate
        cls = T.Class(
            "position_invisible", T.POSITION_APP, 60.0, 20, 0, 1.0,
            invisible=True,
        )
        gen = T.Generator(mesh, random.Random(7), bytes(range(16)), mix=(cls,))
        gen._schedule_one(0, cls, 0.0)
        mesh.run(1000.0)
        self.assertEqual(stub.observer_by_class, {})
        self.assertEqual(stub.originated_hop_start, {})

    def test_invisible_twin_keeps_its_class_when_the_gate_retries_it(self):
        mesh = _mesh(firmware_position_floor=False)
        stub = _campaign_stub(mesh)
        mesh.on_originate = stub._on_originate
        packets = []
        previous = mesh.on_originate

        def hook(node, packet):
            packets.append(packet)
            previous(node, packet)

        mesh.on_originate = hook
        util = {"value": 30.0}
        with mock.patch.object(
            M.Node, "channel_utilization_percent", lambda self, now: util["value"]
        ), mock.patch.object(M.Node, "utilization_tx_percent", lambda self, now: 0.0):
            self.assertIsNone(
                mesh.originate(
                    0, T.TELEMETRY_APP, 24, kind="telemetry", invisible=True
                )
            )
            util["value"] = 0.0
            mesh.run(60_000)
        self.assertEqual(len(packets), 1)
        self.assertTrue(packets[0].invisible)
        self.assertEqual(packets[0].origin_class, "invisible")
        self.assertEqual(stub.observer_by_class, {})
        self.assertEqual(stub.originated_hop_start, {})


class HopByHop(unittest.TestCase):
    def test_intermediate_hops_keep_the_first_composer_and_are_relays(self):
        sent = []
        calls = []

        class MeshStub:
            extra_loss = 0.0
            now = 0.0
            def __init__(self):
                self.nodes = [SimpleNamespace(seen={}) for _ in range(4)]
                self.rssi = [[-60.0] * 4 for _ in range(4)]
                for a in range(4):
                    self.rssi[a][a] = -999.0
                self._id = 10

            def new_packet_id(self):
                self._id += 1
                return self._id

            def node_origin_class(self, node):
                return "no_bit" if node == 0 else "in_world"

            def send(self, node, packet):
                sent.append((node, packet))

            def _lost_to_phy(self, rssi, length):
                return False

            def airtime_ms(self, length):
                return 10.0

            def slot_time_ms(self, node):
                return 1.0

            def at(self, when, fn):
                calls.append(fn)

        fake = SimpleNamespace(
            mesh=MeshStub(),
            opts=SimpleNamespace(sr_retries=0),
            rng=random.Random(1),
            servers={},
            _deliver_sr=lambda *a, **k: None,
            _shrink_failure=lambda *a, **k: None,
        )
        path = [0, 1, 2]
        C.Campaign._unicast_hop(fake, path, 0, "sr:item_request", b"x", 20, 0)
        C.Campaign._unicast_hop(fake, path, 1, "sr:item_request", b"x", 20, 0)
        first = sent[0][1]
        second = sent[1][1]
        self.assertEqual(first.origin, 0)
        self.assertEqual(first.composer, 0)
        self.assertEqual(first.origin_class, "no_bit")
        self.assertFalse(first.relay)
        self.assertEqual(second.origin, 1)
        self.assertEqual(second.composer, 0)
        self.assertEqual(second.origin_class, "no_bit")
        self.assertTrue(second.relay)


class ReplayMetadata(unittest.TestCase):
    def test_replay_row_class_and_flags_reach_originate_before_delivery(self):
        mesh = _mesh()
        seen = []
        mesh.on_originate = lambda node, packet: seen.append(packet)
        generator = SimpleNamespace(
            mesh=mesh,
            warmup_until_ms=0,
            warmup_ids=set(),
            _count=lambda kind, node: None,
        )
        packet = {
            "t": 0.0, "src": 2, "portnum": 3, "length": 20,
            "proxy": True, "tail": False, "synthetic": False,
        }
        replay.emit(generator, packet)
        hooked = seen[0]
        self.assertTrue(hooked.proxy)
        self.assertEqual(hooked.origin_class, "proxy")
        self.assertEqual(hooked.composer, 2)


if __name__ == "__main__":
    unittest.main()
