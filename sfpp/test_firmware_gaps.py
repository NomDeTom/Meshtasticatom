"""The highest-effect firmware gaps: default-on send gates and two default-OFF levers.

RED first: on the parent none of these switches exists and every run reproduces the old
behaviour. The tests pin the firmware rule the lever turns on, not a tuned value.
"""
import random
import unittest
from unittest import mock

from sfpp import campaign as C
from sfpp import mesh as M
from sfpp import traffic as T

POSITION_FLOOR_S = 6 * 60 * 60 + 6 * 60  # Default.h:26 stationary sender floor


def _mesh(**kwargs):
    return M.build(
        M.make_config(),
        12,
        6000.0,
        random.Random(5),
        hop_limit=3,
        profile="2.8",
        **kwargs,
    )


class Defaults(unittest.TestCase):
    def test_the_floor_and_relay_dedup_default_on_and_relay_retx_off(self):
        opts = C.build_parser(length_defaults="legacy").parse_args([])
        self.assertTrue(opts.position_floor)
        self.assertTrue(opts.position_relay_dedup)
        self.assertFalse(opts.firmware_relay_retx)
        self.assertTrue(M.make_config().CHANNEL_UTIL_TX_GATE_ENABLED)

    def test_build_defaults(self):
        mesh = _mesh()
        self.assertTrue(mesh.firmware_position_floor)
        self.assertTrue(mesh.firmware_position_relay_dedup)
        self.assertFalse(mesh.firmware_relay_retx)
        self.assertTrue(mesh.conf.CHANNEL_UTIL_TX_GATE_ENABLED)


class SendGates(unittest.TestCase):
    def _blocked(self, gate_on, portnum, role="CLIENT", util=30.0, kind="position"):
        mesh = _mesh()
        mesh.conf.CHANNEL_UTIL_TX_GATE_ENABLED = gate_on
        mesh.nodes[1].role = role
        with mock.patch.object(
            M.Node, "channel_utilization_percent", lambda self, now: util
        ), mock.patch.object(M.Node, "utilization_tx_percent", lambda self, now: 0.0):
            return mesh.originate(1, portnum, 20, kind=kind) is None

    def test_position_is_polite_on_by_default_and_off_with_the_switch(self):
        self.assertTrue(self._blocked(True, T.POSITION_APP))
        self.assertFalse(self._blocked(False, T.POSITION_APP))

    def test_nodeinfo_uses_the_impolite_40_percent(self):
        self.assertFalse(self._blocked(True, T.NODEINFO_APP, util=30.0, kind="nodeinfo"))
        self.assertTrue(self._blocked(True, T.NODEINFO_APP, util=41.0, kind="nodeinfo"))

    def test_tracker_position_uses_the_impolite_40_percent(self):
        self.assertFalse(
            self._blocked(True, T.POSITION_APP, role="TRACKER", util=30.0)
        )

    def test_router_device_telemetry_uses_the_impolite_40_percent(self):
        self.assertFalse(
            self._blocked(True, T.TELEMETRY_APP, role="ROUTER", util=30.0, kind="telemetry")
        )
        self.assertTrue(
            self._blocked(True, T.TELEMETRY_APP, role="CLIENT", util=30.0, kind="telemetry")
        )

    @staticmethod
    def _set_tx_air(mesh, index, fraction):
        node = mesh.nodes[index]
        node.util_ring = [0.0] * len(node.util_ring)
        node.tx_ring = [0.0] * len(node.tx_ring)
        node.tx_ring[0] = fraction * 3_600_000.0
        node.tx_index = 0
        node.tx_epoch = mesh.now

    def test_position_ignores_the_half_duty_air_gate(self):
        """PositionModule.cpp:585 tests channel utilisation only, not last-hour TX."""
        mesh = _mesh()
        mesh.duty_cycle_percent = 10.0
        self._set_tx_air(mesh, 1, 0.06)
        self.assertIsNotNone(mesh.originate(1, T.POSITION_APP, 20, kind="position"))

    def test_device_telemetry_still_closes_on_the_air_gate(self):
        mesh = _mesh()
        mesh.duty_cycle_percent = 10.0
        mesh.nodes[1].role = "CLIENT"
        self._set_tx_air(mesh, 1, 0.06)
        self.assertIsNone(mesh.originate(1, T.TELEMETRY_APP, 24, kind="telemetry"))

    def test_nodeinfo_still_closes_on_the_air_gate(self):
        mesh = _mesh()
        mesh.duty_cycle_percent = 10.0
        self._set_tx_air(mesh, 1, 0.06)
        self.assertIsNone(mesh.originate(1, T.NODEINFO_APP, 40, kind="nodeinfo"))


