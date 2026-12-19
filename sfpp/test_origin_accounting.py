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
        _oa_offered=C._origin_bucket(),
        _oa_replay_offered=C._origin_bucket(),
        _oa_generated_offered=C._origin_bucket(),
        _oa_warmup=C._origin_bucket(),
        _oa_offered_packets={},
    )
    stub._note_replay_origination = (
        lambda node, packet: C.Campaign._note_replay_origination(stub, node, packet)
    )
    stub._origin_class_of = lambda packet: C.Campaign._origin_class_of(stub, packet)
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
        mesh.nodes[0].queue.clear()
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
        mesh.nodes[1].queue.clear()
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


def _write_replay(path, packets, span_s=2.0):
    # The window must cover the whole run: campaign.check_run_coverage refuses shorter ones.
    doc = {
        "window": [1000.0, 1000.0 + span_s],
        "warmup_s": 0,
        "half_window_s": 300,
        "mask": {"0": [[1000.0, 1003.0]], "1": [[1000.0, 1003.0]],
                 "2": [[1000.0, 1003.0]]},
        "packets": packets,
    }
    Path(path).write_text(json.dumps(doc))


def _replay_campaign(tmpdir, packets, hours=0.0006):
    path = Path(tmpdir) / "replay.json"
    _write_replay(path, packets, span_s=max(2.0, hours * 3600.0))
    opts = C.build_parser(length_defaults="legacy").parse_args([
        "--nodes", "4", "--area", "1000", "--min-dist", "10",
        "--servers", "1", "--protocol", "none", "--hours", str(hours),
        "--no-charts", "--traffic-profile", "neutral",
        "--preset", "SHORT_FAST", "--region", "US",
        "--no-position-floor", "--no-position-relay-dedup",
        "--no-duty-cycle", "--replay", str(path), "--warmup-hours", "0",
    ])
    return C.Campaign(opts, 7)


def _sum_dict(mapping):
    return sum(mapping.values())


class OriginAccountingDocument(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        packets = [
            {"t": 1000.1, "src": 0, "portnum": 3, "length": 20,
             "proxy": False, "hop_limit": 3},
            {"t": 1000.2, "src": 1, "portnum": 3, "length": 20,
             "proxy": True, "hop_limit": 3, "source_id": "ps-1"},
            {"t": 1000.3, "src": 2, "portnum": 1, "length": 40,
             "proxy": False, "tail": True, "hop_limit": 3, "source_id": "ps-2"},
        ]
        self.c = _replay_campaign(self._tmp.name, packets)
        self.c.mesh.no_bit_nodes = frozenset({3})
        self.c._target_observers = {0, 1, 2, 3}
        self.c.mesh.at(
            50.0, lambda: self.c.mesh.originate(
                0, T.POSITION_APP, 20, kind="position")
        )
        self.c.mesh.at(
            60.0, lambda: self.c.mesh.originate(
                3, T.POSITION_APP, 20, kind="position")
        )
        self.c.mesh.at(
            70.0, lambda: self.c.mesh.originate(
                0, T.TELEMETRY_APP, 24, kind="telemetry", invisible=True)
        )
        self.report = self.c.run()
        self.oa = self.report["origin_accounting"]

    def tearDown(self):
        self.c.close()
        self._tmp.cleanup()

    def test_header_and_schema(self):
        self.assertEqual(self.oa["schema"], "sfpp-origin-accounting-v1")
        self.assertTrue(self.oa["source_exact"])
        self.assertEqual(self.oa["in_world_count"], 3)
        self.assertEqual(self.oa["no_bit_start"], 3)

    def test_offered_splits_reconcile(self):
        offered = self.oa["offered"]
        for key in ("total", "by_origin", "by_origin_kind", "by_source"):
            self.assertIn(key, offered)
        self.assertEqual(_sum_dict(offered["by_origin"]), offered["total"])
        self.assertEqual(
            sum(sum(k.values()) for k in offered["by_origin_kind"].values()),
            offered["total"],
        )
        for origin, by_kind in offered["by_origin_kind"].items():
            self.assertEqual(sum(by_kind.values()), offered["by_origin"][origin])
        self.assertEqual(
            offered["total"],
            offered["replay"]["total"] + offered["generated"]["total"],
        )
        self.assertEqual(
            _sum_dict(offered["by_source"]),
            offered["by_origin"].get("proxy", 0)
            + offered["by_origin"].get("tail", 0),
        )
        self.assertEqual(offered["by_origin"].get("invisible"), 1)
        self.assertEqual(offered["by_origin"].get("no_bit"), 1)

    def test_replay_rows_are_literal_and_suppressed_rows_are_visible(self):
        offered = self.oa["offered"]
        self.assertEqual(len(offered["replay_rows"]), 3)
        self.assertEqual(offered["attempted"], 3)
        self.assertEqual(offered["replay"]["composed"], 3)
        rows = {row["replay_row"]: row for row in offered["replay_rows"]}
        self.assertEqual(rows[1]["origin_class"], "proxy")
        self.assertEqual(rows[1]["source_ref"], "ps-1")
        self.assertTrue(rows[1]["composed"])
        self.assertIsNone(rows[1]["refusal_reason"])
        self.assertEqual(rows[2]["origin_class"], "tail")
        self.assertEqual(rows[2]["source_ref"], "ps-2")

    def test_transmissions_rebroadcasts_and_airtime_are_exact(self):
        transmitted = self.oa["transmitted"]
        rebroadcast = self.oa["rebroadcast"]
        airtime = self.oa["airtime_ms"]
        for bucket in (transmitted, rebroadcast):
            self.assertEqual(_sum_dict(bucket["by_origin"]), bucket["total"])
            self.assertEqual(
                sum(sum(k.values()) for k in bucket["by_origin_kind"].values()),
                bucket["total"],
            )
        self.assertAlmostEqual(
            _sum_dict(airtime["by_origin"]), airtime["total"], places=3
        )
        self.assertAlmostEqual(
            sum(sum(k.values()) for k in airtime["by_origin_kind"].values()),
            airtime["total"], places=3,
        )
        self.assertEqual(transmitted["total"], self.c.mesh.stats["transmissions"]
                         - rebroadcast["total"])
        self.assertEqual(rebroadcast["total"], self.c.mesh.stats["rebroadcasts"])
        self.assertEqual(
            transmitted["total"] + rebroadcast["total"],
            self.c.mesh.stats["transmissions"],
        )
        self.assertAlmostEqual(
            airtime["total"], self.c.mesh.stats["airtime_ms"], places=5
        )
        self.assertAlmostEqual(
            _sum_dict(airtime["by_role"]["origination"]["by_origin"])
            + _sum_dict(airtime["by_role"]["rebroadcast"]["by_origin"]),
            airtime["total"],
            places=3,
        )
        self.assertEqual(
            _sum_dict(transmitted["by_source"]),
            transmitted["by_origin"].get("proxy", 0)
            + transmitted["by_origin"].get("tail", 0),
        )

    def test_heard_is_attributed_per_gateway_and_reconciles_to_the_total(self):
        heard = self.oa["heard"]
        self.assertEqual(_sum_dict(heard["by_origin"]), heard["total"])
        self.assertEqual(
            set(heard["by_gateway"]),
            {str(i) for i in self.c._target_observers},
        )
        self.assertEqual(
            sum(gw["total"] for gw in heard["by_gateway"].values()),
            heard["total"],
        )
        for gw in heard["by_gateway"].values():
            self.assertEqual(_sum_dict(gw["by_origin"]), gw["total"])
            self.assertEqual(
                sum(sum(k.values()) for k in gw["by_origin_kind"].values()),
                gw["total"],
            )
        self.assertEqual(heard["by_origin"].get("invisible"), None)
        self.assertGreater(heard["total"], 0)
        self.assertIn("per_node_receptions", self.oa)

    def test_packet_metadata_survives_into_observer_packets_and_reception_maps(self):
        proxy_rows = [
            row for row in self.report["observer_packets"]
            if row["kind"] == "position" and row.get("proxy")
        ]
        self.assertTrue(proxy_rows)
        row = proxy_rows[0]
        self.assertEqual(row["origin_class"], "proxy")
        self.assertEqual(row["source_ref"], "ps-1")
        self.assertIsNotNone(row["replay_row"])
        self.assertTrue(self.c.heard_provenance)
        for rows in self.c.heard_provenance.values():
            for info in rows.values():
                self.assertIn(info["origin_class"], (
                    "in_world", "no_bit", "proxy", "tail", "synthetic", "invisible"
                ))
                self.assertIsNotNone(info["origin_class"])

    def test_invisible_twins_never_enter_observer_or_heard_records(self):
        self.assertNotIn(
            "invisible",
            {row.get("origin_class") for row in self.report["observer_packets"]},
        )
        for rows in self.c.heard_provenance.values():
            for info in rows.values():
                self.assertNotEqual(info["origin_class"], "invisible")

    def test_offered_reconciles_with_packets_that_reached_origination(self):
        offered = self.oa["offered"]
        self.assertEqual(
            offered["offered_not_transmitted"],
            offered["total"] - offered["transmitted_distinct"],
        )
        self.assertGreaterEqual(offered["offered_not_transmitted"], 0)
        self.assertGreaterEqual(offered["originator_retries"], 0)


class ReplayRefusalLedger(unittest.TestCase):
    def tearDown(self):
        self.c.close()
        self._tmp.cleanup()

    def test_a_suppressed_row_is_listed_with_its_reason_and_excluded_from_totals(self):
        self._tmp = tempfile.TemporaryDirectory()
        packets = [
            {"t": 1000.1, "src": 0, "portnum": 3, "length": 20,
             "proxy": False, "hop_limit": 3},
            {"t": 1000.2, "src": 3, "portnum": 3, "length": 20,
             "proxy": True, "hop_limit": 3, "source_id": "ps-offline"},
            {"t": 1000.3, "src": 2, "portnum": 1, "length": 40,
             "proxy": False, "tail": True, "hop_limit": 3, "source_id": "ps-tail"},
        ]
        self.c = _replay_campaign(self._tmp.name, packets)
        self.c._target_observers = {0, 1, 2}
        self.c.mesh.nodes[3].online = False
        report = self.c.run()
        offered = report["origin_accounting"]["offered"]
        self.assertEqual(offered["attempted"], 3)
        self.assertEqual(offered["replay"]["composed"], 2)
        self.assertEqual(offered["suppressed_by_reason"], {"offline": 1})
        rows = {row["replay_row"]: row for row in offered["replay_rows"]}
        self.assertFalse(rows[1]["composed"])
        self.assertEqual(rows[1]["refusal_reason"], "offline")
        self.assertEqual(rows[1]["origin_class"], "proxy")
        self.assertEqual(rows[1]["source_ref"], "ps-offline")
        self.assertEqual(offered["replay"]["by_origin"].get("proxy"), None)
        self.assertEqual(offered["total"], 2)


class OriginateRefusalReasons(unittest.TestCase):
    def test_offline_duty_gate_and_position_floor_reasons(self):
        mesh = _mesh(firmware_position_floor=True)
        first = {}
        mesh.originate(0, T.POSITION_APP, 20, kind="position", refusal=first)
        self.assertIsNone(first["reason"])
        later = {}
        mesh.now = 3600_000.0
        self.assertIsNone(mesh.originate(
            0, T.POSITION_APP, 20, kind="position",
            position_interval_s=3600.0, refusal=later,
        ))
        self.assertEqual(later["reason"], "position_floor")

        offline = {}
        mesh.nodes[1].online = False
        self.assertIsNone(mesh.originate(1, T.POSITION_APP, 20, kind="position",
                                         refusal=offline))
        self.assertEqual(offline["reason"], "offline")

        duty = {}
        mesh.nodes[1].online = True
        mesh.duty_cycle_percent = -1.0
        self.assertIsNone(mesh.originate(1, T.POSITION_APP, 20, kind="position",
                                         refusal=duty))
        self.assertEqual(duty["reason"], "duty")

        gate = {}
        mesh.duty_cycle_percent = None
        with mock.patch.object(M.Node, "channel_utilization_percent",
                               lambda self, now: 30.0), mock.patch.object(
                M.Node, "utilization_tx_percent", lambda self, now: 0.0):
            self.assertIsNone(mesh.originate(
                1, T.TELEMETRY_APP, 24, kind="telemetry", refusal=gate))
        self.assertEqual(gate["reason"], "gate")


class ReplaySourceIds(unittest.TestCase):
    def test_missing_source_id_gives_a_class_only_split_and_source_exact_false(self):
        with tempfile.TemporaryDirectory() as tmp:
            packets = [
                {"t": 1000.1, "src": 0, "portnum": 3, "length": 20,
                 "proxy": False, "hop_limit": 3},
                {"t": 1000.2, "src": 1, "portnum": 3, "length": 20,
                 "proxy": True, "hop_limit": 3},
            ]
            campaign = _replay_campaign(tmp, packets)
            campaign._target_observers = {0, 1, 2}
            try:
                report = campaign.run()
            finally:
                campaign.close()
            oa = report["origin_accounting"]
            self.assertFalse(oa["source_exact"])
            self.assertEqual(oa["offered"]["by_origin"].get("proxy"), 1)
            self.assertEqual(oa["offered"]["by_source"], {})
            rows = {row["replay_row"]: row for row in oa["offered"]["replay_rows"]}
            self.assertIsNone(rows[1]["source_ref"])
            self.assertEqual(rows[1]["origin_class"], "proxy")
            proxy_rows = [
                row for row in report["observer_packets"]
                if row["kind"] == "position" and row.get("proxy")
            ]
            if proxy_rows:
                self.assertIsNone(proxy_rows[0]["source_ref"])

    def test_source_id_survives_copy_retry_and_hearing_with_by_source_sums(self):
        with tempfile.TemporaryDirectory() as tmp:
            packets = [
                {"t": 1000.1, "src": 0, "portnum": 1, "length": 40,
                 "proxy": False, "hop_limit": 3},
                {"t": 1000.2, "src": 1, "portnum": 1, "length": 40,
                 "proxy": True, "hop_limit": 3, "source_id": "abcd1234"},
                {"t": 1000.3, "src": 2, "portnum": 1, "length": 40,
                 "proxy": False, "tail": True, "hop_limit": 3,
                 "source_id": "abcd1234"},
            ]
            campaign = _replay_campaign(tmp, packets)
            campaign._target_observers = {0, 1, 2}
            try:
                report = campaign.run()
            finally:
                campaign.close()
            oa = report["origin_accounting"]
            self.assertTrue(oa["source_exact"])
            for name in ("offered", "transmitted", "rebroadcast", "heard"):
                bucket = oa[name]
                self.assertEqual(
                    _sum_dict(bucket["by_source"]),
                    bucket["by_origin"].get("proxy", 0)
                    + bucket["by_origin"].get("tail", 0),
                    name,
                )
            self.assertEqual(oa["offered"]["by_source"].get("abcd1234"), 2)
            heard = oa["heard"]
            for gateway in heard["by_gateway"].values():
                self.assertEqual(
                    _sum_dict(gateway["by_source"]),
                    gateway["by_origin"].get("proxy", 0)
                    + gateway["by_origin"].get("tail", 0),
                )

    def test_line8_replay_scaling_keeps_source_id(self):
        from sfpp import build_line8_replays as L

        rows = [
            {"t": 1.0, "src": 0, "proxy": False},
            {"t": 2.0, "src": 1, "proxy": True, "source_id": "abcd1234"},
            {"t": 3.0, "src": 2, "tail": True, "source_id": "ef567890"},
        ]
        scaled = L.scaled(rows[1:], 2.0)
        self.assertEqual(len(scaled), 4)
        self.assertEqual(
            sorted(row["source_id"] for row in scaled),
            ["abcd1234", "abcd1234", "ef567890", "ef567890"],
        )

    def test_committed_v43_replays_carry_keyed_pseudonym_source_ids(self):
        import re
        replays = Path(__file__).resolve().parent / "replays"
        names = [
            "v4-2b-pooled-0006-all44.json",
            "v4-3-pooled-0006-all44.json",
            "v4-3-pooled-0006-all44-slot1.json",
            "v4-3-hidden-hosts-k004-all44-slot1.json",
        ]
        pattern = re.compile(r"^[0-9a-f]{8}$")
        for name in names:
            doc = json.loads((replays / name).read_text())
            outside = [
                row for row in doc["packets"]
                if row.get("proxy") or row.get("tail") or row.get("synthetic")
            ]
            self.assertTrue(outside, name)
            missing = [row for row in outside if not row.get("source_id")]
            self.assertEqual(missing, [], name)
            bad = [
                row["source_id"] for row in outside
                if not pattern.match(str(row["source_id"]))
            ]
            self.assertEqual(bad, [], name)
            in_world = [
                row for row in doc["packets"]
                if not (row.get("proxy") or row.get("tail") or row.get("synthetic"))
                and "source_id" in row
            ]
            self.assertEqual(in_world, [], name)

    def test_hidden_host_rows_keep_the_base_tail_source_id(self):
        replays = Path(__file__).resolve().parent / "replays"
        base = json.loads((replays / "v4-3-pooled-0006-all44-slot1.json").read_text())
        hidden = json.loads(
            (replays / "v4-3-hidden-hosts-k004-all44-slot1.json").read_text()
        )
        base_tail = [
            row for row in base["packets"] if row.get("tail")
        ]
        hidden_rows = [
            row for row in hidden["packets"] if row.get("hidden_host")
        ]
        self.assertEqual(len(base_tail), len(hidden_rows))
        self.assertEqual(
            [row.get("source_id") for row in base_tail],
            [row.get("source_id") for row in hidden_rows],
        )


if __name__ == "__main__":
    unittest.main()