class GatedPeriodicRetry(unittest.TestCase):
    """A refused position/telemetry send keeps its occurrence and comes back at the module's tick."""

    def _gate(self, util):
        return mock.patch.object(
            M.Node, "channel_utilization_percent", lambda self, now: util["value"]
        )

    def _sent(self, mesh, portnum, kind, retry_ms):
        mesh.now = 0.0
        mesh.nodes[1].role = "CLIENT"
        sent = []
        mesh.on_originate = lambda node, packet: sent.append(packet)
        util = {"value": 30.0}
        with self._gate(util), mock.patch.object(
            M.Node, "utilization_tx_percent", lambda self, now: 0.0
        ):
            self.assertIsNone(mesh.originate(1, portnum, 20, kind=kind))
            self.assertEqual(mesh.stats["firmware_gate_blocked_sends"], 1)
            util["value"] = 0.0
            mesh.run(retry_ms - 1.0)
            self.assertEqual(sent, [])
            mesh.run(retry_ms)
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0].portnum, portnum)

    def test_a_refused_position_retries_after_five_seconds(self):
        self._sent(_mesh(), T.POSITION_APP, "position", 5_000.0)

    def test_a_delayed_outside_send_keeps_its_replay_flags(self):
        mesh = _mesh()
        mesh.now = 0.0
        mesh.nodes[1].role = "CLIENT"
        sent = []
        mesh.on_originate = lambda node, packet: sent.append(packet)
        util = {"value": 30.0}
        with self._gate(util), mock.patch.object(
            M.Node, "utilization_tx_percent", lambda self, now: 0.0
        ):
            self.assertIsNone(
                mesh.originate(
                    1,
                    T.POSITION_APP,
                    20,
                    kind="position",
                    proxy=True,
                    tail=True,
                    synthetic=True,
                )
            )
            util["value"] = 0.0
            mesh.run(5_000.0)
        self.assertEqual(len(sent), 1)
        self.assertTrue(sent[0].proxy)
        self.assertTrue(sent[0].tail)
        self.assertTrue(sent[0].synthetic)

    def test_a_refused_telemetry_send_retries_after_sixty_seconds(self):
        self._sent(_mesh(), T.TELEMETRY_APP, "telemetry", 60_000.0)

    def test_a_refused_nodeinfo_waits_a_full_interval_and_is_not_retried(self):
        mesh = _mesh()
        mesh.now = 0.0
        sent = []
        mesh.on_originate = lambda node, packet: sent.append(packet)
        with self._gate({"value": 41.0}), mock.patch.object(
            M.Node, "utilization_tx_percent", lambda self, now: 0.0
        ):
            self.assertIsNone(mesh.originate(1, T.NODEINFO_APP, 40, kind="nodeinfo"))
            mesh.run(60_000.0)
        self.assertEqual(sent, [])
        self.assertEqual(mesh.stats["firmware_gate_blocked_sends"], 1)
        self.assertEqual(mesh.stats["firmware_gate_refused_occurrences"], 1)

    def test_later_occurrences_while_a_retry_is_pending_are_coalesced(self):
        # Three more periodic occurrences arrive while the first refused send waits. The firmware
        # keeps one pending send per module, so they are dropped, not queued behind each other;
        # exactly one send reaches the air when the gate opens.
        mesh = _mesh()
        mesh.now = 0.0
        mesh.nodes[1].role = "CLIENT"
        sent = []
        mesh.on_originate = lambda node, packet: sent.append(packet)
        util = {"value": 30.0}
        with self._gate(util), mock.patch.object(
            M.Node, "utilization_tx_percent", lambda self, now: 0.0
        ):
            self.assertIsNone(mesh.originate(1, T.POSITION_APP, 20, kind="position"))
            for when in (1_000.0, 2_000.0, 3_000.0):
                mesh.now = when
                self.assertIsNone(mesh.originate(1, T.POSITION_APP, 20, kind="position"))
            util["value"] = 0.0
            mesh.run(10_000.0)
        self.assertEqual(len(sent), 1)
        self.assertEqual(mesh.stats["firmware_gate_refused_occurrences"], 1)
        self.assertEqual(mesh.stats["firmware_gate_coalesced_sends"], 3)
        self.assertEqual(mesh.stats["firmware_gate_blocked_sends"], 1)

    def test_retry_attempts_are_counted_separately_from_refused_occurrences(self):
        # Keep the gate closed for two retries: three blocked attempts, one distinct occurrence.
        mesh = _mesh()
        mesh.now = 0.0
        mesh.nodes[1].role = "CLIENT"
        util = {"value": 30.0}
        with self._gate(util), mock.patch.object(
            M.Node, "utilization_tx_percent", lambda self, now: 0.0
        ):
            self.assertIsNone(mesh.originate(1, T.POSITION_APP, 20, kind="position"))
            mesh.run(5_000.0)
            mesh.run(10_000.0)
            self.assertEqual(mesh.stats["firmware_gate_blocked_sends"], 3)
            self.assertEqual(mesh.stats["firmware_gate_refused_occurrences"], 1)
            util["value"] = 0.0
            mesh.run(15_000.0)
        self.assertEqual(mesh.stats["firmware_gate_blocked_sends"], 3)
        self.assertEqual(mesh.stats["firmware_gate_refused_occurrences"], 1)


class GateRetryTallies(unittest.TestCase):
    """The gate-retry spacing counters are output only; the equivalence test pins that."""

    NEW_STATS = {
        "delayed_sends",
        "retry_attempts",
        "delayed_then_close_sends",
        "delayed_then_close_bytes",
        "delayed_then_close_airtime_ms",
        "max_retry_wait_s",
    }

    def _gate(self, util):
        return mock.patch.object(
            M.Node, "channel_utilization_percent", lambda self, now: util["value"]
        )

    def _open_tx(self):
        return mock.patch.object(
            M.Node, "utilization_tx_percent", lambda self, now: 0.0
        )

    def _delayed(self, mesh, portnum, kind, retry_ms, **kwargs):
        mesh.now = 0.0
        mesh.nodes[1].role = "CLIENT"
        sent = []
        mesh.on_originate = lambda node, packet: sent.append(packet)
        util = {"value": 30.0}
        with self._gate(util), self._open_tx():
            self.assertIsNone(
                mesh.originate(1, portnum, 20, kind=kind, **kwargs)
            )
            util["value"] = 0.0
            mesh.run(retry_ms)
        return sent

    def test_a_delayed_position_counts_one_send_and_five_second_wait(self):
        mesh = _mesh()
        sent = self._delayed(mesh, T.POSITION_APP, "position", 5_000.0)
        self.assertEqual(len(sent), 1)
        self.assertEqual(mesh.stats["delayed_sends"], 1)
        self.assertEqual(mesh.stats["retry_attempts"], 1)
        self.assertAlmostEqual(mesh.stats["max_retry_wait_s"], 5.0)

    def test_a_delayed_telemetry_counts_one_send_and_sixty_second_wait(self):
        mesh = _mesh()
        sent = self._delayed(
            mesh,
            T.TELEMETRY_APP,
            "telemetry",
            60_000.0,
            periodic_interval_s=3600.0,
        )
        self.assertEqual(len(sent), 1)
        self.assertEqual(mesh.stats["delayed_sends"], 1)
        self.assertEqual(mesh.stats["retry_attempts"], 1)
        self.assertAlmostEqual(mesh.stats["max_retry_wait_s"], 60.0)

    def test_a_close_send_inside_the_interval_is_counted_once(self):
        mesh = _mesh(firmware_position_floor=False)
        self._delayed(mesh, T.POSITION_APP, "position", 5_000.0)
        mesh.now = 7_000.0
        close = mesh.originate(
            1, T.POSITION_APP, 20, kind="position", position_interval_s=3600.0
        )
        self.assertIsNotNone(close)
        self.assertEqual(mesh.stats["delayed_then_close_sends"], 1)
        self.assertEqual(mesh.stats["delayed_then_close_bytes"], close.length)
        self.assertEqual(
            mesh.stats["delayed_then_close_airtime_ms"],
            mesh.airtime_ms(close.length, close.coding_rate),
        )
        # A second ordinary send a full interval later is not a second close send.
        mesh.now = 7_000.0 + 3_600_000.0 + 1.0
        self.assertIsNotNone(
            mesh.originate(
                1, T.POSITION_APP, 20, kind="position", position_interval_s=3600.0
            )
        )
        self.assertEqual(mesh.stats["delayed_then_close_sends"], 1)

    def test_a_coalesced_occurrence_adds_nothing_to_the_close_send_tally(self):
        mesh = _mesh()
        mesh.now = 0.0
        mesh.nodes[1].role = "CLIENT"
        util = {"value": 30.0}
        with self._gate(util), self._open_tx():
            self.assertIsNone(mesh.originate(1, T.POSITION_APP, 20, kind="position"))
            mesh.now = 1_000.0
            self.assertIsNone(mesh.originate(1, T.POSITION_APP, 20, kind="position"))
            util["value"] = 0.0
            mesh.run(5_000.0)
        self.assertEqual(mesh.stats["firmware_gate_coalesced_sends"], 1)
        self.assertEqual(mesh.stats["delayed_sends"], 1)
        self.assertEqual(mesh.stats["delayed_then_close_sends"], 0)

    def test_nodeinfo_and_neighbourinfo_refusals_add_no_retry_tallies(self):
        for portnum, kind, util in (
            (T.NODEINFO_APP, "nodeinfo", 41.0),
            (T.NEIGHBORINFO_APP, "neighbourinfo", 41.0),
        ):
            with self.subTest(kind=kind):
                mesh = _mesh()
                mesh.now = 0.0
                with self._gate({"value": util}), self._open_tx():
                    self.assertIsNone(mesh.originate(1, portnum, 20, kind=kind))
                    mesh.run(60_000.0)
                self.assertEqual(mesh.stats["retry_attempts"], 0)
                self.assertEqual(mesh.stats["delayed_sends"], 0)
                self.assertEqual(mesh._gate_retry_pending, {})
                self.assertEqual(mesh.stats["delayed_then_close_sends"], 0)

    def test_a_gate_that_never_closes_has_zero_tallies(self):
        mesh = _mesh()
        mesh.now = 0.0
        self.assertIsNotNone(mesh.originate(1, T.POSITION_APP, 20, kind="position"))
        self.assertIsNotNone(
            mesh.originate(
                1,
                T.TELEMETRY_APP,
                20,
                kind="telemetry",
                periodic_interval_s=3600.0,
            )
        )
        for key in self.NEW_STATS:
            self.assertEqual(mesh.stats[key], 0)
        self.assertEqual(mesh._gate_retry_pending, {})

    def test_the_gate_retry_counters_change_no_behaviour(self):
        def run(observe):
            mesh = _mesh(observe_gate_retry=observe)
            mesh.now = 0.0
            mesh.nodes[1].role = "CLIENT"
            sent = []
            mesh.on_originate = lambda node, packet: sent.append(packet)
            util = {"value": 30.0}
            with self._gate(util), self._open_tx():
                self.assertIsNone(
                    mesh.originate(1, T.POSITION_APP, 20, kind="position")
                )
                mesh.now = 1_000.0
                self.assertIsNone(
                    mesh.originate(1, T.POSITION_APP, 20, kind="position")
                )
                util["value"] = 0.0
                mesh.run(10_000.0)
            return mesh, sent

        counted, counted_sent = run(True)
        plain, plain_sent = run(False)
        self.assertGreater(counted.stats["delayed_sends"], 0)
        self.assertEqual(plain.stats["delayed_sends"], 0)
        self.assertEqual(
            [(p.id, p.portnum) for p in counted_sent],
            [(p.id, p.portnum) for p in plain_sent],
        )
        for key, value in counted.stats.items():
            if key in self.NEW_STATS:
                continue
            self.assertEqual(value, plain.stats[key], key)


class PositionFloorAndDedup(unittest.TestCase):
    def _send(self, mesh, node=0, interval_s=3600.0):
        return mesh.originate(
            node,
            T.POSITION_APP,
            20,
            kind="position",
            position_interval_s=interval_s,
        )

    def test_stationary_client_is_held_to_the_6h6m_floor(self):
        mesh = _mesh()
        mesh.now = 0.0
        self.assertIsNotNone(self._send(mesh))
        mesh.now = 60 * 60 * 1000.0
        self.assertIsNone(self._send(mesh))
        mesh.now = POSITION_FLOOR_S * 1000.0
        self.assertIsNotNone(self._send(mesh))
        self.assertGreaterEqual(mesh.stats["position_floor_suppressed"], 1)

    def test_a_moved_node_is_not_held_to_the_stationary_floor(self):
        mesh = _mesh()
        mesh.now = 0.0
        self.assertIsNotNone(self._send(mesh))
        mesh.nodes[0].x += 500.0  # well past the ~91 m default cell
        mesh.now = 60 * 60 * 1000.0
        self.assertIsNotNone(self._send(mesh))

    def test_without_the_floor_the_configured_interval_still_applies(self):
        mesh = _mesh(firmware_position_floor=False)
        mesh.now = 0.0
        self.assertIsNotNone(self._send(mesh))
        mesh.now = 60 * 60 * 1000.0
        self.assertIsNotNone(self._send(mesh))

    def test_a_static_position_is_dropped_within_the_6h_window(self):
        mesh = _mesh()
        first = M.Packet(1, 0, T.POSITION_APP, 20, kind="position")
        second = M.Packet(2, 0, T.POSITION_APP, 20, kind="position")
        mesh.now = 0.0
        mesh._receive(1, first, -90.0)
        mesh.now = 60 * 60 * 1000.0
        mesh._receive(1, second, -90.0)
        self.assertGreaterEqual(mesh.stats["position_dedup_drops"], 1)

    def test_a_moved_position_passes_the_receiver_dedup(self):
        mesh = _mesh()
        mesh.now = 0.0
        mesh._receive(1, M.Packet(1, 0, T.POSITION_APP, 20, kind="position"), -90.0)
        mesh.nodes[0].x += 500.0
        mesh.now = 60 * 60 * 1000.0
        mesh._receive(1, M.Packet(2, 0, T.POSITION_APP, 20, kind="position"), -90.0)
        self.assertEqual(mesh.stats["position_dedup_drops"], 0)

    def test_without_the_lever_a_static_position_is_not_deduped(self):
        mesh = _mesh(firmware_position_relay_dedup=False)
        mesh.now = 0.0
        mesh._receive(1, M.Packet(1, 0, T.POSITION_APP, 20, kind="position"), -90.0)
        mesh.now = 60 * 60 * 1000.0
        mesh._receive(1, M.Packet(2, 0, T.POSITION_APP, 20, kind="position"), -90.0)
        self.assertEqual(mesh.stats["position_dedup_drops"], 0)

    def test_the_relay_share_picks_nested_sets_of_relays(self):
        # 12 relays: share 0 picks none, 1 picks all, 0.25/0.5/0.75 pick 3/6/9 and each set
        # holds the smaller ones, so the dial steps add relays rather than reshuffle them.
        sets = []
        for share in (0.0, 0.25, 0.5, 0.75, 1.0):
            mesh = _mesh(firmware_position_relay_dedup_share=share)
            sets.append(mesh.position_dedup_nodes())
        self.assertEqual([len(x) for x in sets], [0, 3, 6, 9, 12])
        for small, big in zip(sets, sets[1:]):
            self.assertTrue(small <= big)

    def test_a_relay_outside_the_share_relays_a_static_position(self):
        # The same repeat that node 1 drops with the dedup is relayed when node 1 runs pre-2.8.
        for share, expected in ((1.0, 1), (0.0, 0)):
            mesh = _mesh(firmware_position_relay_dedup_share=share)
            mesh.now = 0.0
            mesh._receive(1, M.Packet(1, 0, T.POSITION_APP, 20, kind="position"), -90.0)
            mesh.now = 60 * 60 * 1000.0
            mesh._receive(1, M.Packet(2, 0, T.POSITION_APP, 20, kind="position"), -90.0)
            self.assertEqual(mesh.stats["position_dedup_drops"], expected, share)

    def test_the_share_flag_reaches_the_mesh(self):
        opts = C.build_parser(length_defaults="legacy").parse_args(["--position-relay-dedup-share", "0.25"])
        self.assertEqual(opts.position_relay_dedup_share, 0.25)
        self.assertEqual(C.build_parser(length_defaults="legacy").parse_args([]).position_relay_dedup_share, 1.0)

    def test_a_deduped_position_still_reports_the_hearing(self):
        mesh = _mesh(firmware_position_floor=False)
        relay = next(i for i, n in enumerate(mesh.nodes)
                     if i != 0 and n.role != M.CLIENT_MUTE)
        heard = []
        received = []
        mesh.on_heard = lambda node, packet, snr: heard.append((node.index, packet.id))
        mesh.on_receive = lambda node, packet, rssi, snr: received.append((node.index, packet.id))
        mesh.now = 60_000.0
        first = mesh.originate(0, T.POSITION_APP, 20, kind="position")
        mesh._receive(relay, first, -90.0)
        mesh.now = 60 * 60 * 1000.0
        second = mesh.originate(0, T.POSITION_APP, 20, kind="position")
        mesh._receive(relay, second, -90.0)
        self.assertGreaterEqual(mesh.stats["position_dedup_drops"], 1)
        self.assertIn((relay, first.id), heard)
        self.assertIn((relay, first.id), received)
        self.assertIn((relay, second.id), heard)
        self.assertNotIn((relay, second.id), received)

    def test_the_originating_echo_is_not_a_hearing(self):
        # on_heard is the pre-dedup hearing record, not a second count of a packet whose id
        # is already in the node's history (an originator getting its own broadcast back).
        mesh = _mesh(firmware_position_floor=False)
        heard = []
        mesh.on_heard = lambda node, packet, snr: heard.append((node.index, packet.id))
        packet = mesh.originate(0, T.POSITION_APP, 20, kind="position")
        mesh._receive(0, packet, -90.0)
        self.assertNotIn((0, packet.id), heard)

    def test_the_measured_change_share_controls_repeats(self):
        for share, expected in ((0.0, 1), (1.0, 0)):
            mesh = _mesh(firmware_position_floor=False)
            mesh.nodes[0].position_change_share = share
            mesh.now = 60_000.0
            mesh._receive(1, mesh.originate(0, T.POSITION_APP, 20, kind="position"), -90.0)
            mesh.now = 60 * 60 * 1000.0
            mesh._receive(1, mesh.originate(0, T.POSITION_APP, 20, kind="position"), -90.0)
            self.assertEqual(mesh.stats["position_dedup_drops"], expected, share)

    def test_the_position_window_is_quantised_to_six_minute_ticks(self):
        mesh = _mesh()
        mesh.now = 60_000.0
        mesh._receive(1, M.Packet(1, 0, T.POSITION_APP, 20, kind="position"), -90.0)
        mesh.now = 6 * 60 * 60 * 1000.0
        mesh._receive(1, M.Packet(2, 0, T.POSITION_APP, 20, kind="position"), -90.0)
        self.assertEqual(mesh.stats["position_dedup_drops"], 0)

    def test_a_tracker_role_uses_its_quantised_one_hour_window(self):
        mesh = _mesh()
        mesh.nodes[0].role = "TRACKER"
        mesh.now = 60_000.0
        mesh._receive(1, M.Packet(1, 0, T.POSITION_APP, 20, kind="position"), -90.0)
        mesh.now = 60 * 60 * 1000.0
        mesh._receive(1, M.Packet(2, 0, T.POSITION_APP, 20, kind="position"), -90.0)
        self.assertEqual(mesh.stats["position_dedup_drops"], 0)

    def test_lost_and_found_uses_its_two_tick_window(self):
        mesh = _mesh()
        mesh.nodes[0].role = "LOST_AND_FOUND"
        mesh.now = 60_000.0
        mesh._receive(1, M.Packet(1, 0, T.POSITION_APP, 20, kind="position"), -90.0)
        mesh.now = 13 * 60 * 1000.0
        mesh._receive(1, M.Packet(2, 0, T.POSITION_APP, 20, kind="position"), -90.0)
        self.assertEqual(mesh.stats["position_dedup_drops"], 0)

    def test_a_non_well_known_channel_is_not_deduped(self):
        mesh = _mesh()
        mesh.well_known_channel = False
        mesh.now = 0.0
        mesh._receive(1, M.Packet(1, 0, T.POSITION_APP, 20, kind="position"), -90.0)
        mesh.now = 60 * 60 * 1000.0
        mesh._receive(1, M.Packet(2, 0, T.POSITION_APP, 20, kind="position"), -90.0)
        self.assertEqual(mesh.stats["position_dedup_drops"], 0)

    def test_the_fingerprint_is_the_low_four_bits_of_the_19_bit_cell(self):
        cell = M.POSITION_PRECISION_CELL_M
        self.assertEqual(M.position_fingerprint(0.0, 0.0), 0xFF)
        self.assertNotEqual(M.position_fingerprint(cell, 0.0),
                            M.position_fingerprint(0.0, cell))
        self.assertEqual(M.position_fingerprint(16 * cell, 0.0), 0xFF)

    def test_the_floor_and_the_relay_dedup_are_independent(self):
        # Floor off, relay dedup still on: the sender keeps its interval, the relay still drops
        # an unchanged position inside the window.
        mesh = _mesh(firmware_position_floor=False)
        mesh.now = 0.0
        self.assertIsNotNone(self._send(mesh))
        mesh.now = 60 * 60 * 1000.0
        self.assertIsNotNone(self._send(mesh))
        mesh._receive(1, M.Packet(1, 0, T.POSITION_APP, 20, kind="position"), -90.0)
        mesh.now = 2 * 60 * 60 * 1000.0
        mesh._receive(1, M.Packet(2, 0, T.POSITION_APP, 20, kind="position"), -90.0)
        self.assertGreaterEqual(mesh.stats["position_dedup_drops"], 1)

        # Floor on, relay dedup off: the sender holds, the relay passes the duplicate.
        mesh = _mesh(firmware_position_relay_dedup=False)
        mesh.now = 0.0
        self.assertIsNotNone(self._send(mesh))
        mesh.now = 60 * 60 * 1000.0
        self.assertIsNone(self._send(mesh))
        mesh._receive(1, M.Packet(1, 0, T.POSITION_APP, 20, kind="position"), -90.0)
        mesh.now = 2 * 60 * 60 * 1000.0
        mesh._receive(1, M.Packet(2, 0, T.POSITION_APP, 20, kind="position"), -90.0)
        self.assertEqual(mesh.stats["position_dedup_drops"], 0)


class RelayRetransmissionAndAck(unittest.TestCase):
    def test_a_relay_starts_its_own_retransmission(self):
        mesh = _mesh(firmware_relay_retx=True)
        packet = M.Packet(20, 0, T.POSITION_APP, 20, hop_limit=2, destination=5)
        packet.next_hop = mesh.nodes[2].relay_byte
        mesh.get_next_hop = lambda rx, destination, relay: mesh.nodes[3].relay_byte
        mesh._receive(2, packet, -90.0)
        self.assertIn(20, mesh.nodes[2].reliable)

        mesh = _mesh(firmware_relay_retx=False)
        packet = M.Packet(20, 0, T.POSITION_APP, 20, hop_limit=2, destination=5)
        packet.next_hop = mesh.nodes[2].relay_byte
        mesh.get_next_hop = lambda rx, destination, relay: mesh.nodes[3].relay_byte
        mesh._receive(2, packet, -90.0)
        self.assertNotIn(20, mesh.nodes[2].reliable)

    def test_a_non_want_ack_packet_gets_no_ack(self):
        mesh = _mesh(firmware_relay_retx=True)
        packet = M.Packet(30, 0, T.POSITION_APP, 20, hop_limit=2, destination=1)
        packet.next_hop = mesh.nodes[1].relay_byte
        self.assertIsNone(mesh._perhaps_ack(1, packet))
        self.assertEqual(mesh.stats["acks_sent"], 0)

    def test_a_want_ack_response_gets_a_zero_hop_ack(self):
        mesh = _mesh(firmware_relay_retx=True)
        direct = M.Packet(
            31, 0, T.POSITION_APP, 20, hop_limit=2, destination=1, request_id=99, want_ack=True
        )
        ack = mesh._perhaps_ack(1, direct)
        self.assertIsNotNone(ack)
        self.assertEqual(ack.hop_limit, 0)
        self.assertEqual(ack.destination, direct.origin)
        self.assertEqual(ack.request_id, direct.id)

        indirect = M.Packet(
            32, 0, T.POSITION_APP, 20, hop_limit=2, destination=1, request_id=99, want_ack=True
        )
        indirect.hop_start = 3
        indirect.next_hop = mesh.nodes[2].relay_byte
        ack = mesh._perhaps_ack(1, indirect)
        self.assertIsNotNone(ack)
        self.assertEqual(ack.hop_limit, 0)

    def test_a_want_ack_response_with_no_direct_or_next_hop_gets_no_ack(self):
        mesh = _mesh(firmware_relay_retx=True)
        packet = M.Packet(
            33, 0, T.POSITION_APP, 20, hop_limit=2, destination=1, request_id=99, want_ack=True
        )
        packet.hop_start = 3
        packet.next_hop = M.NO_NEXT_HOP_PREFERENCE
        self.assertIsNone(mesh._perhaps_ack(1, packet))
        self.assertEqual(mesh.stats["acks_sent"], 0)

    def test_the_relay_starts_the_intermediate_ladder(self):
        mesh = _mesh(firmware_relay_retx=True)
        packet = M.Packet(32, 0, T.POSITION_APP, 20, hop_limit=2, destination=5)
        packet.next_hop = mesh.nodes[2].relay_byte
        mesh.get_next_hop = lambda rx, destination, relay: mesh.nodes[3].relay_byte
        mesh._receive(2, packet, -90.0)
        record = mesh.nodes[2].reliable[32]
        self.assertEqual(record["left"], M.NUM_INTERMEDIATE_RETX - 1)
        self.assertEqual(record["initial"], M.NUM_INTERMEDIATE_RETX - 1)


if __name__ == "__main__":
    unittest.main()
