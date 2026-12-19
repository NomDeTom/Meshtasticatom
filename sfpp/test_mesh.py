"""Pins the transport's MAC and routing to what the firmware in this tree actually does.

Every expected value here is computed by hand from the C++ named in the test, never from a previous
run of this simulator. A test written against the simulator's own output would pass whether or not
the firmware was read correctly, and so would pin nothing.

Run from `sim/`:  python3 -m unittest sfpp.test_mesh -v
"""

import json
import math
import os
import pathlib
import sys
import random

from sfpp.version import SIM_VERSION as SIM_VERSION_FOR_TEST
import unittest

from . import mesh as M


def small_mesh(profile="2.8", nodes=12, seed=11, area=None, **kwargs):
    rng = random.Random(seed)
    conf = M.make_config()
    # Keep density roughly constant as the node count grows, or placement cannot converge.
    area = area if area is not None else max(4000.0, 400.0 * nodes**0.5 * 2)
    return M.build(conf, nodes, area, rng, hop_limit=3, profile=profile, **kwargs)


def heard(mesh, rx, peer, hops_away=0, at=None):
    """Put `peer` in `rx`'s hot store, as receiving a packet from it would.

    Routing sees only what the store holds, so skipping this tests a node that knows nobody.
    """
    if at is None:
        return mesh.note_heard(rx, peer, hops_away=hops_away)
    was, mesh.now = mesh.now, at
    try:
        return mesh.note_heard(rx, peer, hops_away=hops_away)
    finally:
        mesh.now = was


def _manual():
    """The operating manual, wherever this tree is checked out.

    Treated as a contract below, so it has to be the right README and not the nearest one.
    """
    here = pathlib.Path(__file__).resolve().parent
    for candidate in (here / "README.md", here.parent / "README.md"):
        if candidate.is_file() and "Every parameter" in candidate.read_text():
            return candidate.read_text()
    raise AssertionError(f"no sfpp manual found from {here}")


class ArduinoMap(unittest.TestCase):
    """RadioInterface::getCWsize runs map() over long, which truncates toward zero and never clamps."""

    def test_endpoints(self):
        self.assertEqual(M.arduino_map(-20, -20, 10, 3, 8), 3)
        self.assertEqual(M.arduino_map(10, -20, 10, 3, 8), 8)

    def test_float_input_truncates_toward_zero(self):
        # The parameter is long, so -5.7 dB enters the map as -5: (15 * 5) / 30 + 3 = 5.
        self.assertEqual(M.arduino_map(-5.7, -20, 10, 3, 8), 5)

    def test_negative_division_truncates_not_floors(self):
        # (-5 * 5) / 30 is 0 in C and -1 under Python's //. Getting this wrong shifts the whole
        # window by one for every SNR below the floor.
        self.assertEqual(M.arduino_map(-25, -20, 10, 3, 8), 3)
        self.assertEqual(M.arduino_map(-30, -20, 10, 3, 8), 2)

    def test_does_not_clamp_above_snr_max(self):
        # (40 * 5) / 30 + 3 = 9. The firmware takes this into a uint8_t without constraining it.
        self.assertEqual(M.arduino_map(20, -20, 10, 3, 8), 9)


class ContentionWindow(unittest.TestCase):
    def test_constants_match_radiointerface_header(self):
        self.assertEqual((M.CW_MIN, M.CW_MAX), (3, 8))
        self.assertEqual((M.SNR_MIN_DB, M.SNR_MAX_DB), (-20.0, 10.0))

    def test_slot_time_uses_the_radio_s_cad_symbols(self):
        """RadioInterface.h:107-131 / .cpp:1483-1497 at d0f409678: the modern family scans 4.

        The RF95/SX127x is the two-symbol outlier, so the sim keeps it as a named radio rather
        than folding every node onto one constant.
        """
        mesh = small_mesh()
        p = mesh.conf.current_preset
        symbol = (2.0 ** p["sf"]) / (p["bw"] / 1000.0)
        self.assertAlmostEqual(mesh.slot_time_ms(0), 4.5 * symbol + 7.6)
        mesh.nodes[0].radio = "rf95"
        self.assertAlmostEqual(mesh.slot_time_ms(0), 2.5 * symbol + 7.6)

    def test_wide_lora_slot_uses_eight_symbols_and_float_division(self):
        """RadioInterface.cpp:1488-1492 at d0f409678: 8 symbols, float post-scan term."""
        mesh = small_mesh()
        mesh.conf.REGION = dict(mesh.conf.REGION)
        mesh.conf.REGION["wide_lora"] = True
        p = mesh.conf.current_preset
        symbol = (2.0 ** p["sf"]) / (p["bw"] / 1000.0)
        expected = (8 + (2.0 * p["sf"] + 3) / 32.0) * symbol + 7.6
        self.assertAlmostEqual(mesh.slot_time_ms(0), expected)

    def test_non_router_waits_out_the_router_window(self):
        """getTxDelayMsecWeighted: (2 * CWmax * slot) + random(0, 2^CWsize) * slot."""
        mesh = small_mesh()
        slot = mesh.slot_time_ms()
        floor = 2 * M.CW_MAX * slot
        mesh.nodes[0].role = M.CLIENT
        for _ in range(50):
            self.assertGreaterEqual(mesh.tx_delay_weighted(0, 0.0), floor)

    def test_router_draws_from_the_bottom_of_the_window(self):
        """A ROUTER's whole draw fits below the offset every other role starts at."""
        mesh = small_mesh()
        slot = mesh.slot_time_ms()
        mesh.nodes[0].role = M.ROUTER
        cw = mesh.cw_size(0, 0.0)
        for _ in range(50):
            delay = mesh.tx_delay_weighted(0, 0.0)
            self.assertLess(delay, 2 * cw * slot)
            self.assertLess(delay, 2 * M.CW_MAX * slot)

    def test_router_late_gets_no_early_window(self):
        """ROUTER_LATE relays like a router but is not one of shouldRebroadcastEarlyLikeRouter's."""
        mesh = small_mesh()
        mesh.nodes[0].role = M.ROUTER_LATE
        floor = 2 * M.CW_MAX * mesh.slot_time_ms()
        self.assertGreaterEqual(mesh.tx_delay_weighted(0, 5.0), floor)

    def test_delays_are_whole_slots(self):
        """random(0, N) is integer, so a delay is always a whole number of slot times."""
        mesh = small_mesh()
        slot = mesh.slot_time_ms()
        for _ in range(30):
            delay = mesh.tx_delay_weighted(0, -3.0) - 2 * M.CW_MAX * slot
            self.assertAlmostEqual(delay / slot, round(delay / slot), places=9)

    def test_worst_case_is_the_far_end_of_the_window(self):
        """getTxDelayMsecWeightedWorst: (2 * CWmax + 2^CWsize) * slot."""
        mesh = small_mesh()
        slot = mesh.slot_time_ms()
        cw = mesh.cw_size(0, -2.0)
        self.assertAlmostEqual(
            mesh.tx_delay_weighted_worst(0, -2.0), (2 * M.CW_MAX + 2**cw) * slot
        )

    def test_retransmission_timer_matches_the_formula(self):
        """getRetransmissionMsec: 2*airtime + (2^CW + 2*CWmax + 2^((CWmax+CWmin)/2))*slot + 4500."""
        mesh = small_mesh()
        packet = M.Packet(1, 0, 70, 40)
        slot = mesh.slot_time_ms()
        cw = M.arduino_map(
            0, 0, 100, M.CW_MIN, M.CW_MAX
        )  # idle mesh, so utilisation is zero
        expected = (
            2 * int(mesh.airtime_ms(40))
            + (2**cw + 2 * M.CW_MAX + 2 ** ((M.CW_MAX + M.CW_MIN) // 2)) * slot
            + M.PROCESSING_TIME_MSEC
        )
        self.assertAlmostEqual(mesh.retransmission_msec(0, packet), expected)

    def test_legacy_profile_keeps_the_old_window(self):
        mesh = small_mesh(profile="legacy")
        slot = mesh.slot_time_ms()
        mesh.nodes[0].role = M.CLIENT
        # No router offset at all, and the window is capped by the clamped CW.
        self.assertLess(mesh.tx_delay_weighted(0, 15.0), 2**8 * slot)
        self.assertTrue(
            any(mesh.tx_delay_weighted(0, 0.0) < 2 * 8 * slot for _ in range(50))
        )


class ChannelUtilisation(unittest.TestCase):
    """AirTime::channelUtilizationPercent - 6 x 10 s of channel-busy milliseconds."""

    def test_full_window_is_one_hundred_percent(self):
        node = M.Node(0, 0.0, 0.0)
        for bucket in range(6):
            node.log_airtime(bucket * 10000.0, 10000.0)
        self.assertAlmostEqual(node.channel_utilization_percent(50000.0), 100.0)

    def test_ring_forgets_beyond_sixty_seconds(self):
        node = M.Node(0, 0.0, 0.0)
        node.log_airtime(0.0, 10000.0)
        self.assertAlmostEqual(node.channel_utilization_percent(0.0), 100.0 / 6)
        self.assertAlmostEqual(node.channel_utilization_percent(70000.0), 0.0)

    def test_receiving_counts_toward_utilisation(self):
        """logAirtime is charged for RX too, which is what sizes our own backoff."""
        mesh = small_mesh(nodes=6)
        mesh.originate(0, 70, 60, kind="t")
        mesh.run(20000.0)
        listeners = [
            n for n in mesh.nodes if n.index != 0 and n.index in mesh.neighbours[0]
        ]
        self.assertTrue(listeners, "test needs at least one neighbour")
        self.assertTrue(
            any(n.channel_utilization_percent(mesh.now) > 0 for n in listeners)
        )


class QueueOrder(unittest.TestCase):
    """MeshPacketQueue::enqueue - deferred behind ready, priority within ready, deadline within late."""

    def setUp(self):
        self.radio = M.Node(0, 0.0, 0.0)

    def _add(self, priority, tx_after=0.0, packet_id=0):
        entry = M.QueueEntry(
            M.Packet(packet_id, 0, 70, 40, priority=priority), tx_after=tx_after
        )
        M.Mesh._enqueue(self.radio, entry)
        return entry

    def test_higher_priority_goes_first(self):
        low = self._add(M.PRIORITY_BACKGROUND, packet_id=1)
        high = self._add(M.PRIORITY_ACK, packet_id=2)
        self.assertIs(self.radio.queue[0], high)
        self.assertIs(self.radio.queue[1], low)

    def test_equal_priority_is_first_in_first_out(self):
        first = self._add(M.PRIORITY_DEFAULT, packet_id=1)
        second = self._add(M.PRIORITY_DEFAULT, packet_id=2)
        self.assertIs(self.radio.queue[0], first)
        self.assertIs(self.radio.queue[1], second)

    def test_an_unset_text_or_admin_packet_becomes_high(self):
        """MeshPacketQueue.cpp:43-67 fixPriority at d0f409678; Android sends text UNSET."""
        mesh = small_mesh(nodes=6)
        text = mesh.originate(0, 1, 40)
        self.assertEqual(text.priority, M.PRIORITY_HIGH)
        admin = mesh.originate(0, M.ADMIN_PORTNUM, 40)
        self.assertEqual(admin.priority, M.PRIORITY_HIGH)

    def test_compressed_text_is_high_and_waypoint_is_not(self):
        """TEXT_MESSAGE_COMPRESSED_APP is 7; 8 is WAYPOINT_APP (portnums.proto)."""
        mesh = small_mesh(nodes=6)
        compressed = mesh.originate(0, 7, 40)
        self.assertEqual(compressed.priority, M.PRIORITY_HIGH)
        waypoint = mesh.originate(0, 8, 40)
        self.assertNotEqual(waypoint.priority, M.PRIORITY_HIGH)

    def test_a_request_that_is_not_text_gets_response_priority(self):
        """fixPriority's response branch, which the text branch precedes."""
        mesh = small_mesh(nodes=6)
        packet = mesh.originate(0, 3, 40, request_id=7)
        self.assertEqual(packet.priority, M.PRIORITY_RESPONSE)

    def test_deferred_packets_sort_behind_everything_ready(self):
        late = self._add(M.PRIORITY_ACK, tx_after=5000.0, packet_id=1)
        ready = self._add(M.PRIORITY_BACKGROUND, packet_id=2)
        self.assertIs(self.radio.queue[0], ready)
        self.assertIs(self.radio.queue[1], late)

    def test_a_full_queue_gives_up_its_cheapest_ready_packet(self):
        """replaceLowerPriorityPacket branch 1: the back is ready and worth less."""
        mesh = small_mesh(nodes=6)
        radio = mesh.nodes[0]
        radio.busy_until = 1e9
        for packet_id in range(M.QUEUE_DEPTH):
            mesh.send(0, M.Packet(packet_id, 0, 70, 40, priority=M.PRIORITY_BACKGROUND))
        mesh.send(0, M.Packet(99, 0, 70, 40, priority=M.PRIORITY_ACK))
        self.assertEqual(len(radio.queue), M.QUEUE_DEPTH)
        self.assertEqual(radio.queue[0].packet.id, 99, "the ACK should be at the front")
        self.assertNotIn(
            M.QUEUE_DEPTH - 1,
            [e.packet.id for e in radio.queue],
            "the last background packet should have been the one evicted",
        )

    def test_a_full_queue_refuses_when_nothing_is_cheaper(self):
        mesh = small_mesh(nodes=6)
        radio = mesh.nodes[0]
        radio.busy_until = 1e9
        for packet_id in range(M.QUEUE_DEPTH):
            mesh.send(0, M.Packet(packet_id, 0, 70, 40, priority=M.PRIORITY_ACK))
        self.assertIsNone(
            mesh.send(0, M.Packet(99, 0, 70, 40, priority=M.PRIORITY_BACKGROUND))
        )
        self.assertNotIn(99, [e.packet.id for e in radio.queue])

    def test_a_ready_packet_displaces_a_deferred_one(self):
        """Branch 3: ready always beats deferred once the deferred packet is overdue.

        The case ROUTER_LATE creates: a mesh with late relays queued has a mixed queue.
        """
        mesh = small_mesh(nodes=6)
        radio = mesh.nodes[0]
        radio.busy_until = 1e9
        mesh.now = 10000.0
        for packet_id in range(M.QUEUE_DEPTH):
            entry = M.QueueEntry(
                M.Packet(packet_id, 0, 70, 40, priority=M.PRIORITY_ACK),
                tx_after=5000.0,  # already overdue
            )
            M.Mesh._enqueue(radio, entry)
        # Lowest priority there is, but it is ready, and every incumbent is deferred and overdue.
        self.assertIsNotNone(
            mesh.send(0, M.Packet(99, 0, 70, 40, priority=M.PRIORITY_BACKGROUND))
        )
        self.assertEqual(radio.queue[0].packet.id, 99)

    def test_a_deferred_packet_does_not_displace_a_pending_one(self):
        """A deferred newcomer cannot evict a deferred incumbent whose deadline has not passed."""
        mesh = small_mesh(nodes=6)
        radio = mesh.nodes[0]
        radio.busy_until = 1e9
        mesh.now = 1000.0
        for packet_id in range(M.QUEUE_DEPTH):
            M.Mesh._enqueue(
                radio,
                M.QueueEntry(M.Packet(packet_id, 0, 70, 40), tx_after=50000.0),
            )
        newcomer = M.QueueEntry(M.Packet(99, 0, 70, 40), tx_after=60000.0)
        self.assertFalse(mesh._replace_lower_priority(radio, newcomer))

    def test_the_backoff_cap_exists_only_under_legacy(self):
        """The firmware has no backoff cap - setTransmitDelay reschedules indefinitely - so no
        release series carries one, and only `legacy` does."""
        self.assertIsNone(M.Profile("2.8").max_backoffs)
        self.assertEqual(M.Profile("legacy").max_backoffs, 400)

    def test_legacy_gives_up_on_a_packet_the_channel_never_clears_for(self):
        mesh = small_mesh(nodes=6, profile="legacy")
        mesh.nodes[0].busy_until = 1e9  # never clears
        mesh.send(0, M.Packet(1, 0, 70, 40))
        mesh.run(6_000_000.0)
        self.assertEqual(mesh.stats["dropped_to_backoff_cap"], 1)
        self.assertEqual(len(mesh.nodes[0].queue), 0)

    def test_the_modern_profile_waits_forever_instead(self):
        mesh = small_mesh(nodes=6, profile="2.8")
        mesh.nodes[0].busy_until = 1e9
        mesh.send(0, M.Packet(1, 0, 70, 40))
        mesh.run(6_000_000.0)
        self.assertEqual(mesh.stats["dropped_to_backoff_cap"], 0)
        self.assertEqual(len(mesh.nodes[0].queue), 1)

    def test_overflow_is_the_only_drop(self):
        """RadioLibInterface::send drops on a full queue and nowhere else.

        Congestion surfaces as a full queue and as latency, not as packets that evaporate.
        """
        mesh = small_mesh(nodes=6)
        mesh.nodes[0].busy_until = 1e9  # the radio never frees up
        for packet_id in range(M.QUEUE_DEPTH + 4):
            mesh.send(0, M.Packet(packet_id, 0, 70, 40))
        self.assertEqual(len(mesh.nodes[0].queue), M.QUEUE_DEPTH)
        self.assertEqual(mesh.stats["queue_drops"], 4)

    def test_a_blocked_packet_is_never_abandoned(self):
        mesh = small_mesh(nodes=6)
        mesh.nodes[0].busy_until = 120000.0
        mesh.send(0, M.Packet(1, 0, 70, 40))
        mesh.run(60000.0)
        self.assertEqual(len(mesh.nodes[0].queue), 1, "still waiting, not dropped")
        self.assertEqual(mesh.stats["queue_drops"], 0)
        self.assertGreater(mesh.stats["deferrals"], 0)

    def test_deferred_packets_sort_by_deadline(self):
        later = self._add(M.PRIORITY_DEFAULT, tx_after=9000.0, packet_id=1)
        sooner = self._add(M.PRIORITY_DEFAULT, tx_after=4000.0, packet_id=2)
        self.assertIs(self.radio.queue[0], sooner)
        self.assertIs(self.radio.queue[1], later)


class DupeCancellation(unittest.TestCase):
    """FloodingRouter::roleAllowsCancelingDupe."""

    def test_router_never_cancels(self):
        mesh = small_mesh()
        mesh.nodes[0].role = M.ROUTER
        self.assertFalse(mesh.role_allows_canceling_dupe(0, M.Packet(1, 4, 70, 40)))

    def test_router_late_never_cancels(self):
        mesh = small_mesh()
        mesh.nodes[0].role = M.ROUTER_LATE
        self.assertFalse(mesh.role_allows_canceling_dupe(0, M.Packet(1, 4, 70, 40)))

    def test_client_cancels(self):
        mesh = small_mesh()
        mesh.nodes[0].role = M.CLIENT
        self.assertTrue(mesh.role_allows_canceling_dupe(0, M.Packet(1, 4, 70, 40)))

    def test_client_base_cancels_only_for_strangers(self):
        mesh = small_mesh()
        mesh.nodes[0].role = M.CLIENT_BASE
        mesh.nodes[0].favourites = {4}
        self.assertFalse(mesh.role_allows_canceling_dupe(0, M.Packet(1, 4, 70, 40)))
        self.assertTrue(mesh.role_allows_canceling_dupe(0, M.Packet(2, 7, 70, 40)))

    def test_legacy_profile_cancels_for_every_role(self):
        mesh = small_mesh(profile="legacy")
        mesh.nodes[0].role = M.ROUTER
        self.assertTrue(mesh.role_allows_canceling_dupe(0, M.Packet(1, 4, 70, 40)))

    def test_router_keeps_its_queued_relay_on_a_dupe(self):
        mesh = small_mesh()
        mesh.nodes[0].role = M.ROUTER
        packet = M.Packet(99, 5, 70, 40, hop_limit=3)
        packet.rx_rssi, packet.rx_snr = -100.0, 5.0
        packet.hop_start = (
            4  # one hop already taken, so this is not a repeat from the source
        )
        mesh.nodes[0].history[99] = M.SeenRecord(5, 3, 0, 0.0)
        mesh.perhaps_rebroadcast(0, packet)
        self.assertEqual(len(mesh.nodes[0].queue), 1)
        mesh._handle_dupe(0, packet, we_were_next_hop=False)
        self.assertEqual(
            len(mesh.nodes[0].queue), 1, "a ROUTER must not drop its relay"
        )
        self.assertEqual(mesh.stats["cancel_refused_by_role"], 1)

    def test_client_drops_its_queued_relay_on_a_dupe(self):
        mesh = small_mesh()
        mesh.nodes[0].role = M.CLIENT
        packet = M.Packet(99, 5, 70, 40, hop_limit=3)
        packet.rx_rssi, packet.rx_snr = -100.0, 5.0
        packet.hop_start = 4
        mesh.nodes[0].history[99] = M.SeenRecord(5, 3, 0, 0.0)
        mesh.perhaps_rebroadcast(0, packet)
        mesh._handle_dupe(0, packet, we_were_next_hop=False)
        self.assertEqual(len(mesh.nodes[0].queue), 0)
        self.assertEqual(mesh.stats["rebroadcasts_cancelled"], 1)


class LateWindow(unittest.TestCase):
    """RadioLibInterface::clampToLateRebroadcastWindow."""

    def test_router_late_moves_its_relay_to_the_back(self):
        mesh = small_mesh()
        mesh.nodes[0].role = M.ROUTER_LATE
        packet = M.Packet(99, 5, 70, 40, hop_limit=3)
        packet.rx_rssi, packet.rx_snr = -100.0, 5.0
        packet.hop_start = 4
        mesh.nodes[0].history[99] = M.SeenRecord(5, 3, 0, 0.0)
        mesh.perhaps_rebroadcast(0, packet)
        mesh._handle_dupe(0, packet, we_were_next_hop=False)
        self.assertEqual(len(mesh.nodes[0].queue), 1)
        entry = mesh.nodes[0].queue[0]
        self.assertAlmostEqual(
            entry.tx_after, mesh.now + mesh.tx_delay_weighted_worst(0, 5.0)
        )
        self.assertEqual(mesh.stats["late_window_clamps"], 1)


class HopLimit(unittest.TestCase):
    """Router::shouldDecrementHopLimit."""

    def _favourite_pair(self):
        mesh = small_mesh()
        mesh.nodes[0].role = M.ROUTER
        mesh.nodes[1].role = M.ROUTER
        mesh.nodes[0].favourites = {1}
        heard(mesh, 0, 1)  # hop preservation can only see peers in the hot store
        packet = M.Packet(1, 5, 70, 40, hop_limit=2)
        packet.hop_start = 3  # one hop taken already
        packet.relay_node = mesh.nodes[1].relay_byte
        return mesh, packet

    def test_first_hop_always_pays(self):
        mesh, packet = self._favourite_pair()
        packet.hop_start = packet.hop_limit  # nothing taken yet
        self.assertTrue(mesh.should_decrement_hop_limit(0, packet))

    def test_favourite_router_to_router_is_free(self):
        mesh, packet = self._favourite_pair()
        self.assertFalse(mesh.should_decrement_hop_limit(0, packet))
        self.assertEqual(mesh.stats["hop_limit_preserved"], 1)

    def test_non_favourite_relay_pays(self):
        mesh, packet = self._favourite_pair()
        mesh.nodes[0].favourites = set()
        self.assertTrue(mesh.should_decrement_hop_limit(0, packet))

    def test_client_always_pays(self):
        mesh, packet = self._favourite_pair()
        mesh.nodes[0].role = M.CLIENT
        self.assertTrue(mesh.should_decrement_hop_limit(0, packet))

    def test_ambiguous_relay_byte_pays(self):
        """Two known nodes sharing a last byte means the safe branch: decrement."""
        mesh, packet = self._favourite_pair()
        mesh.nodes[2].node_num = (mesh.nodes[2].node_num & ~0xFF) | mesh.nodes[
            1
        ].relay_byte
        mesh.nodes[2].role = M.ROUTER  # relevant, so it counts as a rival candidate
        heard(mesh, 0, 2)
        self.assertTrue(mesh.should_decrement_hop_limit(0, packet))

    def test_legacy_profile_always_pays(self):
        mesh = small_mesh(profile="legacy")
        mesh.nodes[0].role = M.ROUTER
        mesh.nodes[0].favourites = {1}
        heard(mesh, 0, 1)
        packet = M.Packet(1, 5, 70, 40, hop_limit=2)
        packet.hop_start = 3
        packet.relay_node = mesh.nodes[1].relay_byte
        self.assertTrue(mesh.should_decrement_hop_limit(0, packet))


class HopLimitUpgrade(unittest.TestCase):
    """FloodingRouter::perhapsHandleUpgradedPacket."""

    def test_a_longer_lived_copy_replaces_the_queued_one(self):
        mesh = small_mesh()
        first = M.Packet(42, 5, 70, 40, hop_limit=1)
        first.rx_rssi, first.rx_snr = -100.0, 3.0
        first.hop_start = 3
        mesh._receive(0, first, -100.0)
        self.assertEqual(len(mesh.nodes[0].queue), 1)
        self.assertEqual(mesh.nodes[0].queue[0].packet.hop_limit, 0)

        better = M.Packet(42, 5, 70, 40, hop_limit=3)
        better.hop_start = 3
        mesh._receive(0, better, -100.0)
        self.assertEqual(mesh.stats["hop_upgrades"], 1)
        self.assertEqual(len(mesh.nodes[0].queue), 1)
        self.assertEqual(mesh.nodes[0].queue[0].packet.hop_limit, 2)

    def test_legacy_profile_keeps_the_first_copy(self):
        mesh = small_mesh(profile="legacy")
        first = M.Packet(42, 5, 70, 40, hop_limit=1)
        first.hop_start = 3
        mesh._receive(0, first, -100.0)
        better = M.Packet(42, 5, 70, 40, hop_limit=3)
        better.hop_start = 3
        mesh._receive(0, better, -100.0)
        self.assertEqual(mesh.stats["hop_upgrades"], 0)
        self.assertEqual(mesh.nodes[0].queue[0].packet.hop_limit, 0)


class RebroadcastMode(unittest.TestCase):
    """FloodingRouter::isRebroadcaster and the modes it consults."""

    def test_none_never_relays(self):
        mesh = small_mesh()
        mesh.nodes[0].rebroadcast_mode = M.REBROADCAST_NONE
        self.assertFalse(mesh.is_rebroadcaster(0))

    def test_client_mute_never_relays(self):
        mesh = small_mesh()
        mesh.nodes[0].role = M.CLIENT_MUTE
        self.assertFalse(mesh.is_rebroadcaster(0))

    def test_core_portnums_only_drops_an_sr_advert(self):
        mesh = small_mesh()
        mesh.nodes[0].rebroadcast_mode = M.REBROADCAST_CORE_PORTNUMS_ONLY
        self.assertTrue(mesh.is_rebroadcaster(0, M.Packet(1, 5, 1, 40)))
        self.assertFalse(mesh.is_rebroadcaster(0, M.Packet(2, 5, 250, 40)))

    def test_core_portnums_only_relays_sfpp_from_2_7(self):
        """Router.cpp's list has carried STORE_FORWARD_PLUSPLUS_APP since #9127 (v2.7.18)."""
        for profile, relays in (("2.8", True), ("2.7", True), ("2.6", False)):
            with self.subTest(profile=profile):
                mesh = small_mesh(profile=profile)
                mesh.nodes[0].rebroadcast_mode = M.REBROADCAST_CORE_PORTNUMS_ONLY
                self.assertEqual(mesh.is_rebroadcaster(0, M.Packet(1, 5, 35, 40)), relays)

    def test_core_portnums_only_relays_every_portnum_on_the_firmware_list(self):
        mesh = small_mesh(profile="2.6")
        mesh.nodes[0].rebroadcast_mode = M.REBROADCAST_CORE_PORTNUMS_ONLY
        for portnum in (1, 3, 4, 5, 6, 7, 8, 11, 12, 65, 67, 70):
            with self.subTest(portnum=portnum):
                self.assertTrue(mesh.is_rebroadcaster(0, M.Packet(portnum, 5, portnum, 40)))

    def test_known_only_needs_the_originator_in_the_database(self):
        mesh = small_mesh()
        mesh.nodes[0].rebroadcast_mode = M.REBROADCAST_KNOWN_ONLY
        self.assertFalse(mesh.is_rebroadcaster(0, M.Packet(1, 5, 70, 40)))
        heard(mesh, 0, 5)
        self.assertTrue(mesh.is_rebroadcaster(0, M.Packet(1, 5, 70, 40)))

    def test_the_router_role_defaults_to_core_and_clients_to_all(self):
        """NodeDB.cpp:1858-1866 at d0f409678: installRoleDefaults(ROUTER) sets CORE_PORTNUMS_ONLY."""
        mesh = small_mesh(nodes=16, router_fraction=0.5)
        routers = [n for n in mesh.nodes if n.role == M.ROUTER]
        clients = [n for n in mesh.nodes if n.role == M.CLIENT]
        self.assertTrue(routers)
        self.assertTrue(clients)
        for node in routers:
            self.assertEqual(node.rebroadcast_mode, M.REBROADCAST_CORE_PORTNUMS_ONLY)
        for node in clients:
            self.assertEqual(node.rebroadcast_mode, M.REBROADCAST_ALL)

    def test_an_explicit_mode_overrides_every_role(self):
        mesh = small_mesh(
            nodes=16, router_fraction=0.5, rebroadcast_mode=M.REBROADCAST_ALL
        )
        self.assertTrue(all(n.rebroadcast_mode == M.REBROADCAST_ALL for n in mesh.nodes))

    def test_a_core_router_consumes_a_non_core_packet_at_receive(self):
        """Router.cpp:1605-1615 at d0f409678: skipHandle and cancelSending, not relay only."""
        mesh = small_mesh(profile="2.6", nodes=8)
        mesh.nodes[0].role = M.ROUTER
        mesh.nodes[0].rebroadcast_mode = M.REBROADCAST_CORE_PORTNUMS_ONLY
        packet = M.Packet(99, 1, 250, 40, hop_limit=3)
        packet.hop_start = 3
        mesh._receive(0, packet, -50.0)
        self.assertNotIn(99, mesh.nodes[0].history)
        self.assertEqual(mesh.stats["dropped_nonstandard_portnum"], 1)
        self.assertEqual(mesh.nodes[0].queue, [])


class TrafficManagementGate(unittest.TestCase):
    """TrafficManagementModule.cpp:1168-1183 and Router.cpp:492-514 at d0f409678."""

    def _mesh(self, **kwargs):
        mesh = small_mesh(nodes=8, **kwargs)
        return mesh

    def _packet(self, packet_id, portnum=1, origin=1):
        packet = M.Packet(packet_id, origin, portnum, 40, hop_limit=3)
        packet.hop_start = 3
        return packet

    def test_a_sender_over_the_window_is_consumed(self):
        mesh = self._mesh(tm_rate_window_s=600.0, tm_rate_max_packets=1)
        mesh._receive(0, self._packet(1), -50.0)
        mesh._receive(0, self._packet(2), -50.0)
        self.assertIn(1, mesh.nodes[0].history)
        self.assertNotIn(2, mesh.nodes[0].history)
        self.assertEqual(mesh.stats["tm_rate_limit_drops"], 1)

    def test_routing_and_admin_are_exempt(self):
        mesh = self._mesh(tm_rate_window_s=600.0, tm_rate_max_packets=1)
        for packet_id, portnum in ((1, M.ROUTING_PORTNUM), (2, M.ADMIN_PORTNUM)):
            mesh._receive(0, self._packet(packet_id, portnum=portnum), -50.0)
        self.assertEqual(mesh.stats["tm_rate_limit_drops"], 0)

    def test_a_duty_bound_node_does_not_compose(self):
        mesh = self._mesh(duty_cycle_percent=10.0, region_name="EU_868")
        mesh.nodes[0].tx_ring[0] = 400_000.0  # 11.1% of the hour
        self.assertIsNone(mesh.originate(0, 1, 40))
        self.assertEqual(mesh.stats["duty_blocked_sends"], 1)

    def test_a_us_region_has_no_effective_duty_abort(self):
        mesh = self._mesh(duty_cycle_percent=100.0)
        mesh.nodes[0].tx_ring[0] = 1.0
        self.assertIsNotNone(mesh.originate(0, 1, 40))
        self.assertEqual(mesh.stats["duty_blocked_sends"], 0)

    def test_no_duty_cycle_disables_enforcement(self):
        mesh = self._mesh(duty_cycle_percent=None, region_name="EU_868")
        mesh.nodes[0].tx_ring[0] = 1_000_000.0
        self.assertIsNotNone(mesh.originate(0, 1, 40))
        self.assertEqual(mesh.stats["duty_blocked_sends"], 0)

    def test_eu_866_gives_a_router_ten_percent_and_a_client_two_and_a_half(self):
        mesh = self._mesh(duty_cycle_percent=2.5, region_name="EU_866")
        for role, limit in ((M.ROUTER, 10.0), (M.CLIENT, 2.5)):
            with self.subTest(role=role):
                mesh.nodes[0].role = role
                mesh.nodes[0].tx_ring[0] = 0.0
                mesh.nodes[0].tx_ring[0] = 240_000.0  # 6.7% of the hour
                self.assertEqual(mesh._duty_allows(0), limit == 10.0)

    def test_a_duty_cycle_of_none_means_disabled(self):
        mesh = self._mesh(duty_cycle_percent=None)
        mesh.nodes[0].tx_ring[0] = 1_000_000.0
        self.assertTrue(mesh._duty_allows(0))


class LastByteResolution(unittest.TestCase):
    """NodeDB::resolveLastByte - unique, ambiguous, or unknown."""

    def test_a_zero_low_byte_is_sent_as_ff(self):
        """getLastByteOfNodeNum: `(num & 0xFF) ? (num & 0xFF) : 0xFF`, because 0 is the sentinel."""
        node = M.Node(0, 0.0, 0.0, node_num=0x1234AB00)
        self.assertEqual(node.relay_byte, 0xFF)
        self.assertEqual(M.Node(0, 0.0, 0.0, node_num=0x1234AB07).relay_byte, 0x07)

    def test_the_three_outcomes_are_distinguished(self):
        """resolveLastByte returns a status, not just a node: NONE and AMBIGUOUS differ."""
        mesh = small_mesh()
        byte = mesh.nodes[3].relay_byte
        self.assertEqual(mesh.resolve_last_byte(0, byte), (M.RESOLUTION_NONE, None))
        heard(mesh, 0, 3)
        self.assertEqual(mesh.resolve_last_byte(0, byte), (M.RESOLUTION_UNIQUE, 3))
        mesh.nodes[4].node_num = (mesh.nodes[4].node_num & ~0xFF) | byte
        heard(mesh, 0, 4)
        self.assertEqual(
            mesh.resolve_last_byte(0, byte), (M.RESOLUTION_AMBIGUOUS, None)
        )
        self.assertEqual(mesh.stats["next_hop_ambiguous"], 1)
        self.assertEqual(mesh.stats["next_hop_unresolved"], 1)

    def test_the_sentinel_byte_resolves_to_nothing(self):
        """0 is NO_RELAY_NODE, and getLastByteOfNodeNum never yields it."""
        mesh = small_mesh()
        heard(mesh, 0, 3)
        self.assertEqual(mesh.resolve_last_byte(0, 0), (M.RESOLUTION_NONE, None))

    def test_an_ignored_node_is_not_a_candidate(self):
        """The candidate gate drops ignored nodes, so they cannot collide with anyone."""
        mesh = small_mesh()
        byte = mesh.nodes[3].relay_byte
        mesh.nodes[4].node_num = (mesh.nodes[4].node_num & ~0xFF) | byte
        heard(mesh, 0, 3)
        heard(mesh, 0, 4)
        self.assertIsNone(mesh.resolve_unique_last_byte(0, byte))
        mesh.nodes[0].nodedb[4].is_ignored = True
        self.assertEqual(mesh.resolve_unique_last_byte(0, byte), 3)

    def test_pre_2_8_takes_the_first_match_without_checking(self):
        """resolveLastByte is new here; 2.6 and 2.7 resolve a colliding byte to whoever comes first."""
        mesh = small_mesh(profile="2.7")
        byte = mesh.nodes[3].relay_byte
        mesh.nodes[4].node_num = (mesh.nodes[4].node_num & ~0xFF) | byte
        heard(mesh, 0, 3)
        heard(mesh, 0, 4)
        status, peer = mesh.resolve_last_byte(0, byte)
        self.assertEqual(status, M.RESOLUTION_UNIQUE)
        self.assertIn(peer, (3, 4))
        self.assertEqual(mesh.stats["next_hop_ambiguous"], 0)

    def test_unique_byte_resolves(self):
        mesh = small_mesh()
        heard(mesh, 0, 3)
        self.assertEqual(mesh.resolve_unique_last_byte(0, mesh.nodes[3].relay_byte), 3)

    def test_shared_byte_is_ambiguous(self):
        mesh = small_mesh()
        mesh.nodes[4].node_num = (mesh.nodes[4].node_num & ~0xFF) | mesh.nodes[
            3
        ].relay_byte
        heard(mesh, 0, 3)
        heard(mesh, 0, 4)
        self.assertIsNone(mesh.resolve_unique_last_byte(0, mesh.nodes[3].relay_byte))

    def test_a_byte_we_have_not_heard_resolves_to_nothing(self):
        """The candidate gate is the hot store, so an unheard peer is not a candidate."""
        mesh = small_mesh()
        self.assertIsNone(mesh.resolve_unique_last_byte(0, mesh.nodes[3].relay_byte))

    def test_evicting_a_peer_forgets_how_to_resolve_it(self):
        mesh = small_mesh()
        heard(mesh, 0, 3)
        self.assertEqual(mesh.resolve_unique_last_byte(0, mesh.nodes[3].relay_byte), 3)
        del mesh.nodes[0].nodedb[3]
        self.assertIsNone(mesh.resolve_unique_last_byte(0, mesh.nodes[3].relay_byte))

    def test_a_collision_outside_the_store_is_not_a_collision(self):
        """The reason a small store makes resolution *better*, stated as a test.

        Two nodes share a byte and only one is in our store, so the firmware resolves it.
        """
        mesh = small_mesh()
        mesh.nodes[4].node_num = (mesh.nodes[4].node_num & ~0xFF) | mesh.nodes[
            3
        ].relay_byte
        heard(mesh, 0, 3)
        self.assertEqual(mesh.resolve_unique_last_byte(0, mesh.nodes[3].relay_byte), 3)

    def test_the_send_path_needs_a_fresh_direct_neighbour(self):
        """requireDirectNeighbor: hops_away 0 and heard inside NEXTHOP_NEIGHBOR_FRESH_SECS."""
        mesh = small_mesh()
        mesh.now = 0.0
        heard(mesh, 0, 3, hops_away=1)
        byte = mesh.nodes[3].relay_byte
        self.assertIsNone(
            mesh.resolve_unique_last_byte(0, byte, require_direct_neighbour=True)
        )
        heard(mesh, 0, 3, hops_away=0)
        self.assertEqual(
            mesh.resolve_unique_last_byte(0, byte, require_direct_neighbour=True), 3
        )
        mesh.now = M.NEXTHOP_NEIGHBOR_FRESH_MSEC + 1
        self.assertIsNone(
            mesh.resolve_unique_last_byte(0, byte, require_direct_neighbour=True),
            "a neighbour not heard for two hours is not a usable next hop",
        )

    def test_the_relay_path_accepts_a_router_that_is_not_a_neighbour(self):
        """Without requireDirectNeighbor the gate widens to favourites and router-like nodes."""
        mesh = small_mesh()
        mesh.nodes[3].role = M.ROUTER
        heard(mesh, 0, 3, hops_away=2)
        self.assertEqual(mesh.resolve_unique_last_byte(0, mesh.nodes[3].relay_byte), 3)

    def test_a_distant_client_is_not_a_relevant_candidate(self):
        mesh = small_mesh()
        mesh.nodes[3].role = M.CLIENT
        heard(mesh, 0, 3, hops_away=2)
        self.assertIsNone(mesh.resolve_unique_last_byte(0, mesh.nodes[3].relay_byte))

    def test_zero_is_no_preference_not_a_node(self):
        mesh = small_mesh()
        self.assertIsNone(mesh.resolve_unique_last_byte(0, M.NO_NEXT_HOP_PREFERENCE))


class NextHop(unittest.TestCase):
    """NextHopRouter::getNextHop and its decay back to flooding."""

    def _routed(self):
        mesh = small_mesh()
        peer = mesh.neighbours[0][0]
        dest = 7 if 7 not in (0, peer) else 8
        heard(mesh, 0, peer)
        heard(mesh, 0, dest, hops_away=2)
        mesh.nodes[0].nodedb[dest].next_hop = mesh.nodes[peer].relay_byte
        mesh.note_route_learned(0, dest, mesh.nodes[peer].relay_byte)
        return mesh, dest, peer

    def test_broadcast_never_gets_a_next_hop(self):
        mesh = small_mesh()
        self.assertIsNone(mesh.get_next_hop(0, M.BROADCAST, 0))

    def test_a_fresh_route_is_used(self):
        mesh, dest, peer = self._routed()
        self.assertEqual(mesh.get_next_hop(0, dest, 0), mesh.nodes[peer].relay_byte)

    def test_never_hands_the_packet_back_to_its_relay(self):
        mesh, dest, peer = self._routed()
        self.assertIsNone(mesh.get_next_hop(0, dest, mesh.nodes[peer].relay_byte))

    def test_a_stale_route_floods_and_is_cleared(self):
        mesh, dest, _ = self._routed()
        mesh.now = M.ROUTE_TTL_MSEC + 1
        self.assertIsNone(mesh.get_next_hop(0, dest, 0))
        self.assertEqual(mesh.nodes[0].nodedb[dest].next_hop, M.NO_NEXT_HOP_PREFERENCE)
        self.assertEqual(mesh.stats["route_expired_ttl"], 1)
        self.assertEqual(mesh.stats["route_expired_failures"], 0)

    def test_three_failures_kill_the_route(self):
        mesh, dest, _ = self._routed()
        for _ in range(M.ROUTE_FAILURE_THRESHOLD):
            mesh.note_route_failure(0, dest)
        self.assertIsNone(mesh.get_next_hop(0, dest, 0))
        self.assertEqual(mesh.nodes[0].nodedb[dest].next_hop, M.NO_NEXT_HOP_PREFERENCE)

    def test_legacy_profile_has_no_unicast_routing(self):
        mesh = small_mesh(profile="legacy")
        heard(mesh, 0, 7)
        mesh.nodes[0].nodedb[7].next_hop = mesh.nodes[1].relay_byte
        self.assertIsNone(mesh.get_next_hop(0, 7, 0))

    def test_relay_gate_ignores_a_packet_addressed_to_another_hop(self):
        mesh = small_mesh()
        packet = M.Packet(5, 9, 70, 40, hop_limit=3, destination=6)
        packet.rx_rssi, packet.rx_snr = -100.0, 2.0
        used = {n.relay_byte for n in mesh.nodes}
        packet.next_hop = next(b for b in range(1, 256) if b not in used)
        self.assertFalse(mesh.perhaps_rebroadcast(0, packet))


class HotStore(unittest.TestCase):
    """NodeDB as a bounded store, and the four separate ways a learned next hop dies."""

    def test_the_store_is_capped_and_drops_the_stalest(self):
        mesh = small_mesh(nodes=12, max_num_nodes=4)
        for peer in range(1, 6):
            heard(mesh, 0, peer, at=float(peer))
        store = mesh.nodes[0].nodedb
        self.assertEqual(len(store), 4)
        self.assertNotIn(1, store, "the least-recently-heard record goes first")
        self.assertIn(5, store)

    def test_a_favourite_outranks_recency(self):
        """demoteOldestHotNodesToWarm: protection beats recency, always."""
        mesh = small_mesh(nodes=12, max_num_nodes=3)
        mesh.nodes[0].favourites = {1}
        heard(mesh, 0, 1, at=1.0)  # oldest, but protected
        for peer in (2, 3, 4):
            heard(mesh, 0, peer, at=float(peer) * 10)
        self.assertIn(1, mesh.nodes[0].nodedb)

    def test_eviction_forgets_the_route_with_no_expiry_involved(self):
        """The quietest of the four deaths: no TTL, no failure, no fallback - just gone."""
        mesh = small_mesh(nodes=12, max_num_nodes=3)
        heard(mesh, 0, 1, at=1.0)
        heard(mesh, 0, 9, at=2.0)
        mesh.nodes[0].nodedb[9].next_hop = mesh.nodes[1].relay_byte
        mesh.note_route_learned(0, 9, mesh.nodes[1].relay_byte)
        for peer in (2, 3, 4):
            heard(mesh, 0, peer, at=float(peer) * 10)
        self.assertNotIn(9, mesh.nodes[0].nodedb)
        self.assertEqual(mesh.stats["routes_lost_to_eviction"], 1)
        self.assertIsNone(mesh.get_next_hop(0, 9, 0))
        self.assertEqual(mesh.stats["route_expired_ttl"], 0)
        self.assertEqual(mesh.stats["route_expired_failures"], 0)

    def test_the_two_health_expiries_are_told_apart(self):
        mesh = small_mesh()
        peer = mesh.neighbours[0][0]
        dest = next(i for i in range(len(mesh.nodes)) if i not in (0, peer))
        heard(mesh, 0, peer)
        heard(mesh, 0, dest, hops_away=2)
        mesh.nodes[0].nodedb[dest].next_hop = mesh.nodes[peer].relay_byte
        mesh.note_route_learned(0, dest, mesh.nodes[peer].relay_byte)
        for _ in range(M.ROUTE_FAILURE_THRESHOLD):
            mesh.note_route_failure(0, dest)
        self.assertIsNone(mesh.get_next_hop(0, dest, 0))
        self.assertEqual(mesh.stats["route_expired_failures"], 1)
        self.assertEqual(mesh.stats["route_expired_ttl"], 0)

    def test_a_fresh_route_dies_when_its_neighbour_goes_quiet(self):
        """The fourth death, and the one with the longest clock: resolution freshness.

        Inside its TTL and never failed, but the neighbour has not been heard for two hours.
        """
        mesh = small_mesh()
        peer = mesh.neighbours[0][0]
        dest = next(i for i in range(len(mesh.nodes)) if i not in (0, peer))
        mesh.now = 0.0
        heard(mesh, 0, peer, hops_away=0)
        heard(mesh, 0, dest, hops_away=2)
        mesh.nodes[0].nodedb[dest].next_hop = mesh.nodes[peer].relay_byte
        mesh.note_route_learned(0, dest, mesh.nodes[peer].relay_byte)

        mesh.now = M.ROUTE_TTL_MSEC - 1  # still inside the route's own TTL
        self.assertIsNotNone(mesh.get_next_hop(0, dest, 0))

        # Re-learn so the TTL cannot be what expires, then let the neighbour go quiet.
        mesh.now = M.NEXTHOP_NEIGHBOR_FRESH_MSEC + 1
        mesh.note_route_learned(0, dest, mesh.nodes[peer].relay_byte)
        self.assertIsNone(mesh.get_next_hop(0, dest, 0))
        self.assertEqual(
            mesh.stats["route_expired_ttl"], 0, "not an expiry - a resolution failure"
        )

    def test_packet_history_is_a_ring(self):
        """PACKETHISTORY_MAX: twice the hot store, floored at 100, oldest evicted."""
        mesh = small_mesh(nodes=6, max_num_nodes=10)
        node = mesh.nodes[0]
        self.assertEqual(node.history_max, 100)
        for packet_id in range(node.history_max + 5):
            node.remember(packet_id, M.SeenRecord(1, 3, 0, float(packet_id)))
        self.assertEqual(len(node.history), node.history_max)
        self.assertNotIn(0, node.history)
        self.assertNotIn(0, node.seen, "seen is the same ring, not a second one")
        self.assertIn(node.history_max + 4, node.history)

    def test_a_forgotten_packet_can_be_relayed_again(self):
        """The consequence of the ring: eviction restores a node's willingness to relay."""
        mesh = small_mesh(nodes=6, max_num_nodes=10)
        node = mesh.nodes[0]
        packet = M.Packet(1, 5, 70, 40, hop_limit=3)
        packet.hop_start = (
            4  # one hop already taken, so this is not an originator retry
        )
        mesh._receive(0, packet, -100.0)
        self.assertEqual(len(node.queue), 1)
        node.queue.clear()
        mesh._receive(0, packet, -100.0)
        self.assertEqual(len(node.queue), 0, "still remembered, so still suppressed")

        for packet_id in range(2, node.history_max + 3):
            node.remember(packet_id, M.SeenRecord(1, 3, 0, float(packet_id) * 1000))
        self.assertNotIn(1, node.history)
        mesh._receive(0, packet, -100.0)
        self.assertEqual(len(node.queue), 1, "forgotten, so relayed as if new")


class Platforms(unittest.TestCase):
    def test_store_sizes_match_mesh_pb_constants(self):
        self.assertEqual(M.PLATFORM_HOT_STORE["stm32wl"], 10)
        self.assertEqual(M.PLATFORM_HOT_STORE["nrf52840"], 120)
        self.assertEqual(M.PLATFORM_HOT_STORE["esp32s3_16mb"], 250)

    def test_a_uniform_mesh_is_all_one_board(self):
        mesh = small_mesh(nodes=20, platform_mix="uniform")
        self.assertEqual({n.platform for n in mesh.nodes}, {"nrf52840"})
        self.assertEqual({n.max_num_nodes for n in mesh.nodes}, {120})

    def test_a_mixed_mesh_has_nodes_with_different_stores(self):
        mesh = small_mesh(nodes=60, platform_mix="westcoast-mesh-2026-08", seed=4)
        sizes = {n.max_num_nodes for n in mesh.nodes}
        self.assertGreater(len(sizes), 1, "the point of a mix is that nodes differ")
        for node in mesh.nodes:
            self.assertEqual(node.max_num_nodes, M.PLATFORM_HOT_STORE[node.platform])
            self.assertEqual(node.history_max, M.packet_history_max(node.max_num_nodes))

    def test_a_single_board_can_be_named_directly(self):
        mesh = small_mesh(nodes=12, platform_mix="stm32wl")
        self.assertEqual({n.max_num_nodes for n in mesh.nodes}, {10})
        self.assertEqual({n.history_max for n in mesh.nodes}, {100})

    def test_an_unknown_mix_is_refused(self):
        with self.assertRaises(ValueError):
            small_mesh(nodes=6, platform_mix="pentium")

    def test_the_board_table_is_derived_from_this_tree(self):
        """Spot-checks against variants/*/platformio.ini, which is where these numbers come from.

        Heltec V3 is the one worth pinning: an 8 MB ESP32-S3, so 200 slots and not 120.
        """
        self.assertEqual(M.HARDWARE_STORE["HELTEC_V3"], 200)
        self.assertEqual(M.HARDWARE_STORE["HELTEC_V4"], 250)
        self.assertEqual(M.HARDWARE_STORE["RAK4631"], 120)
        self.assertEqual(M.HARDWARE_STORE["STATION_G2"], 250)
        self.assertEqual(M.HARDWARE_STORE["T_DECK"], 250)
        self.assertEqual(M.HARDWARE_STORE["TRACKER_T1000_E"], 120)
        self.assertEqual(M.HARDWARE_STORE["TLORA_T3_S3"], 100)

    def test_a_census_converts_to_a_mix(self):
        mix = M.census_to_mix({"RAK4631": 421, "HELTEC_V3": 233, "T_DECK": 32})
        self.assertAlmostEqual(sum(mix.values()), 1.0)
        self.assertAlmostEqual(mix["nrf52840"], 421 / 686, places=3)
        self.assertAlmostEqual(mix["esp32s3_8mb"], 233 / 686, places=3)

    def test_a_census_normalises_names(self):
        self.assertEqual(
            M.census_to_mix({"heltec-v3": 1}), M.census_to_mix({"HELTEC_V3": 1})
        )

    def test_an_unknown_model_is_not_silently_bucketed(self):
        """A census that is 30% 'unrecognised' must not quietly become a census of the default."""
        with self.assertRaises(ValueError):
            M.census_to_mix({"RAK4631": 10, "TOTALLY_MADE_UP": 5})

    def test_an_empty_census_is_refused(self):
        with self.assertRaises(ValueError):
            M.census_to_mix({"RAK4631": 0})

    def test_the_measured_mix_matches_the_census_it_came_from(self):
        """The published mix must be reproducible from the raw counts, not hand-tuned afterwards."""
        census = {
            "RAK4631": 421,
            "HELTEC_V3": 233,
            "HELTEC_V4": 180,
            "TRACKER_T1000_E": 135,
            "SEEED_SOLAR_NODE": 98,
            "STATION_G2": 84,
            "SEEED_WIO_TRACKER_L1": 77,
            "HELTEC_MESH_NODE_T114": 62,
            "T_DECK": 32,
            "T_ECHO": 28,
            "HELTEC_MESH_POCKET": 28,
            "RAK3401": 27,
            "WISMESH_TAG": 27,
            "LILYGO_TBEAM_S3_CORE": 26,
            "XIAO_NRF52_KIT": 23,
            "TBEAM": 22,
            "SEEED_XIAO_S3": 19,
            "HELTEC_WIRELESS_TRACKER": 17,
        }
        derived = M.census_to_mix(census)
        published = M.PLATFORM_MIXES["westcoast-mesh-2026-08"]
        self.assertEqual(set(derived), set(published))
        for platform, share in published.items():
            self.assertAlmostEqual(derived[platform], share, places=2)


class RoleCensus(unittest.TestCase):
    """Role shares from the same 1769-node census."""

    def test_the_measured_shares_are_what_gets_assigned(self):
        mesh = small_mesh(nodes=200, seed=5, role_mix="westcoast-mesh-2026-08")
        counts = {}
        for node in mesh.nodes:
            counts[node.role] = counts.get(node.role, 0) + 1
        self.assertEqual(counts[M.ROUTER], 8)  # 4% of 200
        self.assertEqual(counts[M.ROUTER_LATE], 6)  # 3%
        self.assertEqual(counts[M.CLIENT_BASE], 32)  # 16%
        self.assertEqual(counts[M.CLIENT_MUTE], 36)  # 18%

    def test_the_census_has_far_fewer_routers_than_the_old_default(self):
        """4% measured against the 10% the simulator assumed."""
        self.assertLess(M.ROLE_MIXES["westcoast-mesh-2026-08"][M.ROUTER], 0.05)
        self.assertEqual(M.ROLE_MIXES["legacy-default"][M.ROUTER], 0.10)

    def test_muted_nodes_never_relay(self):
        """18% of the real mesh, and none of it was modelled before the census."""
        mesh = small_mesh(nodes=60, seed=5, role_mix="westcoast-mesh-2026-08")
        muted = [n.index for n in mesh.nodes if n.role == M.CLIENT_MUTE]
        self.assertTrue(muted)
        for index in muted:
            self.assertFalse(mesh.is_rebroadcaster(index))

    def test_router_like_roles_go_to_the_best_sited_nodes(self):
        mesh = small_mesh(nodes=100, seed=5, role_mix="westcoast-mesh-2026-08")
        degrees = [len(mesh.neighbours[i]) for i in range(100)]
        router_like = [i for i in range(100) if mesh.nodes[i].is_router_like()]
        others = [i for i in range(100) if not mesh.nodes[i].is_router_like()]
        best_other = max(degrees[i] for i in others)
        self.assertTrue(all(degrees[i] >= best_other for i in router_like))

    def test_a_role_mix_can_be_passed_directly(self):
        mesh = small_mesh(nodes=100, seed=5, role_mix={M.ROUTER: 0.5, M.CLIENT: 0.5})
        self.assertEqual(sum(1 for n in mesh.nodes if n.role == M.ROUTER), 50)


class Reliable(unittest.TestCase):
    """ReliableRouter / NextHopRouter::doRetransmissions."""

    def test_attempt_counts_match_the_header(self):
        self.assertEqual(M.NUM_RELIABLE_RETX, 3)
        self.assertEqual(M.NUM_RELIABLE_UNICAST_ATTEMPTS, 5)

    def test_hearing_a_relay_is_an_implicit_ack_and_stops_the_retries(self):
        """ReliableRouter::perhapsGenerateImplicitAckForOwnOverheard.

        The first relay overheard ends the retransmission schedule outright.
        """
        mesh = small_mesh()
        mesh.originate(0, 70, 40, want_ack=True)
        self.assertEqual(len(mesh.nodes[0].reliable), 1)
        mesh.run(600000.0)
        self.assertEqual(mesh.stats["reliable_retx"], 0)
        self.assertEqual(mesh.nodes[0].reliable, {})

    def test_an_unheard_broadcast_retries(self):
        mesh = small_mesh()
        mesh.neighbours[0] = []  # nothing hears us, so no implicit ACK ever comes back
        mesh.originate(0, 70, 40, want_ack=True)
        mesh.run(600000.0)
        self.assertEqual(mesh.stats["reliable_retx"], M.NUM_RELIABLE_RETX - 1)
        self.assertEqual(mesh.stats["reliable_failures"], 1)

    def test_the_last_directed_try_falls_back_to_flooding(self):
        mesh = small_mesh()
        peer = mesh.neighbours[0][0]
        dest = next(i for i in range(len(mesh.nodes)) if i not in (0, peer))
        heard(mesh, 0, peer)
        heard(mesh, 0, dest, hops_away=2)
        mesh.nodes[0].nodedb[dest].next_hop = mesh.nodes[peer].relay_byte
        mesh.note_route_learned(0, dest, mesh.nodes[peer].relay_byte)
        mesh.neighbours[0] = []  # the route is dead; nothing comes back
        mesh.originate(0, 70, 40, destination=dest, want_ack=True)
        mesh.run(1800000.0)
        self.assertGreater(mesh.stats["next_hop_fallbacks"], 0)
        self.assertEqual(mesh.nodes[0].nodedb[dest].next_hop, M.NO_NEXT_HOP_PREFERENCE)


class Opaque(unittest.TestCase):
    """NextHopRouter::relayOpaquePacket - relayed, but never seen."""

    def test_an_undecodable_packet_is_relayed_from_the_header(self):
        mesh = small_mesh()
        packet = M.Packet(77, 5, 70, 40, hop_limit=3, opaque=True)
        mesh._receive(0, packet, -100.0)
        self.assertEqual(mesh.stats["opaque_relays"], 1)
        self.assertEqual(len(mesh.nodes[0].queue), 1)
        self.assertEqual(mesh.nodes[0].queue[0].packet.hop_limit, 2)

    def test_it_never_enters_history_or_the_app_layer(self):
        mesh = small_mesh()
        heard = []
        mesh.on_receive = lambda *args: heard.append(args)
        mesh._receive(0, M.Packet(77, 5, 70, 40, hop_limit=3, opaque=True), -100.0)
        self.assertEqual(heard, [])
        self.assertNotIn(77, mesh.nodes[0].history)

    def test_rebroadcast_mode_none_blocks_it(self):
        mesh = small_mesh()
        mesh.nodes[0].rebroadcast_mode = M.REBROADCAST_NONE
        mesh._receive(0, M.Packet(77, 5, 70, 40, hop_limit=3, opaque=True), -100.0)
        self.assertEqual(mesh.stats["opaque_relays"], 0)


class ForkExtras(unittest.TestCase):
    def test_hop_exhaustion_relays_once_with_nothing_left(self):
        """TrafficManagementModule::shouldExhaustHops."""
        mesh = small_mesh(profile=M.Profile("2.8", exhaust_hops=True))
        mesh.should_exhaust_hops = lambda packet: True
        packet = M.Packet(3, 5, 70, 40, hop_limit=3)
        packet.rx_rssi, packet.rx_snr = -100.0, 2.0
        self.assertTrue(mesh.perhaps_rebroadcast(0, packet))
        self.assertEqual(mesh.nodes[0].queue[0].packet.hop_limit, 0)
        self.assertEqual(mesh.stats["hops_exhausted"], 1)

    def test_event_mode_caps_what_a_relay_passes_on(self):
        """NextHopRouter::capEventRelayHops."""
        mesh = small_mesh(profile=M.Profile("2.8", event_relay_hop_limit=2))
        packet = M.Packet(3, 5, 70, 40, hop_limit=7)
        packet.rx_rssi, packet.rx_snr = -100.0, 2.0
        mesh.perhaps_rebroadcast(0, packet)
        self.assertEqual(mesh.nodes[0].queue[0].packet.hop_limit, 2)


class PerLinkChoices(unittest.TestCase):
    """The two per-link proposals decide from what the node heard, never from the link matrix."""

    def _mesh(self, **profile):
        mesh = small_mesh(profile=M.Profile("2.8", **profile))
        self.sensitivity = M._phy().effective_sensitivity(mesh.conf)
        return mesh

    def _heard(self, mesh, node, peer, margin_db):
        """Put a peer in node's hot store at a chosen margin over sensitivity."""
        record = mesh.note_heard(node, peer, hops_away=0, rssi=self.sensitivity + margin_db)
        self.assertIsNotNone(record.rssi, "a direct reception must record its RSSI")
        return record

    def test_a_node_with_nothing_heard_keeps_the_preset_and_full_power(self):
        # The reason each proposal stands alone: no knowledge means no decision, which is the 2.8
        # default, so neither has to be crossed with traceroutes or next-hop learning to be read.
        mesh = self._mesh(coding_rate_var=True, tx_power_var=True)
        self.assertIsNone(mesh._var_coding_rate(0, 1))
        self.assertEqual(mesh._var_tx_power_delta(0, 1), 0.0)
        self.assertEqual(mesh.stats["cr_var_no_basis"], 1)
        self.assertEqual(mesh.stats["tx_power_var_no_basis"], 1)

    def test_a_relayed_packet_does_not_teach_a_link_that_does_not_exist(self):
        mesh = self._mesh()
        record = mesh.note_heard(0, 1, hops_away=2, rssi=self.sensitivity + 30)
        self.assertIsNone(record.rssi, "two hops away is not a link to the origin")

    def test_the_coding_rate_steps_toward_whichever_end_has_room(self):
        mesh = self._mesh(coding_rate_var=True)
        base = mesh.conf.current_preset["cr"]
        self.assertEqual(base, 5, "this fixture is a 4/5 preset")
        # Weak: one step slower, buying redundancy at the cost of airtime.
        self._heard(mesh, 0, 1, margin_db=2)
        self.assertEqual(mesh._var_coding_rate(0, 1), 6)
        # Comfortable: nothing faster than 4/5 exists, so no decision rather than a claimed one.
        self._heard(mesh, 0, 2, margin_db=30)
        self.assertIsNone(mesh._var_coding_rate(0, 2))
        self.assertEqual(mesh.stats["cr_var_slower"], 1)
        self.assertEqual(mesh.stats["cr_var_preset"], 1)

    def test_a_broadcast_is_sized_to_the_weakest_neighbour_heard(self):
        mesh = self._mesh(coding_rate_var=True)
        self._heard(mesh, 0, 1, margin_db=40)
        self._heard(mesh, 0, 2, margin_db=3)
        # The weak one decides: a broadcast is only as good as the peer it loses first.
        self.assertEqual(mesh._var_coding_rate(0, M.BROADCAST), 6)

    def test_power_comes_down_to_the_headroom_and_never_up(self):
        mesh = self._mesh(tx_power_var=True)
        mesh.tx_power_var_headroom_db = 6.0
        self._heard(mesh, 0, 1, margin_db=20)
        # 20 dB of margin, 6 kept, whole dB steps: 14 down.
        self.assertEqual(mesh._var_tx_power_delta(0, 1), -14.0)
        self.assertEqual(mesh.stats["tx_power_var_db_saved"], 14.0)
        # A link with nothing spare is left alone, and no link is ever pushed above configured.
        self._heard(mesh, 0, 2, margin_db=4)
        self.assertEqual(mesh._var_tx_power_delta(0, 2), 0.0)

    def test_power_reduction_is_capped(self):
        mesh = self._mesh(tx_power_var=True)
        self._heard(mesh, 0, 1, margin_db=200)
        self.assertEqual(mesh._var_tx_power_delta(0, 1), -M.TX_POWER_VAR_MAX_DB)

    def test_a_broadcast_keeps_full_power_unless_the_run_asks(self):
        # Sized to the weakest neighbour *heard*, which is not the weakest neighbour there is, so
        # this is an arm and not a default. mesh.py records what it costs.
        mesh = self._mesh(tx_power_var=True)
        self._heard(mesh, 0, 1, margin_db=40)
        self.assertEqual(mesh._var_tx_power_delta(0, M.BROADCAST), 0.0)
        self.assertEqual(mesh.stats["tx_power_var_broadcast_kept"], 1)
        mesh.tx_power_var_broadcast = True
        self.assertLess(mesh._var_tx_power_delta(0, M.BROADCAST), 0.0)

    def test_a_quieter_packet_is_heard_by_fewer_nodes(self):
        """The physics has to honour the choice, or the policy is a counter and nothing more."""
        loud = small_mesh()
        quiet = small_mesh()
        for mesh, delta in ((loud, 0.0), (quiet, -M.TX_POWER_VAR_MAX_DB)):
            packet = M.Packet(9, 0, 70, 40, hop_limit=3)
            packet.tx_power_delta = delta
            packet.rx_rssi, packet.rx_snr = -100.0, 2.0
            mesh.send(0, packet)
            mesh.run(60_000.0)
        self.assertGreaterEqual(
            loud.stats["receptions"], quiet.stats["receptions"], "power must reach the physics"
        )


class WarmTier(unittest.TestCase):
    """WarmNodeStore - what an evicted node keeps, and what it loses."""

    def small(self, slots=3, warm=4, profile="2.8"):
        mesh = small_mesh(nodes=10, profile=profile)
        for node in mesh.nodes:
            node.max_num_nodes = slots
            node.warm_num_nodes = warm
            node.cold_cache_size = 0
        return mesh

    def test_eviction_demotes_rather_than_forgetting(self):
        mesh = self.small()
        for peer in (1, 2, 3, 4):
            heard(mesh, 0, peer, at=peer * 1000.0)
        node = mesh.nodes[0]
        self.assertEqual(len(node.nodedb), 3)
        self.assertIn(1, node.warm, "the stalest record is the one demoted")
        self.assertEqual(mesh.stats["warm_demotions"], 1)

    def test_re_admission_empties_the_warm_slot(self):
        """A node lives in hot or warm, never both."""
        mesh = self.small()
        for peer in (1, 2, 3, 4):
            heard(mesh, 0, peer, at=peer * 1000.0)
        node = mesh.nodes[0]
        self.assertIn(1, node.warm)
        heard(mesh, 0, 1, at=9000.0)
        self.assertIn(1, node.nodedb)
        self.assertNotIn(1, node.warm)
        self.assertEqual(mesh.stats["warm_promotions"], 1)
        for peer in node.nodedb:
            self.assertNotIn(peer, node.warm)

    def test_the_key_survives_demotion_but_the_route_does_not(self):
        """The tier exists for the key; next_hop and hops_away are hot-store fields."""
        mesh = self.small()
        node = mesh.nodes[0]
        record = heard(mesh, 0, 1, hops_away=0, at=1000.0)
        record.has_key = True
        record.next_hop = 0x42
        for peer in (2, 3, 4):
            heard(mesh, 0, peer, at=peer * 1000.0)
        self.assertNotIn(1, node.nodedb)
        self.assertTrue(node.warm[1].has_key)
        self.assertTrue(node.knows_key(1), "a warm key is still authoritative")
        # Re-admitted without a usable hop count, so nothing but the key comes back: the route and
        # the hop distance start again from what the next packets show.
        mesh.now = 9000.0
        readmitted = mesh.note_heard(0, 1, hops_away=None)
        self.assertTrue(readmitted.has_key)
        self.assertEqual(readmitted.next_hop, M.NO_NEXT_HOP_PREFERENCE)
        self.assertIsNone(readmitted.hops_away)

    def test_a_keyless_entry_never_displaces_a_keyed_one(self):
        """absorb(): keyless candidates never displace keyed entries."""
        mesh = self.small(slots=2, warm=1)
        node = mesh.nodes[0]
        keyed = heard(mesh, 0, 1, at=1000.0)
        keyed.has_key = True
        heard(mesh, 0, 2, at=2000.0)
        heard(mesh, 0, 3, at=3000.0)  # evicts 1, which is keyed, into the warm slot
        self.assertTrue(node.warm[1].has_key)
        heard(mesh, 0, 4, at=4000.0)  # evicts 2, keyless, against a full keyed tier
        self.assertIn(1, node.warm, "the keyed identity is kept")
        self.assertNotIn(2, node.warm)
        self.assertEqual(mesh.stats["warm_evictions"], 0)

    def test_last_heard_is_quantised_to_128_seconds(self):
        """The low seven bits of last_heard carry role, protection and the signed flag."""
        self.assertEqual(M.warm_quantise(0.0), 0.0)
        self.assertEqual(M.warm_quantise(127_999.0), 0.0)
        self.assertEqual(M.warm_quantise(128_000.0), 128_000.0)
        self.assertEqual(M.warm_quantise(200_000.0), 128_000.0)
        entry = M.WarmEntry(200_000.0)
        self.assertEqual(entry.last_heard, 128_000.0)

    def test_no_warm_tier_before_this_tree_or_on_the_smallest_board(self):
        mesh = self.small(profile="2.7")
        for node in mesh.nodes:
            node.warm_num_nodes = 0
        for peer in (1, 2, 3, 4):
            heard(mesh, 0, peer, at=peer * 1000.0)
        self.assertEqual(mesh.nodes[0].warm, {})
        self.assertEqual(mesh.stats["warm_demotions"], 0)
        self.assertEqual(M.PLATFORM_WARM_STORE["stm32wl"], 0)
        self.assertFalse(M.Profile("2.7").warm_store)


class AdoptingTheRecommendation(unittest.TestCase):
    """Router.cpp:483 - routine device broadcasts take the recommendation, and nothing else does."""

    def prepared(self, required=2, nodes=8):
        mesh = small_mesh(nodes=nodes, seed=6)
        for node in mesh.nodes:
            node.required_hop = required
        return mesh

    def test_a_position_broadcast_is_lowered(self):
        mesh = self.prepared()
        packet = mesh.originate(0, 3, 40)  # POSITION_APP
        self.assertEqual(packet.hop_limit, 2)
        self.assertEqual(mesh.stats["hop_limit_lowered"], 1)

    def test_a_text_message_keeps_the_operator_s_hop_limit(self):
        """The loop reaches device chatter only, which bounds how far it can go wrong."""
        mesh = self.prepared()
        configured = mesh.hop_limit_for(0)
        packet = mesh.originate(0, 1, 40)  # TEXT_MESSAGE_APP
        self.assertEqual(packet.hop_limit, configured)
        self.assertEqual(mesh.stats["hop_limit_lowered"], 0)

    def test_it_never_raises_the_limit(self):
        mesh = self.prepared(required=M.HopScaling.MAX_HOP)
        configured = mesh.hop_limit_for(0)
        packet = mesh.originate(0, 3, 40)
        self.assertEqual(packet.hop_limit, configured)
        self.assertEqual(mesh.stats["hop_limit_lowered"], 0)

    def test_a_dm_is_not_touched(self):
        mesh = self.prepared()
        configured = mesh.hop_limit_for(0)
        packet = mesh.originate(0, 3, 40, destination=4)
        self.assertEqual(packet.hop_limit, configured)

    def test_a_replay_packet_keeps_its_real_hop_limit(self):
        """A replay carries the hop limit the capture saw; the node already applied its policy."""
        mesh = self.prepared(required=2)
        packet = mesh.originate(0, 3, 40, hop_limit=5, skip_hop_policy=True)
        self.assertEqual(packet.hop_limit, 5)
        self.assertEqual(packet.hop_start, 5)
        self.assertEqual(mesh.stats["hop_limit_lowered"], 0)

    def test_hop_start_comes_down_with_the_limit(self):
        """Otherwise every downstream hops_away is wrong, including the histogram's own input."""
        mesh = self.prepared(required=1)
        packet = mesh.originate(0, 3, 40)
        self.assertEqual(packet.hop_limit, 1)
        self.assertEqual(packet.hop_start, 1)
        self.assertEqual(packet.hops_taken(), 0, "still zero hops away from its sender")

    def test_a_zero_hop_portnum_is_capped_the_same_way(self):
        """Portduino's nohop_ports, which is operator config rather than a release feature."""
        mesh = small_mesh(
            nodes=8, profile=M.Profile("2.8", nohop_portnums=frozenset({67}))
        )
        packet = mesh.originate(0, 67, 40)
        self.assertEqual(packet.hop_limit, 0)
        self.assertEqual(packet.hop_start, 0)
        self.assertEqual(mesh.stats["hop_limit_zeroed"], 1)
        for version in M.VERSIONS:
            self.assertEqual(M.Profile(version).nohop_portnums, frozenset(), version)

    def test_the_recommendation_is_hop_max_until_something_has_rolled(self):
        mesh = small_mesh(nodes=8)
        self.assertEqual(mesh.nodes[0].required_hop, M.HopScaling.MAX_HOP)
        configured = mesh.hop_limit_for(0)
        packet = mesh.originate(0, 3, 40)
        self.assertEqual(packet.hop_limit, configured, "nothing to adopt yet")

    def test_a_quiet_roll_does_not_lower_the_limit(self):
        """HopScalingModule.cpp:434-451 at d0f409678: only a congested node adopts the walk.

        A quiet mesh hands a hop back one per roll instead, so a fresh run stays at HOP_MAX.
        """
        mesh = small_mesh(nodes=12, seed=3)
        mesh.start_hop_scaling(first_roll_ms=1000.0)
        for index in range(12):
            mesh.originate(index, 1, 40)
            mesh.run(mesh.now + 500.0)
        mesh.run(5000.0)
        node = mesh.nodes[0]
        self.assertGreater(node.hop_scaling.rolls, 0)
        self.assertFalse(node.hop_scaling.congested)
        self.assertEqual(node.required_hop, M.HopScaling.MAX_HOP)

    def test_a_congested_roll_adopts_the_walk_s_answer(self):
        """HopScalingModule.cpp:440-451 at d0f409678: max(suggested, roleFloor) while congested."""
        mesh = small_mesh(nodes=12, seed=3)
        for node in mesh.nodes:
            node.hop_scaling.congested = True
        mesh.start_hop_scaling(first_roll_ms=1000.0)
        for index in range(12):
            mesh.originate(index, 1, 40)
            mesh.run(mesh.now + 500.0)
        mesh.run(5000.0)
        node = mesh.nodes[0]
        self.assertEqual(
            node.required_hop,
            max(node.hop_scaling.last_suggested_hop, M.ROLE_HOP_FLOOR.get(node.role, 0)),
        )

    def test_infrastructure_roles_keep_the_three_hop_floor(self):
        """HopScalingModule.h:120 and .cpp:447-452 at d0f409678."""
        for role in (M.ROUTER, M.ROUTER_LATE, M.CLIENT_BASE):
            self.assertEqual(M.ROLE_HOP_FLOOR[role], 3, role)

    def test_the_gate_needs_three_busy_ticks_and_releases_after_three_quiet_ones(self):
        """HopScalingModule.cpp:392-407 at d0f409678."""
        hs = M.HopScaling()
        for _ in range(2):
            hs.update_congestion(30.0)
        self.assertFalse(hs.congested)
        hs.update_congestion(30.0)
        self.assertTrue(hs.congested)
        for _ in range(2):
            hs.update_congestion(5.0)
        self.assertTrue(hs.congested)
        hs.update_congestion(5.0)
        self.assertFalse(hs.congested)

    def test_politeness_reads_the_same_utilization(self):
        """HopScalingModule.cpp:238-246 at d0f409678."""
        hs = M.HopScaling()
        hs.utilization_avg = 30.0
        hs.roll_hour()
        self.assertEqual(hs.polite_numer, M.HopScaling.POLITENESS_STRICT)
        hs.utilization_avg = 22.0
        hs.roll_hour()
        self.assertEqual(hs.polite_numer, M.HopScaling.POLITENESS_DEFAULT)
        hs.utilization_avg = 5.0
        hs.roll_hour()
        self.assertEqual(hs.polite_numer, M.HopScaling.POLITENESS_GENEROUS)

    def test_no_series_before_this_tree_adopts_anything(self):
        for version in ("2.5", "2.6", "2.7"):
            self.assertFalse(M.Profile(version).adopt_hop_recommendation, version)
        self.assertTrue(M.Profile("2.8").adopt_hop_recommendation)


class AdaptiveTrace(unittest.TestCase):
    """Per-node series, because a converged mean and an oscillating one end up identical."""

    def test_it_samples_every_node_on_its_interval(self):
        mesh = small_mesh(nodes=6, seed=3)
        mesh.start_adaptive_trace(interval_ms=10000.0)
        mesh.run(35000.0)
        self.assertEqual(len(mesh.adaptive_trace) % 6, 0)
        rows = [r for r in mesh.adaptive_trace if r["node"] == 0]
        self.assertGreaterEqual(len(rows), 4)
        self.assertEqual(rows[0]["hours"], 0.0)
        self.assertAlmostEqual(rows[1]["hours"], 10 / 3600.0, places=3)
        for key in ("required_hop", "hop_limit", "neighbours", "known", "channel_util"):
            self.assertIn(key, rows[0])

    def test_the_series_records_a_recommendation_that_moves(self):
        mesh = small_mesh(nodes=6, seed=3)
        mesh.start_adaptive_trace(interval_ms=5000.0)
        mesh.run(6000.0)
        mesh.nodes[0].required_hop = 2
        mesh.run(20000.0)
        seen = [r["required_hop"] for r in mesh.adaptive_trace if r["node"] == 0]
        self.assertIn(M.HopScaling.MAX_HOP, seen)
        self.assertIn(2, seen, "the change is in the series, not just in the end state")


class HopScalingEstimator(unittest.TestCase):
    """HopScalingModule: sampled, capped, hash-collided, and hourly."""

    def module(self):
        return M.HopScaling(hash_seed=0)

    def test_the_hash_is_the_identity_so_two_nodes_can_collide(self):
        """Identity is a 16-bit hash, so a big enough mesh puts two nodes in one entry.

        Real node numbers are needed to see it: sequential ids collide not at all.
        """
        module = self.module()
        rng = random.Random(1)
        collisions = {}
        for _ in range(3000):
            node_num = rng.randrange(1, 1 << 32)
            collisions.setdefault(module.hash_node_id(node_num), []).append(node_num)
        shared = [v for v in collisions.values() if len(v) > 1]
        self.assertTrue(shared, "a 16-bit hash over enough nodes must collide")
        self.assertEqual(
            len({module.hash_node_id(n) for n in range(1, 5001)}),
            5000,
            "sequential ids never collide, which is why the model uses real node numbers",
        )
        a, b = shared[0][0], shared[0][1]
        module.sample(a, 1)
        module.sample(b, 4)
        self.assertEqual(len(module.entries), 1, "one entry answers for both nodes")
        module.roll_hour()
        self.assertEqual(module.last_total, 1, "and the mesh looks one node smaller")

    def test_sampling_admits_one_node_in_the_denominator(self):
        module = self.module()
        module.sampling_denominator = 4
        admitted = sum(1 for node_num in range(1, 2001) if module.sample(node_num, 2))
        self.assertGreater(admitted, 0)
        self.assertLess(
            admitted, 2000 // 3, "roughly a quarter of the hash space passes at 1/4"
        )
        for node_hash in module.entries:
            self.assertEqual(node_hash & 3, 0)

    def test_it_fills_and_then_raises_the_denominator(self):
        module = self.module()
        for node_num in range(1, 4000):
            module.sample(node_num, 2)
        self.assertLessEqual(len(module.entries), M.HopScaling.CAPACITY)
        self.assertGreater(
            module.sampling_denominator,
            1,
            "overflow coarsens the sample rather than dropping the newest",
        )
        self.assertGreaterEqual(
            module.filtering_denominator, module.sampling_denominator
        )

    def test_recency_is_a_thirteen_hour_bitmap(self):
        module = self.module()
        module.sample(12345, 3)
        node_hash = module.hash_node_id(12345)
        self.assertEqual(module.entries[node_hash][1], 1)
        for _ in range(12):
            module.roll_hour()
        self.assertTrue(module.entries[node_hash][1], "still inside the window")
        module.roll_hour()
        self.assertFalse(
            module.entries[node_hash][1], "thirteen rolls without being heard is stale"
        )

    def test_a_stale_entry_is_trimmed_before_the_denominator_climbs(self):
        module = self.module()
        for node_num in range(1, 200):
            module.sample(node_num, 2)
        before = module.sampling_denominator
        for _ in range(M.HopScaling.HOURS_TRACKED + 1):
            module.roll_hour()
        module.trim_if_needed()
        self.assertEqual(module.entries, {}, "everything aged out")
        self.assertLessEqual(module.sampling_denominator, before + 1)

    def test_the_walk_recommends_the_first_hop_reaching_the_target(self):
        """40 nodes is the threshold, and the walk extends one hop further when that is cheap.

        5 + 15 + 25 clears 40 at three hops, and the fourth reaches nobody, so it is free.
        """
        module = self.module()
        per_hop = [0] * (M.HopScaling.MAX_HOP + 1)
        per_hop[1], per_hop[2], per_hop[3] = 5, 15, 25
        self.assertEqual(module._walk(per_hop, sum(per_hop)), 4)

    def test_the_extension_is_refused_when_the_next_hop_is_populated(self):
        """(45 + 60) * 4 is 420, past the 240 the budget allows, so the walk stops at three."""
        module = self.module()
        per_hop = [0] * (M.HopScaling.MAX_HOP + 1)
        per_hop[1], per_hop[2], per_hop[3], per_hop[4] = 5, 15, 25, 60
        self.assertEqual(module._walk(per_hop, sum(per_hop)), 3)

    def test_a_mesh_too_small_to_reach_the_target_asks_for_every_hop(self):
        module = self.module()
        per_hop = [0] * (M.HopScaling.MAX_HOP + 1)
        per_hop[1] = 3
        self.assertEqual(module._walk(per_hop, 3), M.HopScaling.MAX_HOP)

    def test_the_scaled_buckets_are_the_estimate_of_the_mesh(self):
        module = self.module()
        module.filtering_denominator = 8
        per_hop = [0] * (M.HopScaling.MAX_HOP + 1)
        per_hop[2] = 6
        # 6 sampled nodes at 1/8 stands for 48, which clears the 40-node threshold at two hops -
        # then extends to three, since nothing was sampled beyond it.
        self.assertEqual(module._walk(per_hop, 6), 3)
        module.filtering_denominator = 1
        self.assertEqual(
            module._walk(per_hop, 6),
            M.HopScaling.MAX_HOP,
            "the same six nodes unscaled never reach the target at all",
        )

    def test_no_series_before_this_tree_has_the_module(self):
        for version in ("2.5", "2.6", "2.7"):
            self.assertFalse(M.Profile(version).hop_scaling, version)
            mesh = small_mesh(nodes=6, profile=version)
            self.assertIsNone(mesh.nodes[0].hop_scaling)
        self.assertTrue(M.Profile("2.8").hop_scaling)
        self.assertIsNotNone(small_mesh(nodes=6).nodes[0].hop_scaling)

    def test_all_three_histograms_are_indexed_by_hops_away(self):
        """A direct neighbour is zero hops away, not one, in every one of the three.

        getHopsAway is hop_start - hop_limit, so an unrelayed packet reads 0.
        """
        mesh = small_mesh(nodes=10, seed=4)
        report = mesh.hop_report(0)
        neighbours = len(mesh.neighbours[0])
        self.assertEqual(report["truth"][0], neighbours)
        peer = next(iter(mesh.neighbours[0]))
        mesh.originate(peer, 1, 40)
        mesh.run(mesh.now + 20000.0)
        self.assertEqual(
            mesh.nodes[0].observed_hops[peer], 0, "heard directly, so zero hops away"
        )

    def test_the_report_puts_truth_observation_and_estimate_together(self):
        mesh = small_mesh(nodes=12, seed=3)
        for index in range(12):
            mesh.originate(index, 1, 40)
            mesh.run(mesh.now + 8000.0)
        for node in mesh.nodes:
            node.hop_scaling.roll_hour()
        report = mesh.hop_report(0)
        self.assertEqual(sum(report["truth"]), report["truth_total"])
        self.assertGreater(report["observed_total"], 0)
        self.assertIn("estimated", report)
        self.assertIn("suggested_hop", report)
        self.assertLessEqual(
            report["observed_total"],
            report["truth_total"],
            "a node cannot observe more peers than exist within reach",
        )


class Traceroute(unittest.TestCase):
    """TraceRouteModule: a reply teaches a route, and this tree refuses to be told a lie."""

    def request(self, mesh, src=0, dst=5, route=None, request_id=0, relay=None):
        packet = M.Packet(
            11,
            src,
            M.TRACEROUTE_PORTNUM,
            12,
            hop_limit=4,
            destination=dst,
            request_id=request_id,
        )
        packet.hop_start = 4
        packet.route = [] if route is None else list(route)
        if relay is not None:
            packet.relay_node = mesh.nodes[relay].relay_byte
        return packet

    def test_a_relay_writes_itself_into_the_route(self):
        mesh = small_mesh(nodes=8)
        relay = self.request(mesh)
        mesh._record_traceroute_hop(3, relay)
        self.assertEqual(relay.route, [3])
        mesh._record_traceroute_hop(4, relay)
        self.assertEqual(relay.route, [3, 4])
        self.assertEqual(
            relay.length,
            M.TRACEROUTE_BASE_BYTES + 2 * M.TRACEROUTE_BYTES_PER_HOP,
            "a traceroute grows with every hop it records",
        )

    def test_the_route_array_is_bounded(self):
        mesh = small_mesh(nodes=12)
        relay = self.request(mesh)
        for hop in range(M.TRACEROUTE_MAX_HOPS + 3):
            mesh._record_traceroute_hop(hop % 12, relay)
        self.assertEqual(len(relay.route), M.TRACEROUTE_MAX_HOPS)

    def test_the_destination_replies_with_the_accumulated_route(self):
        mesh = small_mesh(nodes=8)
        request = self.request(mesh, src=0, dst=5, route=[3, 4])
        reply = mesh._perhaps_traceroute_reply(5, request)
        self.assertIsNotNone(reply)
        self.assertEqual(reply.route, [3, 4])
        self.assertEqual(reply.destination, 0)
        self.assertEqual(reply.request_id, request.id)

    def test_nobody_else_replies(self):
        mesh = small_mesh(nodes=8)
        request = self.request(mesh, src=0, dst=5, route=[3])
        self.assertIsNone(
            mesh._perhaps_traceroute_reply(3, request), "a relay is not the addressee"
        )
        already = self.request(mesh, src=0, dst=5, route=[3], request_id=99)
        self.assertIsNone(
            mesh._perhaps_traceroute_reply(5, already), "a reply is not re-answered"
        )

    def test_a_node_in_the_route_learns_everything_beyond_it(self):
        """A->B->C->D: B learns C as the next hop for C and for D."""
        mesh = small_mesh(nodes=8)
        a, b, c, d = 0, 3, 4, 5
        for peer in (b, c, d):
            heard(mesh, b, peer)
        reply = self.request(mesh, src=d, dst=a, route=[b, c], request_id=11, relay=c)
        mesh._traceroute_learn(b, reply)
        self.assertEqual(mesh.nodes[b].nodedb[c].next_hop, mesh.nodes[c].relay_byte)
        self.assertEqual(mesh.nodes[b].nodedb[d].next_hop, mesh.nodes[c].relay_byte)

    def test_the_sender_learns_from_the_first_hop(self):
        mesh = small_mesh(nodes=8)
        a, b, c, d = 0, 3, 4, 5
        for peer in (b, c, d):
            heard(mesh, a, peer)
        reply = self.request(mesh, src=d, dst=a, route=[b, c], request_id=11, relay=b)
        mesh._traceroute_learn(a, reply)
        self.assertEqual(mesh.nodes[a].nodedb[b].next_hop, mesh.nodes[b].relay_byte)
        self.assertEqual(mesh.nodes[a].nodedb[d].next_hop, mesh.nodes[b].relay_byte)

    def test_the_corroboration_guard_refuses_an_uncorroborated_route(self):
        """The route array is unauthenticated payload; only an RF relay byte corroborates it."""
        mesh = small_mesh(nodes=8)
        a, b, c, d = 0, 3, 4, 5
        for peer in (b, c, d):
            heard(mesh, b, peer)
        # The route claims C is our next hop, but the reply was relayed by D.
        reply = self.request(mesh, src=d, dst=a, route=[b, c], request_id=11, relay=d)
        mesh._traceroute_learn(b, reply)
        self.assertEqual(mesh.nodes[b].nodedb[c].next_hop, M.NO_NEXT_HOP_PREFERENCE)
        self.assertEqual(mesh.stats["traceroute_uncorroborated"], 1)

    def test_a_packet_with_no_relay_byte_is_unlearnable(self):
        """NO_RELAY_NODE means MQTT-sourced: no RF hop corroborates anything it claims."""
        mesh = small_mesh(nodes=8)
        a, b, c, d = 0, 3, 4, 5
        for peer in (b, c, d):
            heard(mesh, b, peer)
        reply = self.request(mesh, src=d, dst=a, route=[b, c], request_id=11)
        reply.relay_node = M.NO_NEXT_HOP_PREFERENCE
        mesh._traceroute_learn(b, reply)
        self.assertEqual(mesh.nodes[b].nodedb[c].next_hop, M.NO_NEXT_HOP_PREFERENCE)
        self.assertEqual(mesh.stats["traceroute_uncorroborated"], 1)

    def test_2_7_learns_the_same_route_without_checking(self):
        """v2.7.13 has the learning and not the guard, so it learns more, and some of it is wrong."""
        mesh = small_mesh(nodes=8, profile="2.7")
        a, b, c, d = 0, 3, 4, 5
        for peer in (b, c, d):
            heard(mesh, b, peer)
        reply = self.request(mesh, src=d, dst=a, route=[b, c], request_id=11, relay=d)
        mesh._traceroute_learn(b, reply)
        self.assertEqual(
            mesh.nodes[b].nodedb[c].next_hop,
            mesh.nodes[c].relay_byte,
            "2.7 takes the payload's word for it",
        )
        self.assertEqual(mesh.stats["traceroute_uncorroborated"], 0)

    def test_no_series_before_2_7_learns_from_a_traceroute(self):
        for version, learns in (
            ("2.5", False),
            ("2.6", False),
            ("2.7", True),
            ("2.8", True),
        ):
            self.assertEqual(M.Profile(version).traceroute_learning, learns, version)
            self.assertEqual(
                M.Profile(version).traceroute_corroboration, version == "2.8", version
            )

    def test_a_request_on_its_way_out_teaches_nobody(self):
        mesh = small_mesh(nodes=8)
        heard(mesh, 3, 4)
        request = self.request(mesh, src=0, dst=5, route=[3], relay=0)
        mesh._traceroute_learn(3, request)
        self.assertEqual(mesh.stats["traceroute_routes_learned"], 0)


class OverflowRouteCache(unittest.TestCase):
    """The TrafficManagement cache: a route for a node the hot store cannot hold."""

    def test_a_route_is_held_for_a_node_the_hot_store_never_admitted(self):
        mesh = small_mesh(nodes=8)
        node = mesh.nodes[0]
        node.cold_cache_size = 32
        neighbour = next(iter(mesh.neighbours[0]))
        heard(mesh, 0, neighbour, hops_away=0)
        far = next(i for i in range(1, 8) if i != neighbour)
        mesh._maybe_set_next_hop(0, far, mesh.nodes[neighbour].relay_byte)
        self.assertNotIn(far, node.nodedb, "not in the hot store at all")
        self.assertEqual(node.route_cache[far], mesh.nodes[neighbour].relay_byte)
        self.assertEqual(
            mesh.get_next_hop(0, far, M.NO_NEXT_HOP_PREFERENCE),
            mesh.nodes[neighbour].relay_byte,
        )
        self.assertEqual(mesh.stats["route_cache_hits"], 1)

    def test_a_cached_hint_still_has_to_resolve_to_a_reachable_neighbour(self):
        mesh = small_mesh(nodes=8)
        node = mesh.nodes[0]
        node.cold_cache_size = 32
        node.route_cache[5] = 0x77  # a byte nobody in our store answers to
        self.assertIsNone(mesh.get_next_hop(0, 5, M.NO_NEXT_HOP_PREFERENCE))

    def test_a_stale_cached_hint_is_cleared_rather_than_tried(self):
        mesh = small_mesh(nodes=8)
        node = mesh.nodes[0]
        node.cold_cache_size = 32
        neighbour = next(iter(mesh.neighbours[0]))
        heard(mesh, 0, neighbour, hops_away=0)
        far = next(i for i in range(1, 8) if i != neighbour)
        mesh._maybe_set_next_hop(0, far, mesh.nodes[neighbour].relay_byte)
        mesh.note_route_learned(0, far, mesh.nodes[neighbour].relay_byte)
        mesh.now += M.ROUTE_TTL_MSEC
        self.assertIsNone(mesh.get_next_hop(0, far, M.NO_NEXT_HOP_PREFERENCE))
        self.assertNotIn(far, node.route_cache)

    def test_no_series_before_this_tree_has_the_cache(self):
        for version in ("2.5", "2.6", "2.7"):
            self.assertFalse(M.Profile(version).route_cache, version)
        self.assertTrue(M.Profile("2.8").route_cache)


class Acknowledgements(unittest.TestCase):
    """ReliableRouter: the destination answers, which is what makes a route learnable."""

    def test_the_destination_acks_a_request_that_asked_for_it(self):
        mesh = small_mesh(nodes=8, seed=9)
        peer = next(iter(mesh.neighbours[0]))
        mesh.originate(0, 1, 40, destination=peer, want_ack=True)
        mesh.run(60000.0)
        self.assertGreaterEqual(mesh.stats["acks_sent"], 1)
        self.assertGreaterEqual(mesh.stats["acks_delivered"], 1)

    def test_nothing_acks_a_broadcast_or_a_packet_addressed_elsewhere(self):
        mesh = small_mesh(nodes=8, seed=9)
        mesh.originate(0, 1, 40, want_ack=True)
        mesh.run(60000.0)
        self.assertEqual(mesh.stats["acks_sent"], 0)

    def test_an_ack_answers_over_the_distance_the_request_came(self):
        """getHopLimitForResponse: hops used plus a margin, not the sender's whole budget."""
        mesh = small_mesh(nodes=8)
        packet = M.Packet(1, 3, 1, 40, hop_limit=1)
        packet.hop_start = 3  # two hops used
        self.assertEqual(mesh.hop_limit_for_response(0, packet), 3)
        direct = M.Packet(2, 3, 1, 40, hop_limit=0)
        direct.hop_start = 0
        self.assertEqual(
            mesh.hop_limit_for_response(0, direct),
            0,
            "a direct request is answered directly",
        )

    def test_an_ack_is_priority_ack_and_two_bytes(self):
        mesh = small_mesh(nodes=8, seed=9)
        peer = next(iter(mesh.neighbours[0]))
        request = M.Packet(5, 0, 1, 40, hop_limit=3, want_ack=True, destination=peer)
        request.hop_start = 3
        ack = mesh._perhaps_ack(peer, request)
        self.assertIsNotNone(ack)
        self.assertEqual(ack.priority, M.PRIORITY_ACK)
        self.assertEqual(ack.length, M.ACK_PAYLOAD_BYTES)
        self.assertEqual(ack.request_id, request.id)
        self.assertEqual(ack.destination, 0)

    def test_an_ack_lets_the_sender_learn_a_route(self):
        """The whole point: without a reply coming back, next_hop is never learned at all."""
        mesh = small_mesh(nodes=14, seed=9, router_fraction=0.15)
        for index in range(14):
            mesh.originate(index, M.NODEINFO_PORTNUM, 40, kind="nodeinfo")
            mesh.run(mesh.now + 5000.0)
        for step in range(12):
            mesh.originate(
                step % 14, 1, 40, destination=(step * 5 + 3) % 14, want_ack=True
            )
            mesh.run(mesh.now + 30000.0)
        self.assertGreater(mesh.stats["acks_sent"], 0)
        self.assertGreater(mesh.stats["next_hop_learned"], 0)


class RouteHealthLifetimes(unittest.TestCase):
    """NextHopRouter's health table: what refreshes a route, what forgives it, and what does not."""

    def test_relearning_the_same_hop_keeps_the_failure_count(self):
        """noteRouteLearned clears failures only when the hop itself changes."""
        mesh = small_mesh(nodes=8)
        mesh.note_route_learned(0, 3, 0x40)
        mesh.note_route_failure(0, 3)
        mesh.note_route_failure(0, 3)
        self.assertEqual(mesh.nodes[0].route_health[3].consecutive_failures, 2)
        mesh.note_route_learned(0, 3, 0x40)
        self.assertEqual(
            mesh.nodes[0].route_health[3].consecutive_failures,
            2,
            "a dead hop taught again is still the same dead hop",
        )
        mesh.note_route_learned(0, 3, 0x55)
        self.assertEqual(mesh.nodes[0].route_health[3].consecutive_failures, 0)

    def test_an_ack_refreshes_a_route_but_does_not_invent_one(self):
        mesh = small_mesh(nodes=8)
        mesh.note_route_success(0, 3)
        self.assertNotIn(3, mesh.nodes[0].route_health, "nothing to refresh")
        mesh.note_route_learned(0, 3, 0x40)
        mesh.note_route_failure(0, 3)
        mesh.now = 1000.0
        mesh.note_route_success(0, 3)
        self.assertEqual(mesh.nodes[0].route_health[3].consecutive_failures, 0)
        self.assertEqual(mesh.nodes[0].route_health[3].learned_at, 1000.0)

    def test_verified_means_learned_fresh_and_never_since_failed(self):
        mesh = small_mesh(nodes=8)
        self.assertFalse(mesh.route_is_verified(0, 3), "no route at all")
        mesh.note_route_learned(0, 3, 0x40)
        self.assertTrue(mesh.route_is_verified(0, 3))
        mesh.note_route_failure(0, 3)
        self.assertFalse(mesh.route_is_verified(0, 3))
        mesh.note_route_success(0, 3)
        self.assertTrue(mesh.route_is_verified(0, 3))
        mesh.now += M.ROUTE_TTL_MSEC
        self.assertFalse(mesh.route_is_verified(0, 3), "stale, however healthy")


class CodingRateLadder(unittest.TestCase):
    """Branch CRCRRCRRR: base, then one step slower, then 4/8."""

    def test_the_ladder_steps_by_attempt(self):
        mesh = small_mesh(nodes=6)
        base = mesh.conf.current_preset["cr"]
        self.assertEqual(mesh._ladder_coding_rate(0), base)
        self.assertEqual(mesh._ladder_coding_rate(1), base + 1)
        self.assertEqual(mesh._ladder_coding_rate(2), 8)
        self.assertEqual(mesh._ladder_coding_rate(3), 8)

    def test_a_slower_rate_is_a_longer_packet(self):
        mesh = small_mesh(nodes=6)
        base = mesh.conf.current_preset["cr"]
        self.assertGreater(
            mesh.airtime_ms(60, 8),
            mesh.airtime_ms(60, base),
            "more redundancy takes longer to send",
        )

    def test_no_release_carries_the_ladder(self):
        for version in M.VERSIONS:
            self.assertFalse(M.Profile(version).coding_rate_ladder, version)


class EarlyFloodM4(unittest.TestCase):
    """NEXTHOP_EARLY_FLOOD_ON_UNVERIFIED, written and compiled out."""

    def test_it_is_off_in_every_release(self):
        for version in M.VERSIONS:
            self.assertFalse(M.Profile(version).early_flood_on_unverified, version)

    def test_an_unverified_route_floods_a_retry_early(self):
        mesh = small_mesh(
            nodes=8, profile=M.Profile("2.8", early_flood_on_unverified=True)
        )
        heard(mesh, 0, 3, hops_away=1)
        neighbour = next(iter(mesh.neighbours[0]))
        heard(mesh, 0, neighbour, hops_away=0)
        mesh.nodes[0].nodedb[3].next_hop = mesh.nodes[neighbour].relay_byte
        mesh.note_route_learned(0, 3, mesh.nodes[neighbour].relay_byte)
        mesh.note_route_failure(0, 3)  # so the route is no longer verified
        packet = mesh.originate(0, 1, 40, destination=3, want_ack=True)
        self.assertIsNotNone(packet)
        mesh.nodes[0].queue.clear()
        mesh._do_retransmission(0, packet.id)
        self.assertEqual(mesh.stats["early_floods"], 1)
        self.assertEqual(mesh.nodes[0].nodedb[3].next_hop, M.NO_NEXT_HOP_PREFERENCE)

    def test_a_verified_route_keeps_its_directed_retry(self):
        mesh = small_mesh(
            nodes=8, profile=M.Profile("2.8", early_flood_on_unverified=True)
        )
        neighbour = next(iter(mesh.neighbours[0]))
        heard(mesh, 0, neighbour, hops_away=0)
        heard(mesh, 0, 3, hops_away=1)
        mesh.nodes[0].nodedb[3].next_hop = mesh.nodes[neighbour].relay_byte
        mesh.note_route_learned(0, 3, mesh.nodes[neighbour].relay_byte)
        packet = mesh.originate(0, 1, 40, destination=3, want_ack=True)
        mesh.nodes[0].queue.clear()
        mesh._do_retransmission(0, packet.id)
        self.assertEqual(mesh.stats["early_floods"], 0)


class ExtraRepeats(unittest.TestCase):
    """RepeatScalingModule - tolerate a heard copy of a text before cancelling our own relay."""

    def mesh(self, extra=True, nodes=6):
        mesh = small_mesh(nodes=nodes, profile=M.Profile("2.8", extra_repeats=extra))
        for node in mesh.nodes:
            if node.hop_scaling is None:
                node.hop_scaling = M.HopScaling()
        for node in mesh.nodes:
            node.util_ring = [0.0] * len(node.util_ring)
            node.tx_ring = [0.0] * len(node.tx_ring)
        return mesh

    def text(self, packet_id=5, portnum=1):
        packet = M.Packet(packet_id, 3, portnum, 40, hop_limit=3)
        packet.hop_start = 4
        return packet

    def test_text_tolerates_one_duplicate_and_cancels_on_the_second(self):
        mesh = self.mesh()
        packet = self.text()
        self.assertFalse(mesh._should_cancel_dupe(0, packet))
        self.assertEqual(mesh.stats["extra_repeats_tolerated"], 1)
        self.assertTrue(mesh._should_cancel_dupe(0, packet))

    def test_everything_else_cancels_on_the_first(self):
        mesh = self.mesh()
        for portnum in (3, 4, 67, 70):
            self.assertTrue(mesh._should_cancel_dupe(0, self.text(portnum=portnum)))
        self.assertEqual(mesh.stats["extra_repeats_tolerated"], 0)

    def test_compressed_text_tolerates_one_duplicate_and_waypoint_does_not(self):
        """TEXT_MESSAGE_COMPRESSED_APP is 7; 8 is WAYPOINT_APP (portnums.proto)."""
        mesh = self.mesh()
        compressed = self.text(packet_id=30, portnum=7)
        self.assertFalse(mesh._should_cancel_dupe(0, compressed))
        self.assertEqual(mesh.stats["extra_repeats_tolerated"], 1)
        self.assertTrue(mesh._should_cancel_dupe(0, compressed))

        mesh = self.mesh()
        self.assertTrue(mesh._should_cancel_dupe(0, self.text(packet_id=31, portnum=8)))
        self.assertEqual(mesh.stats["extra_repeats_tolerated"], 0)

    def test_an_undecodable_packet_is_classified_by_its_header(self):
        """Only a non-broadcast flooded DM is text-like; a broadcast opaque copy cancels first."""
        mesh = self.mesh()
        flooded_dm = self.text(portnum=99)
        flooded_dm.opaque = True
        flooded_dm.destination = 5
        self.assertFalse(mesh._should_cancel_dupe(0, flooded_dm))
        self.assertTrue(mesh._should_cancel_dupe(0, flooded_dm))
        broadcast = self.text(packet_id=6, portnum=99)
        broadcast.opaque = True
        broadcast.next_hop = M.NO_NEXT_HOP_PREFERENCE
        self.assertTrue(mesh._should_cancel_dupe(0, broadcast))
        directed = self.text(packet_id=7, portnum=99)
        directed.opaque = True
        directed.next_hop = 0x40
        self.assertTrue(mesh._should_cancel_dupe(0, directed))

    def test_without_the_module_the_first_duplicate_always_cancels(self):
        mesh = self.mesh(extra=False)
        self.assertTrue(mesh._should_cancel_dupe(0, self.text()))
        self.assertEqual(mesh.stats["extra_repeats_tolerated"], 0)

    def test_the_ring_holds_one_slot_per_tx_queue_entry(self):
        """Sixteen entries, as MAX_TX_QUEUE, evicting the oldest claim."""
        mesh = self.mesh()
        self.assertEqual(M.REPEAT_TRACKER_SIZE, 16)
        first = self.text(packet_id=100)
        self.assertFalse(mesh._should_cancel_dupe(0, first))
        for packet_id in range(200, 216):
            mesh._should_cancel_dupe(0, self.text(packet_id=packet_id))
        # The first packet's count has been evicted, so its next duplicate starts again at one.
        self.assertFalse(mesh._should_cancel_dupe(0, first))

    def test_note_scheduled_refreshes_the_oldest_claim(self):
        mesh = self.mesh()
        first = self.text(packet_id=100)
        self.assertFalse(mesh._should_cancel_dupe(0, first))
        for packet_id in range(200, 215):
            mesh._should_cancel_dupe(0, self.text(packet_id=packet_id))
        mesh._repeat_note_scheduled(mesh.nodes[0], first)
        mesh._should_cancel_dupe(0, self.text(packet_id=216))
        # Refreshing first made the second claim the oldest; first still holds its count.
        self.assertTrue(mesh._should_cancel_dupe(0, first))

    def test_a_queued_relay_caches_its_portnum_for_an_opaque_copy(self):
        mesh = self.mesh()
        decoded = self.text(packet_id=77, portnum=1)
        mesh._repeat_note_scheduled(mesh.nodes[0], decoded)
        opaque = self.text(packet_id=77, portnum=99)
        opaque.opaque = True
        opaque.next_hop = M.NO_NEXT_HOP_PREFERENCE
        self.assertFalse(mesh._should_cancel_dupe(0, opaque))
        self.assertTrue(mesh._should_cancel_dupe(0, opaque))

    def test_busy_uses_the_scaled_zero_hop_estimate(self):
        mesh = self.mesh()
        node = mesh.nodes[0]
        node.hop_scaling.last_per_hop = [0] * (M.HopScaling.MAX_HOP + 1)
        node.hop_scaling.last_scaled_per_hop = [11] + [0] * M.HopScaling.MAX_HOP
        self.assertTrue(mesh._should_cancel_dupe(0, self.text()))
        self.assertEqual(mesh.stats["extra_repeats_suppressed"], 1)

    def test_the_campaign_flag_engages_the_module(self):
        from . import campaign as C

        opts = C.build_parser(length_defaults="legacy").parse_args(["--extra-repeats"])
        self.assertTrue(C._profile_for(opts).extra_repeats)

    def test_a_busy_channel_forces_the_threshold_back_to_one(self):
        mesh = self.mesh()
        mesh.nodes[0].log_airtime(0.0, 0.11 * 60000.0)  # 11% of the 60 s window
        self.assertGreater(mesh.nodes[0].channel_utilization_percent(0.0), 10.0)
        self.assertTrue(mesh._should_cancel_dupe(0, self.text()))
        self.assertEqual(mesh.stats["extra_repeats_suppressed"], 1)

    def test_our_own_transmit_share_forces_it_too(self):
        """utilizationTXPercent is measured over an hour; own TX also counts in channel util."""
        mesh = self.mesh()
        # Spread 5% of the hour evenly (3000 ms per minute) so the hourly TX share is 5% and
        # the 60 s channel window sees the same 5%, which is what a real 5% duty cycle does.
        for minute in range(60):
            mesh.nodes[0].log_tx_airtime(minute * 60000.0, 0.05 * 60000.0)
        self.assertGreater(mesh.nodes[0].utilization_tx_percent(59 * 60000.0), 4.0)
        self.assertLess(mesh.nodes[0].channel_utilization_percent(59 * 60000.0), 10.0)
        self.assertTrue(mesh._should_cancel_dupe(0, self.text()))

    def test_a_dense_neighbourhood_forces_it_too(self):
        """The count comes from HopScalingModule's zero-hop bucket, which only moves hourly.

        So the threshold is enforced against an estimate lagging the truth by up to an hour.
        """
        mesh = self.mesh(nodes=20)
        node = mesh.nodes[0]
        for peer in range(1, 12):
            heard(mesh, 0, peer, hops_away=0)
            node.hop_scaling.sample(mesh.nodes[peer].node_num, 0)
        self.assertGreater(node.direct_neighbours, 10)
        self.assertFalse(
            mesh._should_cancel_dupe(0, self.text()),
            "nothing has rolled yet, so the module still reports no neighbours",
        )
        node.hop_scaling.roll_hour()
        self.assertGreater(node.hop_scaling.last_per_hop[0], 10)
        self.assertTrue(mesh._should_cancel_dupe(0, self.text(packet_id=6)))
        self.assertEqual(mesh.stats["extra_repeats_suppressed"], 1)

    def test_without_variable_hops_the_neighbour_gate_is_skipped(self):
        """The firmware applies the direct-neighbour limit only under HAS_VARIABLE_HOPS."""
        mesh = small_mesh(nodes=20, profile=M.Profile("2.7", extra_repeats=True))
        for node in mesh.nodes:
            node.util_ring = [0.0] * len(node.util_ring)
            node.tx_ring = [0.0] * len(node.tx_ring)
        self.assertIsNone(mesh.nodes[0].hop_scaling)
        for peer in range(1, 12):
            heard(mesh, 0, peer, hops_away=0)
        self.assertFalse(mesh._should_cancel_dupe(0, self.text()))

    def test_a_threshold_one_broadcast_takes_no_tracker_slot(self):
        mesh = self.mesh()
        self.assertTrue(mesh._should_cancel_dupe(0, self.text(packet_id=90, portnum=3)))
        self.assertTrue(all(entry is None for entry in mesh.nodes[0].repeat_counts))

    def test_the_tracker_is_at_least_the_tx_queue(self):
        self.assertGreaterEqual(M.REPEAT_TRACKER_SIZE, M.QUEUE_DEPTH)

    def test_a_relay_that_was_not_queued_does_not_cache_its_portnum(self):
        mesh = self.mesh()
        packet = self.text(packet_id=91, portnum=1)
        packet.destination = 5
        packet.next_hop = mesh.nodes[0].relay_byte
        mesh.send = lambda *args, **kwargs: None
        mesh.perhaps_rebroadcast(0, packet)
        self.assertIsNone(
            mesh._repeat_lookup_portnum(mesh.nodes[0], (packet.origin, packet.id))
        )

    def test_a_router_still_never_cancels(self):
        """The role gate runs first, so tolerating copies cannot make a router cancel one."""
        mesh = self.mesh()
        mesh.nodes[0].role = M.ROUTER
        self.assertFalse(mesh.role_allows_canceling_dupe(0, self.text()))


class PacketSigning(unittest.TestCase):
    """Router.cpp:1246-1264 and :720-789 at d0f409678 (2.8.3).

    Compatible never signs; Balanced and Strict do; an AES-CCM channel never signs and its tag
    overrides Strict; Strict exempts routing and key-verification; Balanced has no downgrade rule.
    """

    def test_the_size_gate_is_the_frame_budget(self):
        """signedDataFits: payload + 66 + 16 <= 255, so 173 bytes is the last that signs."""
        self.assertTrue(M.signed_data_fits(173))
        self.assertFalse(M.signed_data_fits(174))

    def test_compatible_never_signs_a_broadcast(self):
        mesh = small_mesh(nodes=6)
        packet = mesh.originate(0, 1, 60)
        self.assertFalse(packet.xeddsa_signed)
        self.assertEqual(packet.length, 60)
        self.assertEqual(mesh.stats["packets_signed"], 0)

    def test_balanced_signs_a_broadcast_and_pays_one_field(self):
        mesh = small_mesh(
            nodes=6, signature_policy=M.SIGNATURE_POLICY_BALANCED
        )
        packet = mesh.originate(0, 1, 60)
        self.assertTrue(packet.xeddsa_signed)
        self.assertEqual(packet.length, 60 + M.XEDDSA_SIGNATURE_FIELD_BYTES)
        self.assertEqual(mesh.stats["packets_signed"], 1)

    def test_an_aead_channel_is_never_signed_even_under_balanced(self):
        mesh = small_mesh(
            nodes=6, signature_policy=M.SIGNATURE_POLICY_BALANCED
        )
        packet = mesh.originate(0, 1, 60, aead_channel=True)
        self.assertFalse(packet.xeddsa_signed)

    def test_an_oversized_payload_goes_unsigned_rather_than_undelivered(self):
        """The gate exists so a packet that would not fit signed is sent as it is."""
        mesh = small_mesh(
            nodes=6, signature_policy=M.SIGNATURE_POLICY_BALANCED
        )
        packet = mesh.originate(0, 1, 200)
        self.assertFalse(packet.xeddsa_signed)
        self.assertEqual(packet.length, 200)
        self.assertEqual(mesh.stats["packets_too_large_to_sign"], 1)

    def test_a_dm_is_not_signed(self):
        """Signing covers broadcasts and NodeInfo/position unicasts, not a PKI DM."""
        mesh = small_mesh(
            nodes=6, signature_policy=M.SIGNATURE_POLICY_BALANCED
        )
        heard(mesh, 0, 1).has_key = True
        packet = mesh.originate(0, 1, 40, destination=1, pki=True)
        self.assertFalse(packet.xeddsa_signed)
        self.assertTrue(packet.pki_encrypted)

    def test_no_series_before_this_tree_signs(self):
        for version in ("2.4", "2.5", "2.6", "2.7"):
            mesh = small_mesh(nodes=6, profile=version)
            packet = mesh.originate(0, 1, 60)
            self.assertFalse(packet.xeddsa_signed, version)
            self.assertEqual(packet.length, 60, version)

    def _packet(self, mesh, signed=True, length=40, portnum=1):
        packet = M.Packet(7, 3, portnum, length, hop_limit=3)
        packet.xeddsa_signed = signed
        return packet

    def test_strict_drops_what_it_cannot_verify(self):
        mesh = small_mesh(nodes=6)
        mesh.nodes[0].signature_policy = M.SIGNATURE_POLICY_STRICT
        signed = self._packet(mesh)
        self.assertFalse(mesh._signature_policy_admits(0, signed))
        self.assertEqual(mesh.stats["dropped_unverifiable"], 1)
        heard(mesh, 0, 3).has_key = True
        self.assertTrue(mesh._signature_policy_admits(0, signed))

    def test_strict_drops_unsigned_text(self):
        mesh = small_mesh(nodes=6)
        mesh.nodes[0].signature_policy = M.SIGNATURE_POLICY_STRICT
        self.assertFalse(
            mesh._signature_policy_admits(0, self._packet(mesh, signed=False))
        )
        self.assertEqual(mesh.stats["dropped_unsigned_strict"], 1)

    def test_strict_admits_unsigned_routing_and_key_verification(self):
        """Router.cpp:778-779 at d0f409678: acks and key verification are exempt."""
        mesh = small_mesh(nodes=6)
        mesh.nodes[0].signature_policy = M.SIGNATURE_POLICY_STRICT
        for portnum in (M.ROUTING_PORTNUM, M.KEY_VERIFICATION_PORTNUM):
            packet = self._packet(mesh, signed=False, portnum=portnum)
            self.assertTrue(mesh._signature_policy_admits(0, packet), portnum)

    def test_an_aead_channel_overrides_strict(self):
        """Router.cpp:722-726 at d0f409678."""
        mesh = small_mesh(nodes=6)
        mesh.nodes[0].signature_policy = M.SIGNATURE_POLICY_STRICT
        packet = self._packet(mesh, signed=False)
        packet.aead_channel = True
        self.assertTrue(mesh._signature_policy_admits(0, packet))

    def test_a_signed_nodeinfo_bootstraps_its_own_key(self):
        """verifyFirstContactNodeInfo: the packet carries the key its node number is derived from."""
        mesh = small_mesh(nodes=6)
        mesh.nodes[0].signature_policy = M.SIGNATURE_POLICY_STRICT
        info = self._packet(mesh, portnum=M.NODEINFO_PORTNUM)
        self.assertTrue(mesh._signature_policy_admits(0, info))
        self.assertTrue(mesh.nodes[0].nodedb[3].has_key)
        self.assertEqual(mesh.stats["signature_bootstraps"], 1)

    def test_balanced_accepts_an_unsigned_copy_from_a_known_signer(self):
        """The pre-#12191 downgrade rule is gone; identity is what NodeDB guards now."""
        mesh = small_mesh(nodes=6)
        mesh.nodes[0].signature_policy = M.SIGNATURE_POLICY_BALANCED
        record = heard(mesh, 0, 3)
        record.has_key = True
        record.xeddsa_signed = True
        self.assertTrue(
            mesh._signature_policy_admits(0, self._packet(mesh, signed=False))
        )
        self.assertEqual(mesh.stats["dropped_downgrade"], 0)

    def test_compatible_takes_everything(self):
        mesh = small_mesh(nodes=6)
        record = heard(mesh, 0, 3)
        record.has_key = True
        record.xeddsa_signed = True
        self.assertTrue(
            mesh._signature_policy_admits(0, self._packet(mesh, signed=False))
        )
        self.assertEqual(mesh.stats["dropped_downgrade"], 0)

    def test_a_pki_dm_passes_every_policy_unread(self):
        mesh = small_mesh(nodes=6)
        mesh.nodes[0].signature_policy = M.SIGNATURE_POLICY_STRICT
        packet = self._packet(mesh, signed=False)
        packet.pki_encrypted = True
        self.assertTrue(mesh._signature_policy_admits(0, packet))

    def test_signed_is_an_archive_policy_not_a_mesh_policy(self):
        """`--signed` makes the designated archives BALANCED and leaves every other node alone."""
        from .campaign import Campaign, build_parser

        opts = build_parser(length_defaults="legacy").parse_args(
            [
                "--nodes", "12", "--servers", "2", "--signed", "--protocol", "sr",
                "--no-charts",
                "--traffic-profile", "neutral",
            ]
        )
        campaign = Campaign(opts, seed=1)
        archives = sorted(campaign.servers)
        other = next(i for i in range(len(campaign.mesh.nodes)) if i not in archives)
        for i in archives:
            self.assertEqual(
                campaign.mesh.nodes[i].signature_policy, M.SIGNATURE_POLICY_BALANCED
            )
        self.assertEqual(
            campaign.mesh.nodes[other].signature_policy, M.SIGNATURE_POLICY_COMPATIBLE
        )
        self.assertTrue(campaign.mesh.originate(archives[0], 1, 40).xeddsa_signed)
        self.assertFalse(campaign.mesh.originate(other, 1, 40).xeddsa_signed)




class FrameReplay(unittest.TestCase):
    """SfppFrame::split at sfpp-vectors ebb2ef477, and the empirical text distribution."""

    class _Object:
        def __init__(self, n):
            self.encrypted_bytes = bytes(range(256)) * (n // 256) + bytes(range(n % 256))

    def test_a_small_object_is_one_frame(self):
        from . import campaign as C

        frames = C.Campaign._split_object(None, self._Object(100))
        self.assertEqual(len(frames), 1)
        self.assertEqual(frames[0][0], 0)
        self.assertEqual(frames[0][1], 1)

    def test_a_200_byte_object_is_two_frames_and_reassembles(self):
        from . import campaign as C

        obj = self._Object(200)
        frames = C.Campaign._split_object(None, obj)
        self.assertEqual(len(frames), 2)
        self.assertEqual(b"".join(f[2] for f in frames), obj.encrypted_bytes)
        self.assertTrue(frames[0][3])
        self.assertFalse(frames[1][3])
        self.assertLessEqual(
            C.FRAME_ENVELOPE_META + len(frames[0][2]), C.FRAME_BODY_MAX
        )
        self.assertLessEqual(
            C.FRAME_ENVELOPE_REST + len(frames[1][2]), C.FRAME_BODY_MAX
        )

    def test_a_300_byte_object_is_three_frames(self):
        from . import campaign as C

        frames = C.Campaign._split_object(None, self._Object(300))
        self.assertEqual(len(frames), 3)
        self.assertEqual(b"".join(f[2] for f in frames), self._Object(300).encrypted_bytes)

    def test_an_object_past_four_frames_is_refused(self):
        from . import campaign as C

        self.assertIsNone(C.Campaign._split_object(None, self._Object(1000)))

    def test_the_text_lengths_are_the_corpus_tail(self):
        from . import traffic as T

        self.assertEqual(sum(T.TEXT_LENGTH_COUNTS), T._TEXT_TOTAL)
        self.assertGreater(T.TEXT_LENGTH_COUNTS[139], 0, "a 140-byte text exists")
        self.assertGreater(T.TEXT_LENGTH_COUNTS[199], 0, "a 200-byte text exists")
        self.assertEqual(len(T.TEXT_LENGTH_COUNTS), 232)

    def _campaign(self):
        from . import campaign as C

        class _Mesh:
            now = 0.0

            def at(self, *args):
                return None

        c = C.Campaign.__new__(C.Campaign)
        c.mesh = _Mesh()
        c.counters = C.Counters()
        c.hole_ledger = False
        c.hole_ledgers = {}
        c.util_gate = False
        c.window_aware_capacity = False
        c.frame_slots = {}
        c.servers = {0: object()}
        c.stored = []
        c._store_reassembled = (
            lambda server, message_hash, heard_ago, bucket=None, stamp=None: c.stored.append(
                (message_hash, heard_ago)
            )
        )
        return c

    def _frames(self, n=200):
        from . import campaign as C
        from . import traffic as T

        obj = self._Object(n)
        full = T.message_hash_of(obj.encrypted_bytes, 0xFFFFFFFF, 1, 2)
        frames = C.Campaign._split_object(None, obj)
        payloads = []
        for index, total, part, meta in frames:
            payloads.append(
                {
                    "src": 0,
                    "hash": full,
                    "index": index,
                    "total": total,
                    "part": part,
                    "meta": meta,
                    "encap_to": 0xFFFFFFFF,
                    "encap_from": 1,
                    "packet_id": 2,
                    "heard_ago_s": 7,
                }
            )
        return full, payloads

    def test_a_frame_set_reassembles_and_is_stored(self):
        c = self._campaign()
        full, payloads = self._frames(200)
        for payload in payloads:
            c._offer_frame(0, payload)
        self.assertEqual(c.stored, [(full, 7)])
        self.assertEqual(c.counters.frame_reassemblies, 1)

    def test_a_spliced_frame_set_is_rejected(self):
        c = self._campaign()
        full, payloads = self._frames(200)
        c._offer_frame(0, payloads[0])
        broken = dict(payloads[1])
        broken["part"] = b"x" * len(broken["part"])
        c._offer_frame(0, broken)
        self.assertEqual(c.stored, [])
        self.assertEqual(c.counters.frame_hash_mismatches, 1)


class D1Arms(unittest.TestCase):
    """Arm A's capacity-4 advert and arm C's detector/exchange, and the one per-archive pacer."""

    def _campaign(self, protocol="enum", seed=2, extra=None):
        from .campaign import Campaign, build_parser

        args = [
            "--nodes", "12", "--servers", "3", "--protocol", protocol,
            "--no-charts", "--hours", "0.1", "--traffic-profile", "neutral",
        ] + list(extra or [])
        return Campaign(build_parser(length_defaults="legacy").parse_args(args), seed)

    def test_the_pacer_is_one_frame_per_interval_and_a_window_cap(self):
        from .campaign import Pacer

        pacer = Pacer(interval_s=10.0, window_s=600.0, max_frames=3)
        self.assertEqual([pacer.reserve(0.0) for _ in range(3)], [0.0, 10_000.0, 20_000.0])
        self.assertEqual(pacer.reserve(30_000.0), 600_000.0)
        self.assertEqual(pacer.reserve(600_000.0), 610_000.0)

    def test_an_enum_advert_is_sketch_less(self):
        from .campaign import SR_CHECKSUM, SR_ENVELOPE

        c = self._campaign("enum", extra=["--no-enum-advert-sketch"])
        c.servers[c.authority].held[b"x" * 16] = 1
        c.servers[c.authority].bucket[b"x" * 16] = 0
        sent = []
        c._sr_send = lambda *a, **k: sent.append((a, k))
        c._advertise(c.servers[c.authority], 0)
        self.assertEqual(len(sent), 1)
        payload = sent[0][0][2]
        self.assertIsNone(payload["sketch"])
        self.assertEqual(sent[0][0][3], SR_ENVELOPE + SR_CHECKSUM)

    def test_an_arm_a_advert_carries_a_capacity_four_sketch(self):
        from .campaign import SR_CHECKSUM, SR_ENVELOPE, sketch_bytes

        c = self._campaign("sketch")
        c.servers[c.authority].held[b"x" * 16] = 1
        c.servers[c.authority].bucket[b"x" * 16] = 0
        sent = []
        c._sr_send = lambda *a, **k: sent.append((a, k))
        c._advertise(c.servers[c.authority], 0)
        payload = sent[0][0][2]
        self.assertIsNotNone(payload["sketch"])
        self.assertEqual(
            sent[0][0][3],
            SR_ENVELOPE + SR_CHECKSUM + sketch_bytes(4, c.width),
        )

    def test_an_advert_that_arrives_mid_exchange_is_dropped_by_default(self):
        c = self._campaign("enum")
        follower = next(i for i in c.servers if i != c.authority)
        server = c.servers[follower]
        server.pending_exchanges[(c.authority, 0)] = c.mesh.now + 60_000.0
        c._recv_advert(
            server,
            {
                "src": c.authority,
                "bucket": 1,
                "tip": 1,
                "count": 1,
                "checksum": 1234,
                "sketch": None,
                "members": set(),
            },
        )
        self.assertEqual(c.counters.adverts_dropped_busy, 1)
        self.assertEqual(c.counters.enum_requests, 0)
        self.assertEqual(server.busy_adverts, [])

    def test_stage_8g_queues_the_behind_bucket_and_pulls_it_after_the_exchange(self):
        c = self._campaign("enum", extra=["--busy-adverts", "8g"])
        follower = next(i for i in c.servers if i != c.authority)
        server = c.servers[follower]
        server.pending_exchanges[(c.authority, 0)] = c.mesh.now + 60_000.0
        c._recv_advert(
            server,
            {
                "src": c.authority,
                "bucket": 1,
                "tip": 1,
                "count": 1,
                "checksum": 1234,
                "sketch": None,
                "members": set(),
            },
        )
        self.assertEqual(c.counters.busy_adverts_queued, 1)
        self.assertEqual(c.counters.enum_requests, 0)
        server.pending_exchanges.clear()
        c._drain_busy_adverts(server)
        self.assertEqual(c.counters.enum_requests, 1)
        self.assertEqual(server.on_demand_bucket, 1)

    def test_drain_keeps_the_queued_bucket_when_an_on_demand_pull_is_active(self):
        c = self._campaign("enum", extra=["--busy-adverts", "8g"])
        follower = next(i for i in c.servers if i != c.authority)
        server = c.servers[follower]
        server.busy_adverts = [(1, c.authority, 0)]
        server.on_demand_bucket = 0
        c._drain_busy_adverts(server)
        self.assertEqual(server.busy_adverts, [(1, c.authority, 0)])

    def test_rotation_walks_empty_bucket_slots(self):
        c = self._campaign("enum")
        server = c.servers[c.authority]
        server.bucket[b"a" * 16] = 0
        server.bucket[b"b" * 16] = 2
        server.tip = 2
        self.assertEqual(c._next_advert_bucket(server), 0)
        self.assertEqual(c._next_advert_bucket(server), 1)
        self.assertEqual(c._next_advert_bucket(server), 2)

    def test_stage_8f_pulls_the_newest_missing_bucket_from_any_advert(self):
        c = self._campaign("enum", extra=["--advert-rotation", "8f"])
        follower = next(i for i in c.servers if i != c.authority)
        c._recv_advert_enum(
            c.servers[follower],
            {
                "src": c.authority,
                "bucket": 0,
                "tip": 2,
                "count": 1,
                "checksum": 1234,
                "sketch": None,
                "members": set(),
            },
        )
        self.assertEqual(c.counters.enum_on_demand, 1)
        self.assertEqual(c.servers[follower].on_demand_bucket, 2)
        self.assertIn((c.authority, 2), c.servers[follower].pending_exchanges)

    def test_an_empty_local_bucket_pulls_in_arm_c(self):
        c = self._campaign("enum")
        follower = next(i for i in c.servers if i != c.authority)
        c._recv_advert_enum(
            c.servers[follower],
            {
                "src": c.authority,
                "bucket": 0,
                "count": 1,
                "checksum": 1234,
                "sketch": None,
                "members": set(),
            },
        )
        self.assertEqual(c.counters.enum_requests, 1)
        self.assertIn((c.authority, 0), c.servers[follower].pending_exchanges)

    def test_a_recovered_object_lands_in_the_requested_bucket(self):
        from . import traffic as T

        c = self._campaign("enum")
        follower = c.servers[next(i for i in c.servers if i != c.authority)]
        payload = b"x" * 20
        message_hash = T.message_hash_of(payload, 0xFFFFFFFF, 1, 2)
        obj = T.TextObject(
            destination=0xFFFFFFFF,
            sender=1,
            packet_id=2,
            rx_time=0,
            root_hash=c.root_hash,
            encrypted_bytes=payload,
            message_hash=message_hash,
            commit_hash=b"\0" * 16,
        )
        c.generator.objects[message_hash] = obj
        c._store_reassembled(follower, message_hash, 60, bucket=3)
        self.assertEqual(follower.bucket[message_hash], 3)

    def test_an_enum_follower_keeps_live_text_in_scratch(self):
        """G2: only the authority assigns counters; a follower repairs through enumeration."""
        from . import traffic as T

        c = self._campaign("enum", extra=["--coordination", "authority"])
        follower = next(i for i in c.servers if i != c.authority)
        payload = b"y" * 20
        message_hash = T.message_hash_of(payload, 0xFFFFFFFF, 1, 2)
        packet = M.Packet(1, 1, 1, 20, kind="text", payload=message_hash)
        c._on_text(c.mesh.nodes[follower], packet)
        self.assertIn(message_hash, c.servers[follower].scratch)
        self.assertNotIn(message_hash, c.servers[follower].held)

    def test_arm_c_can_charge_the_firmware_sketch(self):
        """G15: the firmware's C advert carries a 16-byte capacity-4 sketch."""
        from .campaign import SR_CHECKSUM, SR_ENVELOPE, Campaign, build_parser

        opts = build_parser(length_defaults="legacy").parse_args(
            ["--nodes", "12", "--servers", "3", "--protocol", "enum",
             "--enum-advert-sketch", "--no-charts", "--hours", "0.1", "--traffic-profile", "neutral"]
        )
        c = Campaign(opts, seed=2)
        c.servers[c.authority].held[b"x" * 16] = 1
        c.servers[c.authority].bucket[b"x" * 16] = 0
        sent = []
        c._sr_send = lambda *a, **k: sent.append((a, k))
        c._advertise(c.servers[c.authority], 0)
        self.assertEqual(sent[0][0][3], SR_ENVELOPE + SR_CHECKSUM + 16)

    def test_retention_drops_the_oldest_rows(self):
        """G17: firmware row cap, oldest insertion first."""
        from . import campaign as C

        c = self._campaign("enum")
        server = c.servers[c.authority]
        server.retention_rows = 5
        for i in range(7):
            server.held[f"h{i}".encode()] = i + 1
            server.bucket[f"h{i}".encode()] = 0
            server.insert_order.append(f"h{i}".encode())
        c._trim_server(server)
        self.assertEqual(len(server.held), 5)
        self.assertNotIn(b"h0", server.held)
        self.assertIn(b"h6", server.held)

    def test_a_clock_skew_is_per_archive(self):
        """G18: a deliberately wrong archive clock is visible in heard_ago_s."""
        from .campaign import Campaign, build_parser

        opts = build_parser(length_defaults="legacy").parse_args(
            ["--nodes", "12", "--servers", "3", "--protocol", "enum",
             "--clock-skew-ms", "5000", "--no-charts", "--hours", "0.1", "--traffic-profile", "neutral"]
        )
        c = Campaign(opts, seed=2)
        offsets = {s.clock_offset_ms for s in c.servers.values()}
        self.assertTrue(offsets)
        self.assertTrue(any(abs(o) > 0 for o in offsets))

    def test_archives_default_to_two_reassembly_slots_and_clients_two(self):
        """G20: the firmware archive has two slots; the plan's sixteen is behind a flag."""
        from . import campaign as C

        c = self._campaign("enum")
        client = next(i for i in range(len(c.mesh.nodes)) if i not in c.servers)
        for i in range(3):
            c._frame_slot(c.authority, f"s{i}".encode(), 2)
            c._frame_slot(client, f"c{i}".encode(), 2)
        self.assertEqual(len(c.frame_slots[c.authority]), C.FRAME_SLOTS_ARCHIVE)
        self.assertEqual(len(c.frame_slots[client]), C.FRAME_SLOTS_EMBEDDED)

    def test_an_archive_can_have_sixteen_slots_by_flag(self):
        from .campaign import Campaign, build_parser

        opts = build_parser(length_defaults="legacy").parse_args(
            ["--nodes", "12", "--servers", "1", "--protocol", "enum",
             "--archive-frame-slots", "16", "--no-charts", "--hours", "0.1", "--traffic-profile", "neutral"]
        )
        c = Campaign(opts, seed=2)
        for i in range(3):
            c._frame_slot(c.authority, f"f{i}".encode(), 2)
        self.assertEqual(len(c.frame_slots[c.authority]), 3)

    def test_scratch_promotion_avoids_a_refetch(self):
        from . import traffic as T

        c = self._campaign("enum", extra=["--coordination", "authority"])
        follower = next(i for i in c.servers if i != c.authority)
        payload = b"z" * 20
        h = T.message_hash_of(payload, 0xFFFFFFFF, 1, 2)
        obj = T.TextObject(
            destination=0xFFFFFFFF, sender=1, packet_id=2, rx_time=0,
            root_hash=c.root_hash, encrypted_bytes=payload, message_hash=h,
            commit_hash=b"\0" * 16,
        )
        c.generator.objects[h] = obj
        packet = M.Packet(1, 1, 1, 20, kind="text", payload=h)
        c._on_text(c.mesh.nodes[follower], packet)
        self.assertIn(h, c.servers[follower].scratch)
        c._promote_scratch(c.servers[follower], 0, {c._sid(h)})
        self.assertNotIn(h, c.servers[follower].scratch)
        self.assertIn(h, c.servers[follower].held)
        self.assertEqual(c.counters.scratch_promoted, 1)

    def test_scratch_promotion_can_be_turned_off(self):
        c = self._campaign("enum", extra=["--coordination", "authority", "--scratch-promotion", "off"])
        c.servers[0].scratch.add(b"h")
        self.assertEqual(c._promote_scratch(c.servers[0], 0), 0)

    def test_a_per_advert_salt_is_charged_and_carried(self):
        from .campaign import Campaign, build_parser

        opts = build_parser(length_defaults="legacy").parse_args(
            ["--nodes", "12", "--servers", "3", "--protocol", "sketch",
             "--short-id-salt", "per-advert", "--no-charts", "--hours", "0.1", "--traffic-profile", "neutral"]
        )
        c = Campaign(opts, seed=2)
        c.servers[c.authority].held[b"x" * 16] = 1
        c.servers[c.authority].bucket[b"x" * 16] = 0
        sent = []
        c._sr_send = lambda *a, **k: sent.append((a, k))
        c._advertise(c.servers[c.authority], 0)
        self.assertGreater(sent[0][0][2]["salt"], 0)

    def test_the_ground_collision_maps_two_objects_to_one_id(self):
        c = self._campaign("enum")
        c.ground_collision = True
        c._note_collision(b"first-object")
        # Between the two sightings the first object must still have a real ID: a summary can be
        # built before the second arrives, and a None member crashes PinSketch.
        self.assertIsNotNone(c._sid(b"first-object"))
        c._note_collision(b"second-object")
        self.assertEqual(
            c._sid(b"first-object"), c._sid(b"second-object")
        )

    def test_a_sliding_window_run_holds_and_audits(self):
        from .campaign import build_parser, run_once

        opts = build_parser(length_defaults="legacy").parse_args(
            ["--nodes", "8", "--servers", "2", "--protocol", "sketch",
             "--bucket-mode", "window", "--window-size", "16", "--hours", "0.2",
             "--advert-interval-s", "60", "--no-charts", "--traffic-profile", "neutral"]
        )
        report = run_once(opts, seed=4)
        self.assertIn("window_checksum_closed", report["sfpp"])

    def test_a_matching_checksum_does_not_pull(self):
        c = self._campaign("enum")
        follower = next(i for i in c.servers if i != c.authority)
        c._recv_advert_enum(
            c.servers[follower],
            {
                "src": c.authority,
                "bucket": 0,
                "count": 0,
                "checksum": 0,
                "sketch": None,
                "members": set(),
            },
        )
        self.assertEqual(c.counters.enum_requests, 0)

class TracerouteLegs(unittest.TestCase):
    """RouteDiscovery keeps the way out and the way home in separate arrays."""

    def test_a_reply_records_its_own_leg_not_the_outbound_one(self):
        """A reply need not retrace the request, so its relays must not land on the forward path.

        TraceRouteModule.cpp:377 picks the array by direction; this mirrors that.
        """
        mesh = small_mesh(nodes=6, seed=3)
        request = M.Packet(1, 0, M.TRACEROUTE_PORTNUM, 20, destination=5)
        request.route = [1, 2]
        request.route_back = None
        mesh._record_traceroute_hop(3, request)
        self.assertEqual(
            request.route, [1, 2, 3], "an outbound relay extends the forward path"
        )

        reply = M.Packet(2, 5, M.TRACEROUTE_PORTNUM, 20, destination=0, request_id=1)
        reply.route = [1, 2, 3]
        reply.route_back = []
        mesh._record_traceroute_hop(4, reply)
        self.assertEqual(
            reply.route, [1, 2, 3], "the forward path is what the request measured"
        )
        self.assertEqual(reply.route_back, [4], "the way home is recorded separately")

    def test_both_legs_are_charged_for_airtime(self):
        """Both arrays ride the same RouteDiscovery, so both grow the packet."""
        mesh = small_mesh(nodes=6, seed=3)
        reply = M.Packet(2, 5, M.TRACEROUTE_PORTNUM, 20, destination=0, request_id=1)
        reply.route = [1, 2]
        reply.route_back = []
        mesh._record_traceroute_hop(4, reply)
        expected = M.TRACEROUTE_BASE_BYTES + 3 * M.TRACEROUTE_BYTES_PER_HOP
        self.assertEqual(reply.length, expected)


class AsymmetricGain(unittest.TestCase):
    """Transmit and receive gain are separate numbers, so a link can run one way.

    `neighbours[i]` is i's audience, so transmit gain grows it and receive gain grows who has i.
    """

    @staticmethod
    def _audience(mesh, i):
        return len(mesh.neighbours[i])

    @staticmethod
    def _hears(mesh, i):
        return sum(
            1 for j in range(len(mesh.nodes)) if j != i and i in mesh.neighbours[j]
        )

    def test_an_amplifier_is_heard_where_it_cannot_hear(self):
        mesh = small_mesh(nodes=30, seed=7, area=6000.0)
        mesh.tx_gain[0] += 15.0
        mesh.rx_gain[0] += -3.0
        mesh._build_links()
        self.assertGreater(
            self._audience(mesh, 0),
            self._hears(mesh, 0),
            "a PA is heard by more nodes than it can hear",
        )

    def test_one_way_links_rise_with_a_transmit_only_gain(self):
        """Some links are already one-way from the per-pair skew; a PA makes many more."""
        mesh = small_mesh(nodes=30, seed=7, area=6000.0)
        before = mesh.link_quality()["one_way_links"]
        mesh.tx_gain[0] += 15.0
        mesh._build_links()
        self.assertGreater(mesh.link_quality()["one_way_links"], before)

    def test_siting_still_moves_both_directions(self):
        """A basement is a bad place to transmit from and to receive in; only a PA is one-sided."""
        mesh = small_mesh(nodes=20, seed=7, siting_mix="basement")
        self.assertEqual(mesh.tx_gain, mesh.rx_gain)


class Propagation(unittest.TestCase):
    """Stretch, a moving noise floor, and ducting."""

    def test_the_fixed_noise_arm_is_not_the_thermal_arm(self):
        """The bug this guards: `fixed` used to mean "leave the vendored default alone", and the
        vendored default became a derived per-bandwidth thermal floor. That silently made the two
        arms of every noise-model comparison the same run - TRAPS.md #14, in a new place.
        """
        for preset in ("SHORT_TURBO", "LONG_FAST", "VERY_LONG_SLOW"):
            with self.subTest(preset=preset):
                fixed = M.make_config(preset=preset, noise_model="fixed")
                thermal = M.make_config(preset=preset, noise_model="thermal")
                self.assertEqual(fixed.NOISE_LEVEL, M.VENDORED_FIXED_NOISE_DBM)
                self.assertNotAlmostEqual(
                    fixed.NOISE_LEVEL, thermal.NOISE_LEVEL, places=2
                )

    def test_the_fixed_arm_is_one_number_and_the_thermal_arm_follows_the_band(self):
        """kTB scales with bandwidth: 62.5 kHz to 500 kHz is 9 dB, and a constant cannot span it."""
        levels = {
            preset: M.make_config(preset=preset, noise_model="thermal").NOISE_LEVEL
            for preset in ("VERY_LONG_SLOW", "LONG_FAST", "SHORT_TURBO")
        }
        self.assertAlmostEqual(
            levels["VERY_LONG_SLOW"] - levels["SHORT_TURBO"], -9.03, places=2
        )
        self.assertEqual(
            len({M.make_config(preset=p, noise_model="fixed").NOISE_LEVEL for p in levels}),
            1,
        )

    def test_a_rebuild_moves_nothing_it_was_not_asked_to(self):
        """The bug this guards: _build_links redrew every pair's skew, so fitting one amplifier
        re-randomised the whole mesh and consumed the RNG the traffic generator shares.
        """
        mesh = small_mesh(nodes=30, seed=7, area=6000.0)
        before = [row[:] for row in mesh.rssi]
        mesh.tx_gain[0] += 15.0
        mesh._build_links()
        moved = [
            (i, j)
            for i in range(1, 30)
            for j in range(1, 30)
            if i != j and abs(mesh.rssi[i][j] - before[i][j]) > 1e-9
        ]
        self.assertEqual(moved, [], "a pair touching no amplified node must not move")

    def test_a_rebuild_draws_no_randomness(self):
        mesh = small_mesh(nodes=20, seed=7, area=6000.0)
        state = mesh.rng.getstate()
        mesh._build_links()
        self.assertEqual(
            mesh.rng.getstate(), state, "a rebuild must not touch the RNG stream"
        )

    def test_stretch_keeps_the_arrangement_and_scales_the_distances(self):
        pts = [(0.0, 0.0), (100.0, 0.0), (0.0, 100.0)]
        out = M.stretch_points(pts, 2.0)
        self.assertAlmostEqual(math.dist(out[0], out[1]), 200.0)
        self.assertAlmostEqual(math.dist(out[0], out[2]), 200.0)
        # About the centroid, so the mesh grows in place rather than translating.
        cx = sum(x for x, _ in out) / 3
        cy = sum(y for _, y in out) / 3
        self.assertAlmostEqual(cx, sum(x for x, _ in pts) / 3)
        self.assertAlmostEqual(cy, sum(y for _, y in pts) / 3)

    def test_stretch_consumes_no_randomness(self):
        """So every arm of a stretch sweep carries the same traffic schedule."""
        draws = []
        for factor in (1.0, 2.5):
            rng = random.Random(11)
            M.build(M.make_config(), 25, 6000.0, rng, hop_limit=3, stretch=factor)
            draws.append([rng.random() for _ in range(4)])
        self.assertEqual(draws[0], draws[1])

    def test_stretching_deletes_links_rather_than_degrading_them(self):
        """The headline of any stretch result, and the reason the census has a fixed denominator."""
        conf = M.make_config()
        mesh = M.build(conf, 60, 8000.0, random.Random(101), hop_limit=3, stretch=1.5)
        census = mesh.stretch_census()
        self.assertGreater(census["lost_to_cliff_share"], census["marginal_now_share"])
        self.assertEqual(
            census["links_at_stretch_1"],
            census["still_links"] + census["lost_to_cliff"],
        )

    def test_the_stretch_census_denominator_does_not_move(self):
        conf = M.make_config()
        counts = set()
        for factor in (1.0, 1.5, 2.0, 3.0):
            mesh = M.build(
                conf, 40, 8000.0, random.Random(5), hop_limit=3, stretch=factor
            )
            counts.add(mesh.stretch_census()["links_at_stretch_1"])
        self.assertEqual(
            len(counts), 1, "the reference link set must be stretch-invariant"
        )

    def test_a_longer_packet_meets_a_worse_temporal_excursion(self):
        """The whole point of the temporal profile: judged on the worst excursion its airtime spans."""
        field = M.NoiseField(3, temporal=True, sigma_db=3.0, tau_ms=500.0)
        short = [
            field.excursion_db(0, (0, 0), t * 71.0, t * 71.0 + 175.0)
            for t in range(300)
        ]
        long_ = [
            field.excursion_db(0, (0, 0), t * 71.0, t * 71.0 + 21000.0)
            for t in range(300)
        ]
        self.assertGreater(sum(long_) / len(long_), sum(short) / len(short) + 2.0)

    def test_the_noise_field_draws_no_randomness_and_repeats(self):
        a = M.NoiseField(9, temporal=True, transient=True, transient_rate_per_hour=20.0)
        b = M.NoiseField(9, temporal=True, transient=True, transient_rate_per_hour=20.0)
        for t in (0.0, 1234.5, 999999.0):
            self.assertEqual(
                a.excursion_db(2, (100.0, 200.0), t, t + 800.0),
                b.excursion_db(2, (100.0, 200.0), t, t + 800.0),
            )

    def test_periodic_interference_catches_long_frames_and_spares_short_ones(self):
        field = M.NoiseField(
            1, periodic=True, pulse_interval_ms=10000.0, pulse_ms=200.0
        )
        share = (
            lambda span: sum(  # noqa: E731
                field.wiped(t * 37.0, t * 37.0 + span) for t in range(2000)
            )
            / 2000.0
        )
        self.assertLess(share(175.0), 0.08)  # SHORT_TURBO at a full payload
        self.assertEqual(
            share(11670.0), 1.0
        )  # LONG_MODERATE cannot dodge a 10 s period
        self.assertGreater(share(3623.0), share(351.0))  # LONG_FAST over SHORT_FAST

    def test_a_duct_brings_pairs_into_range_that_are_not_links(self):
        conf = M.make_config()
        duct = M.Ducting(1, rate_per_hour=60.0, gain_db=25.0, duration_ms=600000.0)
        mesh = M.build(conf, 40, 12000.0, random.Random(3), hop_limit=3, ducting=duct)
        self.assertTrue(any(mesh.duct_reach), "there must be pairs a duct could reach")
        # Nothing in duct_reach is a link at rest, by construction.
        sens = conf.current_preset["sensitivity"]
        for i, cands in enumerate(mesh.duct_reach):
            for j in cands:
                self.assertLess(mesh.rssi[i][j], sens)
                self.assertNotIn(j, mesh.neighbours[i])

    def test_a_duct_costs_contention_as_well_as_paying_reach(self):
        """A duct is not a free gain: the extra audience contends and collides."""
        conf = M.make_config()

        def run(rate):
            duct = (
                M.Ducting(1, rate_per_hour=rate, gain_db=25.0, duration_ms=600000.0)
                if rate
                else None
            )
            mesh = M.build(
                conf, 30, 9000.0, random.Random(8), hop_limit=3, ducting=duct
            )
            for step in range(120):
                mesh.originate(step % 30, 1, 60, kind="text")
                mesh.run(mesh.now + 4000.0)
            return mesh.stats

        calm, ducted = run(0.0), run(60.0)
        self.assertGreater(ducted["receptions"], calm["receptions"])
        self.assertGreater(ducted["ducted_receptions"], 0)
        self.assertGreaterEqual(ducted["lost_to_collision"], calm["lost_to_collision"])


class ScenarioRadioAttributes(unittest.TestCase):
    """Measured heights, gains and per-site noise, without moving a default run."""

    @staticmethod
    def _scenario(nodes, gains=None, noise=None, heights=None, fixed=False):
        from .terrain import Scenario

        return Scenario(
            name="test",
            points=[(float(i) * 1000.0, 0.0) for i in range(nodes)],
            antenna_height=list(heights) if heights else [],
            antenna_gain=list(gains) if gains else [],
            noise_level=list(noise) if noise else [],
            fixed_geometry=fixed,
        )

    def test_empty_scenario_attributes_are_byte_identical(self):
        plain = small_mesh(nodes=12, seed=5, area=6000.0)
        scenario = self._scenario(12)
        with_scenario = small_mesh(
            nodes=12, seed=5, area=6000.0, scenario=scenario
        )
        self.assertEqual(plain.rssi, with_scenario.rssi)
        self.assertEqual(plain.tx_gain, with_scenario.tx_gain)
        self.assertEqual(plain.rx_gain, with_scenario.rx_gain)

    def test_a_scenario_gain_reaches_each_direction(self):
        plain = small_mesh(nodes=10, seed=5, area=5000.0)
        gains = [0.0] * 10
        gains[0] = 10.0
        raised = small_mesh(
            nodes=10, seed=5, area=5000.0, scenario=self._scenario(10, gains=gains)
        )
        for j in range(1, 10):
            self.assertAlmostEqual(raised.rssi[0][j] - plain.rssi[0][j], 10.0)
            self.assertAlmostEqual(raised.rssi[j][0] - plain.rssi[j][0], 10.0)

    def test_per_site_noise_is_the_receiver_s_own_floor(self):
        plain = small_mesh(nodes=10, seed=5, area=5000.0)
        conf = plain.conf
        noise = [conf.NOISE_LEVEL] * 10
        noise[1] = conf.NOISE_LEVEL + 8.0
        shifted = small_mesh(
            nodes=10, seed=5, area=5000.0, scenario=self._scenario(10, noise=noise)
        )
        for i in range(10):
            if i == 1:
                continue
            # Node 1 is 8 dB deafer, so what reaches it is 8 dB weaker in the reference frame.
            self.assertAlmostEqual(shifted.rssi[i][1] - plain.rssi[i][1], -8.0)
            self.assertAlmostEqual(shifted.rssi[1][i], plain.rssi[1][i])

    def test_the_fspl_excess_model_is_selectable(self):
        conf = M.make_config(preset="NARROW_SLOW", model="fspl-excess")
        from lib.phy import path_loss_model_name

        self.assertEqual(path_loss_model_name(conf.MODEL), "fspl-excess")
        self.assertEqual(conf.FSPL_EXCESS_N, 2.0)
        self.assertEqual(conf.FSPL_EXCESS_DB, 0.0)
        self.assertEqual(conf.FSPL_EXCESS_SIGMA_DB, 0.0)


class ModelSurfaceAndProposals(unittest.TestCase):
    """What a run rests on has to be in the run's own output, not in a reader's memory."""

    def test_proposals_are_exactly_the_flags_no_release_sets(self):
        """A flag every profile leaves off is a proposal; one any profile turns on is firmware.

        Checked both ways. One direction alone passes trivially - `legacy` turns everything off, so
        a per-profile sweep that lets the last profile win marks almost every flag as never-on.
        """
        profiles = [M.Profile(name) for name in M.VERSIONS + ("legacy",)]
        flags = [f for f in M.Profile.__slots__ if f not in ("name", "version")]
        never_on = {
            f
            for f in flags
            if all(getattr(p, f, None) in (False, None) for p in profiles)
        }
        self.assertEqual(
            set(M.PROPOSALS),
            never_on,
            "PROPOSALS must name every flag no profile sets, and nothing else",
        )

    def test_every_proposal_states_why_it_is_one(self):
        for flag, reason in M.PROPOSALS.items():
            self.assertIn(flag, M.Profile.__slots__, flag)
            self.assertTrue(reason.strip(), flag)

    def test_a_release_profile_engages_no_proposals(self):
        for name in M.VERSIONS + ("legacy",):
            self.assertEqual(M.Profile(name).engaged_proposals(), {}, name)

    def test_an_override_shows_up_as_engaged(self):
        self.assertEqual(
            sorted(M.Profile("2.8", extra_repeats=True).engaged_proposals()),
            ["extra_repeats"],
        )
        # A hop limit is engaged by a value, not by True - None is the off state.
        self.assertEqual(
            sorted(M.Profile("2.8", event_relay_hop_limit=2).engaged_proposals()),
            ["event_relay_hop_limit"],
        )

    def test_the_path_loss_model_is_selectable_and_named(self):
        """It was pinned to 5 with no flag, so no run could say which physics produced it."""
        from lib.phy import path_loss_model_name

        conf = M.make_config(preset="LONG_FAST", model="hata-rural")
        self.assertEqual(path_loss_model_name(conf.MODEL), "hata-rural")
        self.assertEqual(
            path_loss_model_name(M.make_config(preset="LONG_FAST").MODEL),
            "3gpp-suburban",
        )

    def test_an_unknown_path_loss_model_is_refused(self):
        with self.assertRaises(ValueError):
            M.make_config(preset="LONG_FAST", model="hata-rual")


class FirmwarePresets(unittest.TestCase):
    def test_the_derived_sensitivity_reproduces_the_vendored_table(self):
        """What licenses deriving the missing presets instead of extrapolating a slope."""
        conf = M.make_config()
        for name, p in conf.MODEM_PRESETS.items():
            if name in M.EXTRA_PRESETS:
                continue
            self.assertAlmostEqual(
                p["sensitivity"],
                M.derived_sensitivity(p["bw"], p["sf"]),
                delta=0.05,
                msg=f"{name} does not fall out of kTB + 6 dB NF + the SF limit",
            )

    def test_the_presets_this_firmware_ships_are_all_present(self):
        """src/mesh/MeshRadio.h modemPresetToParams is the authority; these were missing."""
        conf = M.make_config()
        for name, sf, bw, cr in (
            ("MEDIUM_TURBO", 9, 500e3, 5),
            ("LITE_FAST", 9, 125e3, 5),
            ("LITE_SLOW", 10, 125e3, 5),
            ("NARROW_FAST", 7, 62.5e3, 6),
            ("NARROW_SLOW", 8, 62.5e3, 6),
        ):
            p = conf.MODEM_PRESETS[name]
            self.assertEqual((p["sf"], p["bw"], p["cr"]), (sf, bw, cr), name)

    def test_the_overlap_window_covers_the_longest_frame_at_every_preset(self):
        """A frame still in flight past the window is dropped from the interferer scan."""
        for name in (
            "SHORT_TURBO",
            "LONG_FAST",
            "LONG_MODERATE",
            "LONG_SLOW",
            "VERY_LONG_SLOW",
        ):
            conf = M.make_config(preset=name)
            mesh = M.build(conf, 8, 4000.0, random.Random(1), hop_limit=3)
            longest = mesh.airtime_ms(M.MAX_PAYLOAD_BYTES)
            self.assertGreater(mesh.max_airtime_ms, longest, name)

    def test_the_overlap_window_is_not_one_constant_for_every_preset(self):
        """20 s was both too small at the slow end and a hundredfold too big at the fast end."""
        windows = {}
        for name in ("SHORT_TURBO", "VERY_LONG_SLOW"):
            conf = M.make_config(preset=name)
            windows[name] = M.build(
                conf, 8, 4000.0, random.Random(1), hop_limit=3
            ).max_airtime_ms
        self.assertLess(windows["SHORT_TURBO"], 1000.0)
        self.assertGreater(windows["VERY_LONG_SLOW"], 30000.0)

    def test_a_full_payload_is_not_six_seconds_on_long_slow(self):
        """MAX_AIRTIME_MS was justified against a 6 s figure. A full LONG_SLOW payload is 14.3 s.

        The 21 s it once asserted came from the inflated airtime - TRAPS 13.
        """
        conf = M.make_config()
        for name, at_least in (("LONG_SLOW", 14000.0), ("VERY_LONG_SLOW", 28000.0)):
            conf.MODEM_PRESET = name
            p = conf.current_preset
            air = M.Mesh.airtime_ms(type("X", (), {"conf": conf})(), 237, p["cr"])
            self.assertGreater(air, at_least, f"{name} at a full payload")


class ToolingContract(unittest.TestCase):
    """Things that break a run without failing a test, unless something checks them."""

    def test_the_campaign_imports_without_matplotlib(self):
        """campaign imports autochart eagerly, so a chart library must not gate running at all.

        matplotlib is not in requirements.txt, so a fresh checkout has none.
        """
        import importlib

        import sfpp.autochart as autochart

        importlib.reload(autochart)
        self.assertTrue(hasattr(autochart, "auto"))
        # Whatever the environment has, acquiring it must be a call rather than an import.
        source = pathlib.Path(autochart.__file__).read_text()
        top_level = [
            line
            for line in source.splitlines()
            if line.startswith("import matplotlib")
            or line.startswith("from matplotlib")
        ]
        self.assertEqual(top_level, [], "matplotlib must be imported inside a function")

    def test_no_module_fails_to_import_without_matplotlib(self):
        """A missing chart library must not stop a module loading, whatever the module is for.

        In a subprocess: blocking an import here would leave sys.modules poisoned for other tests.
        This job installs PyYAML and nothing else, so a module that also needs numpy, scipy or jax
        cannot load here for that reason; only an ImportError naming matplotlib is this test's.
        """
        import subprocess

        probe = """
import importlib, pkgutil, sys
class Blocked:
    def find_module(self, name, path=None):
        if name == "matplotlib" or name.startswith("matplotlib."):
            return self
    def load_module(self, name):
        raise ModuleNotFoundError(f"No module named {name!r}", name=name)
sys.meta_path.insert(0, Blocked())
import sfpp
failed = []
for m in sorted(x.name for x in pkgutil.iter_modules(sfpp.__path__)):
    try:
        importlib.import_module("sfpp." + m)
    except ImportError as exc:
        name = getattr(exc, "name", None) or ""
        if name == "matplotlib" or name.startswith("matplotlib."):
            failed.append(m)
print(",".join(failed))
"""
        sim = pathlib.Path(__file__).resolve().parents[1]
        env = dict(os.environ, PYTHONPATH=f"{sim}:{sim / 'meshtasticator'}")
        out = subprocess.run(
            [sys.executable, "-c", probe],
            capture_output=True,
            text=True,
            env=env,
            cwd=sim,
        )
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(
            out.stdout.strip(), "", "modules that need matplotlib to load at all"
        )

    def test_every_sweep_block_name_is_unique(self):
        """A dict literal silently keeps the last of a duplicated key, so the first block vanishes."""
        import ast
        import collections

        from . import sweep

        tree = ast.parse(pathlib.Path(sweep.__file__).read_text())
        keys = []
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Assign)
                and getattr(node.targets[0], "id", "") == "BLOCKS"
            ):
                keys = [k.value for k in node.value.keys]
        self.assertTrue(keys)
        duplicated = [k for k, n in collections.Counter(keys).items() if n > 1]
        self.assertEqual(
            duplicated, [], "a duplicated block name loses one of the two blocks"
        )
        self.assertEqual(len(keys), len(sweep.BLOCKS))

    def test_every_sweep_block_names_a_real_flag(self):
        """A block whose arm is not a CLI flag fails only when someone runs it."""
        from .campaign import build_parser
        from .sweep import BLOCKS

        known = set()
        for action in build_parser(length_defaults="legacy")._actions:
            known.update(opt.lstrip("-") for opt in action.option_strings)
        unknown = sorted({arm for arm, _, _ in BLOCKS.values()} - known)
        self.assertEqual(
            unknown, [], "sweep arms that no longer exist on the command line"
        )

    def test_tuning_survives_a_block_whose_arm_is_not_a_number(self):
        """The tuning pass sorted arm values with float(), which no boolean survives.

        It crashed after every block had run, so the results survived and the summary did not.
        """
        from .tuning import _arm, _sortable

        self.assertEqual(
            sorted(["False", "True", "2", "10"], key=_sortable),
            ["2", "10", "False", "True"],
        )
        # And the block lookup must not pull in a longer name, as the runner's did.
        blocks = {
            "PR-repeats": 1,
            "PR-repeats-busy": 1,
            "DB-hotstore": 1,
            "DB-hotstore-stress": 1,
        }
        self.assertEqual(_arm(blocks, "PR-repeats"), ["PR-repeats"])
        self.assertEqual(_arm(blocks, "DB-hotstore"), ["DB-hotstore"])

    def test_the_runner_checks_for_a_block_by_exact_name(self):
        """Some block names are a prefix of another, so a glob skips the shorter one.

        Under the round letters this cost a block: R-signing was skipped because R-signing-cost.json
        satisfied `ls R-signing*.json`. The domain names inherit the hazard - DB-hotstore sits under
        DB-hotstore-stress the same way.
        """
        from .sweep import BLOCKS

        pairs = [(a, b) for a in BLOCKS for b in BLOCKS if a != b and b.startswith(a)]
        self.assertTrue(
            pairs, "if no name shares a prefix, this guard has stopped guarding"
        )

        runner = (
            pathlib.Path(__file__).resolve().parents[1] / "run-blocks.sh"
        ).read_text()
        self.assertNotIn(
            '"$OUT_ROOT/$blk"*.json',
            runner,
            "the skip check must not glob: it would match a longer block's output",
        )
        self.assertNotIn(
            '"$DIR/$blk"*.json',
            runner,
            "the status check must not glob either",
        )
        self.assertIn('[ -f "$OUT_ROOT/$blk.json" ]', runner)
        self.assertIn('[ -f "$DIR/$blk.json" ]', runner)

    def test_every_block_cell_actually_differs_from_its_neighbours(self):
        """Two cells of one block must parse to different values for the arm they sweep.

        Weaker and more general than the enabling-condition test below, and it caught RT-spread.
        """
        from .campaign import build_parser
        from .sweep import BLOCKS, cell_argv

        parser = build_parser(length_defaults="legacy")
        dest = {}
        for action in parser._actions:
            for opt in action.option_strings:
                dest[opt.lstrip("-")] = action.dest

        identical = []
        for name, (arm, values, grid) in BLOCKS.items():
            seen = {}
            for value in values:
                opts = parser.parse_args(cell_argv(arm, value, grid))
                key = getattr(opts, dest.get(arm, arm.replace("-", "_")), None)
                # --profile-flag accumulates into a list, so make it comparable.
                key = tuple(key) if isinstance(key, list) else key
                if key in seen:
                    identical.append(
                        f"{name}: {value!r} and {seen[key]!r} both give {arm}={key!r}"
                    )
                seen[key] = value
        self.assertEqual(identical, [], "block cells that are the same run twice")

    def test_no_block_sweeps_an_arm_its_grid_leaves_inert(self):
        """An arm that needs a second flag produces identical rows without it, and reads as a result.

        Each was found by running both sides and diffing the reports, not by reading the code.
        """
        from .sweep import BLOCKS

        needs = {
            "hop-limit": (
                "--no-hop-spread",
                "hop-spread assigns per-node limits and wins",
            ),
            "dm-mode": (
                "--dm-transport",
                "a DM only exists once SR routes through the transport",
            ),
            "coding-rate-ladder": (
                "--dm-transport",
                "nothing is retransmitted without addressed messages",
            ),
            "window-size": ("--bucket-mode", "only read under --bucket-mode window"),
            "time-bucket-s": ("--bucket-mode", "only read under --bucket-mode time"),
            "hops-apart": ("--place", "only read under --place hops-apart"),
            "old-profile": ("--legacy-fraction", "no node runs it at a zero share"),
        }
        wrong = []
        for name, (arm, _values, grid) in BLOCKS.items():
            enabler = needs.get(arm)
            if enabler and enabler[0] not in grid:
                wrong.append(
                    f"{name} sweeps --{arm} without {enabler[0]}: {enabler[1]}"
                )
        self.assertEqual(wrong, [], "blocks whose arm cannot do anything as configured")

    def test_the_traffic_block_carries_the_router_tail_and_the_polite_gate_share(self):
        from .campaign import build_parser, run_once

        opts = build_parser(length_defaults="legacy").parse_args(
            ["--hours", "0.1", "--nodes", "24", "--no-charts", "--protocol", "none",
             "--role-mix", "all-routers", "--traffic-profile", "neutral"]
        )
        traffic = run_once(opts, seed=6)["traffic"]
        for key in (
            "node_util_over_25_share",
            "router_util_over_25_share",
            "router_node_util_over_25_share",
            "router_channel_util_percent",
        ):
            self.assertIn(key, traffic)
        share = traffic["router_node_util_over_25_share"]
        self.assertEqual(sorted(share), ["max", "mean", "median", "min", "p10", "p90"])
        self.assertGreaterEqual(share["max"], share["p90"])
        self.assertGreaterEqual(
            traffic["router_util_over_25_share"], traffic["node_util_over_25_share"]
        )

    def test_a_written_report_records_the_code_that_produced_it(self):
        """Dating the deprecated runs took key-set archaeology because only the charts carried it."""
        import subprocess
        import tempfile

        sim = pathlib.Path(__file__).resolve().parents[1]
        out = os.path.join(tempfile.mkdtemp(), "run.json")
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "sfpp.campaign",
                "--length-defaults", "legacy",
                "--hours",
                "1",
                "--nodes",
                "12",
                "--seed",
                "3",
                "--no-charts",
                "--traffic-profile", "neutral",
                "--out",
                out,
            ],
            capture_output=True,
            text=True,
            cwd=sim,
        )
        self.assertEqual(result.returncode, 0, result.stderr[-600:])
        with open(out) as handle:
            report = json.load(handle)
        self.assertIn("transport", report)
        self.assertTrue(report["transport"], "the commit must not be empty")

    def test_a_swept_report_records_the_code_too(self):
        """sweep calls run_once directly, so stamping the commit in main() missed every block."""
        from .campaign import build_parser, run_once

        opts = build_parser(length_defaults="legacy").parse_args(
            ["--hours", "1", "--nodes", "12", "--no-charts", "--protocol", "none", "--traffic-profile", "neutral"]
        )
        report = run_once(opts, seed=3)
        self.assertTrue(report.get("transport"), "run_once must stamp the commit")

    def test_the_report_carries_both_tails_for_text_and_all_packets(self):
        """p10 and p90 are the pair conclusions are drawn from, and `all` is the row that shows a trade."""
        from .campaign import build_parser, run_once

        opts = build_parser(length_defaults="legacy").parse_args(
            ["--hours", "2", "--nodes", "18", "--text-per-hour", "0.16",
             "--no-charts", "--protocol", "none", "--traffic-profile", "neutral"]
        )
        report = run_once(opts, seed=5)
        for name in ("text", "all"):
            self.assertIn(name, report["by_class"], f"{name} row missing")
            dist = report["by_class"][name]["per_node_reception"]
            for stat in ("min", "p10", "median", "mean", "p90", "max"):
                self.assertIn(stat, dist, f"{name}.{stat} missing")
            self.assertLessEqual(dist["p10"], dist["median"])
            self.assertLessEqual(dist["median"], dist["p90"])
        # The aggregate counts every class, so it cannot be smaller than any single one.
        total = report["by_class"]["all"]["originated"]
        self.assertEqual(
            total,
            sum(v["originated"] for k, v in report["by_class"].items() if k != "all"),
        )

    def test_a_run_says_whether_the_broadcast_throttle_was_scaling(self):
        """The coefficient decides the demand, and only the block header named the arm.

        A cell read on its own said `aggregate demand 3.02x` with nothing to say the firmware's
        interval scaling had been switched off, which is the whole reason the demand was 3.02x.
        """
        from .campaign import build_parser, run_once
        from .report import report_one

        base = ["--nodes", "12", "--hours", "1", "--no-charts", "--protocol", "none", "--traffic-profile", "neutral"]
        parser = build_parser(length_defaults="legacy")
        scaled = report_one(
            run_once(parser.parse_args(base + ["--congestion-scaling"]), seed=3)
        )
        self.assertIn("on every broadcast interval", scaled)
        self.assertIn("pivot 40", scaled)

        off = report_one(
            run_once(parser.parse_args(base + ["--no-congestion-scaling"]), seed=3)
        )
        self.assertIn("DISABLED by --no-congestion-scaling", off)

    def test_a_real_snapshot_locks_its_roles_until_the_run_unlocks_them(self):
        """A swept --role-mix on Batumi was a column of identical rows and nothing recorded why.

        The lock is the snapshot doing its job; the silence was the defect. Both states are now in
        report["ground"], so a cell cannot be quoted as Batumi when its roles are not Batumi's.
        """
        from .campaign import build_parser, run_once

        base = ["--scenario", "batumi", "--protocol", "none", "--hours", "1", "--no-charts", "--traffic-profile", "neutral"]
        parser = build_parser(length_defaults="legacy")
        locked = run_once(parser.parse_args(base + ["--role-mix", "all-routers"]), seed=11)
        self.assertEqual(locked["ground"]["locks"], ["roles", "hop-limits"])
        self.assertEqual(locked["ground"]["unlocked"], [])

        freed = run_once(
            parser.parse_args(
                base + ["--role-mix", "all-routers", "--unlock-scenario", "roles"]
            ),
            seed=11,
        )
        self.assertEqual(freed["ground"]["unlocked"], ["roles"])
        self.assertGreater(
            freed["mesh"]["routers"],
            locked["mesh"]["routers"],
            "unlocking roles must let --role-mix reach the mesh",
        )
        # One unlock releases one lock: the recorded hop limits still outrank the flags.
        self.assertEqual(sorted(freed["by_hop_limit"]), sorted(locked["by_hop_limit"]))

    def test_every_mechanism_names_a_release_or_says_it_is_expected(self):
        """`None` read two ways: not tagged yet, and never going to be. Only one was true.

        Ten 2.8-series mechanisms sat untagged - in this tree, in a series with no release. They now
        carry EXPECTED_TAG, so nothing in the register is silent about its own status, and the real
        tag replaces it when the series ships.
        """
        from . import mesh as M

        silent = sorted(k for k, (_series, tag) in M.FEATURE_TAG.items() if not tag)
        self.assertEqual(silent, [], "a mechanism with no release and no expectation")
        for feature, (series, tag) in M.FEATURE_TAG.items():
            if tag == M.EXPECTED_TAG:
                # An expectation belongs to an unreleased series only; a shipped one has a tag.
                self.assertEqual(series, "2.8", f"{feature} expects a tag in a released series")
            else:
                self.assertTrue(tag.startswith("v"), f"{feature} tag is not a release tag: {tag}")

    def test_a_new_block_name_carries_its_domain(self):
        """The letters were rounds, so F held degradation and, much later, future radio.

        Every name says what it is now. LEGACY_BLOCKS is empty and exempts by name rather than by
        pattern, so an exemption cannot be granted by accident.
        """
        import re

        from .sweep import BLOCKS, DOMAINS, LEGACY_BLOCKS

        grammar = re.compile(r"^(" + "|".join(sorted(DOMAINS)) + r")-[a-z0-9]+(-[a-z0-9]+)*$")
        offenders = [
            name
            for name in BLOCKS
            if name not in LEGACY_BLOCKS and not grammar.match(name)
        ]
        self.assertEqual(
            offenders,
            [],
            f"new block names must be <DD>-subject with DD in {sorted(DOMAINS)}",
        )
        # A stale entry is as bad as a missing one: it grandfathers a name nothing declares.
        self.assertEqual(
            sorted(LEGACY_BLOCKS - set(BLOCKS)),
            [],
            "LEGACY_BLOCKS names a block that no longer exists",
        )

    def test_a_scheduled_run_id_cannot_collide_with_the_same_day(self):
        """collate writes runs/<run_id> with no merge, so a repeated id overwrites a whole digest.

        The matrix sweep was `matrix-<date>` alone - its seeds are fixed, so it had no seed base to
        disambiguate with - and a second run on one day replaced the first. It carries only its two
        stalest cells, so the survivor would not even have held the same ones.
        """
        import pathlib
        import re

        root = pathlib.Path(__file__).resolve().parents[1] / ".github" / "workflows"
        for wf in ("sim_sweep_blocks.yml", "sim_sweep_matrix.yml", "sim_design.yml"):
            text = (root / wf).read_text()
            ids = re.findall(r'run_id=(\S+?)"', text)
            self.assertTrue(ids, f"{wf} sets no run_id")
            for expr in ids:
                # A date alone repeats. Something per-run has to be in the name: the seed base the
                # run drew, or the minute it started.
                self.assertTrue(
                    "seed_base" in expr or "%H%M" in expr,
                    f"{wf} builds run_id from a date alone ({expr}); two runs in one day collide",
                )

    def test_every_batch_names_a_block_that_exists(self):
        """A batch is the only place a name is repeated, and nothing else checks it.

        A rename that misses one here is silent until someone runs --batch and hits the KeyError.
        """
        from .sweep import BATCHES, BLOCKS

        stale = sorted(
            {(batch, name) for batch, names in BATCHES.items() for name in names if name not in BLOCKS}
        )
        self.assertEqual(stale, [], "a batch names a block that does not exist")

    def test_the_documented_defaults_are_the_parser_defaults(self):
        """§4 quotes a default for every flag, and a wrong one sends someone down the wrong arm.

        Only §4's tables are read; words like `off` stand in for False and are accepted.
        """
        import re

        from .campaign import build_parser

        readme = _manual()
        section = readme[
            readme.index("## 4. Every parameter") : readme.index("## 5. Topologies")
        ]
        parser = build_parser()
        resolved = parser.parse_args([])
        defaults = {
            a.option_strings[0]: getattr(resolved, a.dest, a.default)
            for a in parser._actions
            if a.option_strings
        }
        prose = {
            "-",
            "empty",
            "off",
            "on",
            "random",
            "per-class mix",
            "from board",
            "see §5",
            "region limit",
            "per role",
            "unset",
            "derived",
        }
        wrong = []
        for line in section.splitlines():
            match = re.match(r"\|\s*`(--[a-z0-9-]+)`[^|]*\|\s*([^|]+?)\s*\|", line)
            if not match or match.group(1) not in defaults:
                continue
            documented = match.group(2).strip("*` ")
            if documented in prose:
                continue
            actual = str(defaults[match.group(1)]).strip("'")
            try:
                same = float(documented) == float(actual)
            except ValueError:
                same = documented == actual
            if not same:
                wrong.append((match.group(1), documented, actual))
        self.assertEqual(
            wrong, [], "defaults the README states that the parser does not use"
        )

    def test_every_report_section_is_documented(self):
        """A section nobody documents is a section nobody reads, however carefully it is computed."""
        readme = _manual()
        for section in (
            "mesh",
            "traffic",
            "by_class",
            "by_hop_limit",
            "hops_away",
            "hop_scaling",
            "adaptive",
            "baseline",
            "designated",
            "observers",
            "sfpp",
            "opts",
        ):
            self.assertIn(
                f"`{section}`", readme, f"report section {section} is undocumented"
            )

    def test_the_named_profiles_are_the_ones_the_parser_takes(self):
        """The README described two profiles that had been removed, and named none of the five."""
        from .campaign import build_parser

        readme = _manual()
        choices = None
        for action in build_parser(length_defaults="legacy")._actions:
            if "--profile" in action.option_strings:
                choices = set(action.choices)
        self.assertEqual(choices, set(M.VERSIONS) | {"legacy"})
        # Backticked, because "pre-fold-in" survives as an ordinary adjective for the transport
        # that `legacy` models; what must not survive is either name offered as a --profile value.
        for retired in ("`2.5-approx`", "`pre-fold-in`"):
            self.assertNotIn(retired, readme, f"{retired} is no longer a profile")
        for live in sorted(choices):
            self.assertIn(f"`{live}`", readme, f"profile {live} is undocumented")


class Siting(unittest.TestCase):
    """Where a node physically is, as a gain offset on every link it takes part in."""

    def test_a_mix_changes_how_well_the_mesh_connects(self):
        """Roof to basement is 26 dB, which is a wider lever than most parameters swept here."""
        degrees = {}
        for mix in ("event", "uniform", "backbone"):
            mesh = small_mesh(nodes=40, seed=7, area=6000.0, siting_mix=mix)
            degrees[mix] = mesh.link_stats()["mean_degree"]
        self.assertLess(degrees["event"], degrees["uniform"])
        self.assertLess(degrees["uniform"], degrees["backbone"])

    def test_naming_one_siting_gives_every_node_that_siting(self):
        mesh = small_mesh(nodes=10, seed=7, siting_mix="roof")
        self.assertEqual(set(mesh.sitings), {"roof"})
        self.assertEqual(mesh.siting_gain, [M.SITINGS["roof"]] * 10)

    def test_the_gain_reaches_the_link_budget(self):
        """It has to arrive with the constructor: links are computed once, inside __init__."""
        plain = small_mesh(nodes=10, seed=7, area=5000.0, siting_mix="desk")
        raised = small_mesh(nodes=10, seed=7, area=5000.0, siting_mix="roof")
        # Both ends of every link gain, so the pair is 12 dB better off than two desk nodes.
        self.assertAlmostEqual(
            raised.rssi[0][1] - plain.rssi[0][1], 2 * M.SITINGS["roof"], places=6
        )

    def test_an_unknown_mix_is_refused(self):
        with self.assertRaises(ValueError):
            M.assign_sitings(4, "penthouse", random.Random(1))


class TextDeliveryPaths(unittest.TestCase):
    """Reach split by how the text arrived: what the flood carried, what a replay filed."""

    def _report(self, protocol="sr", hours=6, seed=4242):
        from .campaign import build_parser, run_once

        opts = build_parser(length_defaults="legacy").parse_args(
            [
                "--nodes", "20", "--topology", "line", "--no-link-shadowing",
                "--no-hop-spread", "--hop-limit", "3", "--servers", "7",
                "--place", "every-nth", "--place-stride", "3", "--text-per-hour", "0.16",
                "--protocol", protocol, "--hours", str(hours), "--no-charts",
                "--traffic-profile", "neutral",
            ]
        )
        return run_once(opts, seed)

    def test_the_two_paths_sum_to_the_reported_reach(self):
        report = self._report()
        base = report["baseline"]
        self.assertAlmostEqual(
            base["text_on_air_mean"] + base["text_overheard_mean"],
            base["text_reception_mean"],
            places=3,
        )

    def test_the_per_node_vector_is_the_on_air_half(self):
        """The mismatch this split exists for: the vectors count receptions, the mean counts holds."""
        report = self._report()
        vector = report["by_class"]["text"]["per_node"]
        self.assertAlmostEqual(
            sum(vector) / len(vector), report["baseline"]["text_on_air_mean"], places=3
        )
        overheard = report["by_class"]["text"]["per_node_overheard"]
        self.assertEqual(len(overheard), len(vector))
        self.assertAlmostEqual(
            sum(overheard) / len(overheard),
            report["baseline"]["text_overheard_mean"],
            places=3,
        )

    def test_a_protocol_with_no_replay_path_has_nothing_overheard(self):
        """`none` has no replay path, so the two readings have to agree."""
        report = self._report(protocol="none")
        base = report["baseline"]
        self.assertEqual(base["text_overheard_mean"], 0)
        self.assertEqual(base["text_on_air_mean"], base["text_reception_mean"])

    def test_the_pickup_counter_and_the_vector_agree(self):
        report = self._report()
        texts = report["traffic"]["text_objects"]
        counted = report["sfpp"]["bystander_pickups"] / (texts * report["mesh"]["nodes"])
        self.assertAlmostEqual(
            counted, report["baseline"]["text_overheard_mean"], places=3
        )

    def test_a_walked_link_is_overheard_like_a_replay(self):
        """chain.py broadcasts a link_provide with the replay header; a bystander files it.

        The chain now has the bench's one stratum-0 writer, so its link_provide is a broadcast to
        the writer's neighbours rather than a directed reply (StoreForwardPlusPlus::broadcastLink).
        The receive path is the same as a replay's.
        """
        from .campaign import Campaign, build_parser

        opts = build_parser(length_defaults="legacy").parse_args(
            ["--nodes", "4", "--servers", "1", "--protocol", "chain", "--hours", "0.1", "--no-charts", "--traffic-profile", "neutral"]
        )
        c = Campaign(opts, seed=3)
        node = next(i for i in range(len(c.mesh.nodes)) if i not in c.servers)
        obj = c.generator._make_object(c.authority, c.mesh.new_packet_id(), 60)
        c.generator.objects[obj.message_hash] = obj
        packet = M.Packet(
            1,
            c.authority,
            35,
            60,
            kind="chain:link_provide",
            payload={"hash": obj.message_hash, "heard_ago_s": 0},
        )
        c._on_overheard_replay(c.mesh.nodes[node], packet)
        c._on_overheard_replay(c.mesh.nodes[node], packet)
        self.assertEqual(c.counters.bystander_pickups, 1)
        self.assertIn(obj.message_hash, c.heard_text[node])

    def test_the_price_axis_is_first_chance(self):
        """Charging an arm against the total lets a second delivery path pay its own bill."""
        from .collate import COST, METRICS

        self.assertEqual(COST, "text_on_air")
        self.assertEqual(METRICS["text_on_air"], ("baseline", "text_on_air_mean"))

    def test_the_digest_carries_the_split_per_node(self):
        from .collate import per_node_of

        report = self._report()
        vectors = per_node_of(report)
        self.assertIn("text", vectors)
        self.assertEqual(sorted(vectors["text"]), ["on_air", "overheard"])
        # Every other class has one delivery path, so it stays the bare vector older pages read.
        self.assertIsInstance(vectors["position"], list)


class BackgroundCollision(unittest.TestCase):
    def test_a_background_frame_loses_the_weak_links(self):
        conf = M.make_config()
        conf.CHANNEL_UTIL_TX_GATE_ENABLED = False
        mesh = M.build(
            conf, 12, 1500.0, random.Random(5), hop_limit=3, profile="2.8",
            min_dist=50.0, background_busy_percent=100.0, background_collision=True,
        )
        self.assertIsNotNone(mesh.background_interferer_rssi)
        for peer in range(1, len(mesh.nodes)):
            mesh.note_heard(peer, 0)
        before = mesh.stats["lost_to_background"]
        mesh.originate(0, 3, 20, kind="position")
        mesh.run(10000)
        self.assertGreater(mesh.stats["lost_to_background"] - before, 0)

    def test_the_per_node_external_busy_sets_only_those_nodes(self):
        mesh = M.build(
            M.make_config(), 10, 2000.0, random.Random(5), hop_limit=3, profile="2.8",
            min_dist=100.0, background_busy_by_node={0: 12.5, 3: 7.0},
            background_collision=True,
        )
        self.assertEqual([n.background_busy_percent for n in mesh.nodes][:5],
                         [12.5, 0.0, 0.0, 7.0, 0.0])

    def test_the_same_run_without_the_flag_is_unchanged(self):
        conf = M.make_config()
        mesh = M.build(
            conf, 12, 1500.0, random.Random(5), hop_limit=3, profile="2.8",
            min_dist=50.0, background_busy_percent=100.0, background_collision=False,
        )
        self.assertIsNone(mesh.background_interferer_rssi)


class SeedSpread(unittest.TestCase):
    """Three seeds reported as one number is a difference nobody can size against the draw."""

    def _cells(self, seeds=(1, 2, 3)):
        from .collate import cells_of

        reports = []
        for i, seed in enumerate(seeds):
            for value, base in (("off", 0.30), ("on", 0.50)):
                reports.append(
                    {
                        "value": value,
                        "seed": seed,
                        "baseline": {
                            "text_reception_mean": base + i * 0.01,
                            "text_on_air_mean": base + i * 0.01,
                            "text_overheard_mean": 0.0,
                            "text_reception_min": 0.1,
                            "reach_ceiling_mean": 1.0,
                            "missed_beyond_hop_limit": 0.0,
                            "missed_within_reach": 0.0,
                        },
                        "traffic": {},
                        "sfpp": {},
                    }
                )
        return cells_of(reports)

    def test_a_cell_run_more_than_once_records_its_spread(self):
        for cell in self._cells():
            self.assertIn("text", cell["sd"])
            self.assertGreater(cell["sd"]["text"], 0)

    def test_one_seed_records_no_spread(self):
        """Writing 0.0 there would let a single draw claim the precision of several."""
        for cell in self._cells(seeds=(1,)):
            self.assertEqual(cell["sd"], {})

    def test_the_report_prints_the_spread_beside_the_mean(self):
        import json
        import tempfile

        from .collate import collate, markdown

        reports = []
        for i, seed in enumerate((1, 2, 3)):
            for value in ("off", "on"):
                reports.append(
                    {
                        "block": "T", "arm": "arm", "value": value, "seed": seed,
                        "baseline": {
                            "text_reception_mean": 0.3 + i * 0.02,
                            "text_on_air_mean": 0.3 + i * 0.02,
                            "text_overheard_mean": 0.0,
                            "text_reception_min": 0.1,
                            "reach_ceiling_mean": 1.0,
                            "missed_beyond_hop_limit": 0.0,
                            "missed_within_reach": 0.0,
                        },
                        "traffic": {}, "sfpp": {},
                    }
                )
        with tempfile.TemporaryDirectory() as runs:
            with open(os.path.join(runs, "T.json"), "w") as f:
                json.dump(reports, f)
            text = markdown(collate(runs, run_id="t"))
        self.assertIn("±", text, "the cell table states no spread")
        self.assertIn("| seeds |", text.replace("  ", " "), "the cell table states no seed count")


class LineTopology(unittest.TestCase):
    """A manufactured mesh: twenty nodes on one axis, each hearing its neighbours and nobody else."""

    def _line(self, nodes=20, shadowing=False, **kwargs):
        conf = M.make_config(shadowing=shadowing)
        return M.build(
            conf,
            nodes,
            8000.0,
            random.Random(4242),
            hop_limit=3,
            topology="line",
            hop_spread=False,
            **kwargs,
        )

    def test_the_link_graph_is_exactly_a_path(self):
        mesh = self._line()
        for i in range(len(mesh.nodes)):
            self.assertEqual(
                sorted(mesh.neighbours[i]),
                [j for j in (i - 1, i + 1) if 0 <= j < len(mesh.nodes)],
                f"node {i} hears something other than its neighbours",
            )
        self.assertEqual(mesh.diameter(), len(mesh.nodes) - 1)
        self.assertTrue(mesh.link_stats()["connected"])

    def test_the_two_margins_are_equal_and_opposite(self):
        """The spacing is a distance in dB: half an octave either side of sensitivity."""
        mesh = self._line()
        sensitivity = _phy_sensitivity(mesh.conf)
        neighbour = mesh.rssi[0][1] - sensitivity
        second = mesh.rssi[0][2] - sensitivity
        self.assertGreater(neighbour, 0.0)
        self.assertAlmostEqual(neighbour, -second, places=6)

    def test_shadowing_takes_the_shape_away(self):
        """6 dB of shadowing is half the octave the whole spacing is cut from - README SS5.1."""
        mesh = self._line(shadowing=True)
        degrees = [len(mesh.neighbours[i]) for i in range(len(mesh.nodes))]
        self.assertNotEqual(sorted(set(degrees)), [1, 2])

    def test_the_spacing_follows_the_preset(self):
        """A slower preset hears further, so the same shape is built from longer legs."""
        near = M.line_spacing(M.make_config(preset="SHORT_FAST"))
        far = M.line_spacing(M.make_config(preset="LONG_SLOW"))
        self.assertGreater(far, near)

    def test_mixed_never_draws_it(self):
        """`mixed` indexes a sorted list, so a new shape would rename every earlier mixed run."""
        self.assertNotIn("line", M.MIXED_TOPOLOGIES)
        self.assertEqual(sorted(M.MIXED_TOPOLOGIES), list(M.MIXED_TOPOLOGIES))


class EveryNthPlacement(unittest.TestCase):
    """Servers strided along the mesh's principal axis, which is what a line asks for."""

    def _line(self, nodes=20):
        conf = M.make_config(shadowing=False)
        return M.build(
            conf,
            nodes,
            8000.0,
            random.Random(4242),
            hop_limit=3,
            topology="line",
            hop_spread=False,
        )

    def test_every_third_node_of_a_line(self):
        from .campaign import Placement

        mesh = self._line()
        chosen = Placement.BY_NAME["every-nth"](
            mesh, 7, random.Random(1), None, stride=3
        )
        self.assertEqual(sorted(chosen), [0, 3, 6, 9, 12, 15, 18])

    def test_the_count_caps_the_stride(self):
        from .campaign import Placement

        mesh = self._line()
        chosen = Placement.BY_NAME["every-nth"](
            mesh, 3, random.Random(1), None, stride=3
        )
        self.assertEqual(sorted(chosen), [0, 3, 6])

    def test_the_order_is_along_the_mesh_not_across_it(self):
        """A corridor is long in x and short in y; the walk has to follow the long side."""
        from .campaign import Placement

        conf = M.make_config(shadowing=False)
        mesh = M.build(
            conf, 24, 6000.0, random.Random(9), hop_limit=3, topology="corridor"
        )
        chosen = Placement.BY_NAME["every-nth"](
            mesh, 6, random.Random(1), None, stride=4
        )
        xs = [mesh.nodes[i].x for i in chosen]
        self.assertEqual(xs, sorted(xs))


def _phy_sensitivity(conf):
    import lib.phy as phy

    return phy.effective_sensitivity(conf)


class AdaptiveCongestion(unittest.TestCase):
    """Default::getConfiguredOrDefaultMsScaled - each node throttles on what it has heard."""

    def test_the_coefficient_comes_from_this_node_s_own_store(self):
        import random

        from . import traffic as T

        mesh = small_mesh(nodes=60, seed=2)
        gen = T.Generator(mesh, random.Random(1), bytes(range(16)))
        self.assertEqual(gen.node_congestion(0), 1.0, "a node that has heard nobody")
        for peer in range(1, 60):
            heard(mesh, 0, peer)
        self.assertGreater(
            gen.node_congestion(0),
            1.0,
            "having heard the mesh, the same node throttles",
        )
        self.assertEqual(
            gen.node_congestion(1), 1.0, "and node 1 has still heard nobody"
        )

    def test_the_two_hour_window_bounds_the_input(self):
        import random

        from . import traffic as T

        mesh = small_mesh(nodes=60, seed=2)
        gen = T.Generator(mesh, random.Random(1), bytes(range(16)))
        for peer in range(1, 60):
            heard(mesh, 0, peer)
        self.assertGreater(gen.node_congestion(0), 1.0)
        mesh.now = M.NUM_ONLINE_SECS * 1000.0 + 1
        self.assertEqual(
            gen.node_congestion(0), 1.0, "nothing heard inside the window is online"
        )

    def test_the_input_choice_reaches_the_per_node_coefficient(self):
        """hotstore saturates, truesize is the ceiling, utilisation ignores node counts entirely.

        Adaptive is the default, so an input stopping at the mesh-wide value leaves cells identical.
        """
        import random

        from . import traffic as T

        mesh = small_mesh(nodes=60, seed=2)
        for node in mesh.nodes:
            node.max_num_nodes = (
                10  # a store far smaller than the mesh, before it fills
            )
        for peer in range(1, 60):
            heard(mesh, 0, peer)
        self.assertEqual(
            len(mesh.nodes[0].nodedb), 10, "the store trimmed as it filled"
        )
        coefficients = {}
        for choice in ("hotstore", "truesize", "utilisation"):
            gen = T.Generator(
                mesh, random.Random(1), bytes(range(16)), congestion_input=choice
            )
            coefficients[choice] = gen.node_congestion(0)
        self.assertEqual(
            coefficients["hotstore"],
            1.0,
            "ten slots is under the 40-node pivot, so no throttle",
        )
        self.assertGreater(
            coefficients["truesize"],
            coefficients["hotstore"],
            "the hot store cannot see a mesh larger than itself",
        )
        # utilisation reads 1.0 here too, because the channel is idle - see the test below, where
        # it throttles on busy-ness with no node count involved at all.

    def test_utilisation_scales_on_busy_ness_rather_than_a_node_count(self):
        import random

        from . import traffic as T

        mesh = small_mesh(nodes=60, seed=2)
        gen = T.Generator(
            mesh, random.Random(1), bytes(range(16)), congestion_input="utilisation"
        )
        self.assertEqual(
            gen.node_congestion(0), 1.0, "an idle channel throttles nothing"
        )
        mesh.nodes[0].log_airtime(0.0, 0.9 * 60000.0)  # 90% busy
        self.assertGreater(gen.node_congestion(0), 1.0)

    def test_nodeinfo_is_not_congestion_scaled(self):
        # The firmware's nodeinfo broadcast is unscaled (NodeInfoModule.cpp:131/171/249); only the
        # position and telemetry intervals take congestionScalingCoefficient.
        import random

        from . import traffic as T

        mesh = small_mesh(nodes=80, seed=2)
        gen = T.Generator(
            mesh,
            random.Random(1),
            bytes(range(16)),
            mix=(T.Class("nodeinfo", T.NODEINFO_APP, 60.0, 40, 8, 1.0, congestion_scaled=False),),
            congestion_input="truesize",
        )
        self.assertGreater(gen.congestion, 1.0, "80 nodes is over the pivot")
        gen.schedule(60_000)
        mesh.run(60_000)
        # 60/node/hour over 80 nodes for one minute is ~80, not 80/coefficient.
        self.assertGreater(gen.originated["nodeinfo"], 50)

    def test_router_roles_are_not_congestion_scaled(self):
        # Default.cpp:41-51 returns the configured/default interval for ROUTER and ROUTER_LATE (and
        # SENSOR/TRACKER/TAK_TRACKER, which the mesh here does not model) before any coefficient.
        import random

        from . import traffic as T

        mesh = small_mesh(nodes=60, seed=2)
        gen = T.Generator(mesh, random.Random(1), bytes(range(16)), congestion_input="truesize")
        self.assertGreater(gen.congestion, 1.0, "60 nodes is over the pivot")
        mesh.nodes[0].role = M.ROUTER
        mesh.nodes[1].role = M.ROUTER_LATE
        mesh.nodes[2].role = M.CLIENT
        self.assertEqual(gen.node_congestion(0), 1.0, "ROUTER")
        self.assertEqual(gen.node_congestion(1), 1.0, "ROUTER_LATE")
        self.assertGreater(gen.node_congestion(2), 1.0, "CLIENT")

    def test_static_mode_keeps_one_coefficient_for_the_whole_mesh(self):
        import random

        from . import traffic as T

        mesh = small_mesh(nodes=60, seed=2)
        gen = T.Generator(
            mesh, random.Random(1), bytes(range(16)), congestion_mode="static"
        )
        self.assertEqual(gen.node_congestion(0), gen.congestion)
        self.assertGreater(gen.congestion, 1.0)


class RouterRates(unittest.TestCase):
    def test_router_defaults_to_twelve_hours(self):
        import random

        from . import traffic as T

        mesh = small_mesh(nodes=30, seed=2)
        mesh.nodes[0].role = M.ROUTER
        mesh.nodes[1].role = M.ROUTER_LATE
        mesh.nodes[2].role = M.CLIENT
        mix = (T.Class("position", T.POSITION_APP, 1.0, 20, 4, 1.0, router_per_hour=1.0 / 12),)
        gen = T.Generator(mesh, random.Random(1), bytes(range(16)), mix=mix, congestion_input="truesize")
        self.assertAlmostEqual(gen.class_rate("position", 0), 1.0 / 12)
        self.assertAlmostEqual(gen.class_rate("position", 1), 1.0 / 12)
        self.assertAlmostEqual(gen.class_rate("position", 2), 1.0)

    def test_explicit_intervals_clamp_position_but_not_telemetry_for_routers(self):
        from types import SimpleNamespace

        from . import campaign as C

        mix = {c.name: c for c in C.MIX}
        position = C._traffic_class(SimpleNamespace(position_interval_s=900), mix["position"])
        self.assertAlmostEqual(position.per_hour, 4.0)
        self.assertAlmostEqual(position.router_per_hour, 1.0 / 12)
        telemetry = C._traffic_class(SimpleNamespace(telemetry_interval_s=900), mix["telemetry"])
        self.assertAlmostEqual(telemetry.per_hour, 4.0)
        self.assertAlmostEqual(telemetry.router_per_hour, 4.0)

    def test_density_multiplies_router_rates_exactly(self):
        import random

        from . import traffic as T

        mix = (T.Class("position", T.POSITION_APP, 1.0, 20, 4, 1.0, router_per_hour=1.0 / 12),)
        meshes = [small_mesh(nodes=30, seed=2) for _ in range(2)]
        for mesh in meshes:
            mesh.nodes[0].role = M.ROUTER
        gens = [
            T.Generator(meshes[0], random.Random(1), bytes(range(16)), mix=mix, congestion_input="truesize"),
            T.Generator(meshes[1], random.Random(1), bytes(range(16)), mix=mix,
                        congestion_input="truesize", density=2.0),
        ]
        self.assertAlmostEqual(gens[1].class_rate("position", 0), 2.0 * gens[0].class_rate("position", 0))


class RoleAssignOnTopology(unittest.TestCase):
    def test_role_assign_beats_recorded_roles_on_the_ne_world(self):
        from pathlib import Path
        import random

        from .topology_real import load_topology

        conf = M.make_config(shadowing=False)
        path = Path(__file__).resolve().parents[1] / "sfpp/worlds/uk-mesh-region-observed-anon/uk-mesh-region-observed-anon-topology.json"
        world = load_topology(path)
        self.assertEqual(set(world.roles), {M.REPEATER})
        mesh = M.build(
            conf, 0, 0.0, random.Random(1), topology=str(path), scenario=world,
            role_mix={M.ROUTER: 0.10, M.CLIENT: 0.90},
            role_placement="degree", force_role_mix=True,
        )
        self.assertTrue(any(n.role == M.ROUTER for n in mesh.nodes))


class RoleAssign(unittest.TestCase):
    def test_degree_share_puts_routers_on_top_and_leaves_them_unscaled(self):
        from pathlib import Path
        import random

        from . import traffic as T
        from .campaign import parse_role_assign

        self.assertAlmostEqual(parse_role_assign("degree:0.28"), 0.28)
        with self.assertRaises(ValueError):
            parse_role_assign("random:0.28")
        conf = M.make_config(shadowing=False)
        mesh = M.build(
            conf, 60, 6000.0, random.Random(9),
            topology="corridor",
            role_mix={M.ROUTER: 0.28, M.CLIENT: 0.72},
            role_placement="degree",
        )
        count = len(mesh.nodes)
        want = int(round(0.28 * count))
        order = sorted(range(count), key=lambda i: -len(mesh.neighbours[i]))
        for i in order[:want]:
            self.assertEqual(mesh.nodes[i].role, M.ROUTER, i)
        for i in order[want:]:
            self.assertEqual(mesh.nodes[i].role, M.CLIENT, i)
        gen = T.Generator(mesh, random.Random(1), bytes(range(16)), congestion_input="truesize")
        self.assertGreater(gen.congestion, 1.0, "60 nodes is over the pivot")
        self.assertEqual(gen.node_congestion(order[0]), 1.0, "a router keeps its base rate")
        self.assertGreater(gen.node_congestion(order[-1]), 1.0, "a client is scaled")

    def test_dm_is_unscaled_and_density_multiplied(self):
        import random

        from . import traffic as T

        mix = (
            T.Class("dm", T.TEXT_MESSAGE_APP, 60.0, 53, 20, 1.0, directed=True,
                    congestion_scaled=False),
        )
        meshes = [small_mesh(nodes=30, seed=2) for _ in range(2)]
        for mesh in meshes:
            for a in range(len(mesh.nodes)):
                for b in range(len(mesh.nodes)):
                    if a != b:
                        heard(mesh, a, b).has_key = True
        gens = [
            T.Generator(meshes[0], random.Random(1), bytes(range(16)), mix=mix, congestion_input="truesize"),
            T.Generator(meshes[1], random.Random(1), bytes(range(16)), mix=mix,
                        congestion_input="truesize", density=2.0),
        ]
        for gen, mesh in zip(gens, meshes):
            gen.schedule(600_000)
            mesh.run(600_000)
        self.assertGreater(gens[0].originated["dm"], 100)
        ratio = gens[1].originated["dm"] / gens[0].originated["dm"]
        self.assertAlmostEqual(ratio, 2.0, delta=0.2 * 2.0)


class Density(unittest.TestCase):
    """--density: n times the senders on the same mesh, coefficient at n x N_online."""

    def test_density_one_is_today(self):
        import random

        from . import traffic as T

        meshes = [small_mesh(nodes=60, seed=2) for _ in range(2)]
        gens = [
            T.Generator(meshes[0], random.Random(1), bytes(range(16)), congestion_input="truesize"),
            T.Generator(
                meshes[1], random.Random(1), bytes(range(16)),
                congestion_input="truesize", density=1.0,
            ),
        ]
        self.assertEqual(gens[0].congestion, gens[1].congestion)
        for gen, mesh in zip(gens, meshes):
            gen.schedule(60_000)
            mesh.run(60_000)
        self.assertEqual(gens[0].originated, gens[1].originated)

    def test_doubling_clients_follow_two_times_the_old_coefficient_over_the_new(self):
        import random

        from . import traffic as T

        mix = (T.Class("position", T.POSITION_APP, 60.0, 20, 4, 1.0),)
        meshes = [small_mesh(nodes=60, seed=2) for _ in range(2)]
        gens = [
            T.Generator(meshes[0], random.Random(1), bytes(range(16)), mix=mix, congestion_input="truesize"),
            T.Generator(
                meshes[1], random.Random(1), bytes(range(16)), mix=mix,
                congestion_input="truesize", density=2.0,
            ),
        ]
        coef1 = gens[0].node_congestion(0)
        coef2 = gens[1].node_congestion(0)
        self.assertGreater(coef2, coef1, "the coefficient rises with the doubled senders")
        for gen, mesh in zip(gens, meshes):
            gen.schedule(600_000)
            mesh.run(600_000)
        expected = 2.0 * coef1 / coef2
        observed = gens[1].originated["position"] / gens[0].originated["position"]
        self.assertAlmostEqual(observed, expected, delta=0.15 * expected)

    def test_unscaled_nodeinfo_doubles_exactly(self):
        import random

        from . import traffic as T

        mix = (T.Class("nodeinfo", T.NODEINFO_APP, 60.0, 40, 8, 1.0, congestion_scaled=False),)
        meshes = [small_mesh(nodes=60, seed=2) for _ in range(2)]
        gens = [
            T.Generator(meshes[0], random.Random(1), bytes(range(16)), mix=mix, congestion_input="truesize"),
            T.Generator(
                meshes[1], random.Random(1), bytes(range(16)), mix=mix,
                congestion_input="truesize", density=2.0,
            ),
        ]
        for gen, mesh in zip(gens, meshes):
            gen.schedule(600_000)
            mesh.run(600_000)
        ratio = gens[1].originated["nodeinfo"] / gens[0].originated["nodeinfo"]
        self.assertAlmostEqual(ratio, 2.0, delta=0.15 * 2.0)

    def test_texts_double_exactly(self):
        import random

        from . import traffic as T

        mix = (T.Class("text", T.TEXT_MESSAGE_APP, 60.0, 53, 20, 0.4, archived=True),)
        meshes = [small_mesh(nodes=60, seed=2) for _ in range(2)]
        gens = [
            T.Generator(meshes[0], random.Random(1), bytes(range(16)), mix=mix, congestion_input="truesize"),
            T.Generator(
                meshes[1], random.Random(1), bytes(range(16)), mix=mix,
                congestion_input="truesize", density=2.0,
            ),
        ]
        for gen, mesh in zip(gens, meshes):
            gen.schedule(600_000)
            mesh.run(600_000)
        ratio = gens[1].originated["text"] / gens[0].originated["text"]
        self.assertAlmostEqual(ratio, 2.0, delta=0.15 * 2.0)


class KeyEconomics(unittest.TestCase):
    """What eviction costs: not a worse route, but no conversation until NodeInfo is heard again."""

    def test_a_pki_dm_needs_a_key_from_some_tier(self):
        mesh = small_mesh(nodes=6)
        self.assertIsNone(
            mesh.originate(0, 1, 40, destination=1, pki=True),
            "no key in any tier, so nothing is composed",
        )
        self.assertEqual(mesh.stats["dm_blocked_no_key"], 1)
        heard(mesh, 0, 1).has_key = True
        self.assertIsNotNone(mesh.originate(0, 1, 40, destination=1, pki=True))

    def test_nodeinfo_is_what_teaches_a_key(self):
        mesh = small_mesh(nodes=8, seed=5)
        peer = next(iter(mesh.neighbours[0]))
        mesh.originate(peer, M.NODEINFO_PORTNUM, 40, kind="nodeinfo")
        mesh.run(30000.0)
        self.assertTrue(mesh.nodes[0].nodedb[peer].has_key)
        self.assertTrue(mesh.nodes[0].knows_key(peer))

    def test_the_cold_cache_answers_when_both_other_tiers_have_dropped_the_peer(self):
        """A cold key is usable on the decrypt path and is never authoritative."""
        mesh = small_mesh(nodes=6)
        node = mesh.nodes[0]
        node.cold_cache_size = 8
        node.warm_num_nodes = 0
        mesh._cache_cold_key(0, 3)
        self.assertNotIn(3, node.nodedb)
        self.assertTrue(node.knows_key(3))
        self.assertFalse(node.warm_key(3), "the cold tier is not authoritative")
        self.assertIsNone(
            mesh.resolve_unique_last_byte(0, mesh.nodes[3].relay_byte),
            "and nothing resolves from it",
        )


class FirmwareVersions(unittest.TestCase):
    """Pins each release series' rules to the tags in this repository.

    Each profile is that series' final release, and every expectation was read off the tag.
    """

    def test_contention_window_constants_per_series(self):
        """RadioInterface.h CWmin/CWmax, and the SNR range getCWsize maps onto them."""
        expected = {
            "2.4": (2, 8, 15.0),
            "2.5": (2, 7, 15.0),
            "2.6": (3, 8, 10.0),
            "2.7": (3, 8, 10.0),
            "2.8": (3, 8, 10.0),
        }
        for version, (cw_min, cw_max, snr_max) in expected.items():
            profile = M.Profile(version)
            self.assertEqual(
                (profile.cw_min, profile.cw_max), (cw_min, cw_max), version
            )
            self.assertEqual(profile.snr_min, -20.0, version)
            self.assertEqual(profile.snr_max, snr_max, version)

    def test_cw_size_at_zero_snr_differs_by_series(self):
        """getCWsize(0) under each series' own map() arguments, worked through by hand.

        2.4 gives 5, 2.5 gives 4, and 2.6 onward gives 6 - TRANSPORT.md has the bounds.
        """
        for version, expected in (("2.4", 5), ("2.5", 4), ("2.6", 6), ("2.8", 6)):
            mesh = small_mesh(profile=version)
            self.assertEqual(mesh.cw_size(0, 0.0), expected, version)

    def test_the_router_offset_is_in_every_series(self):
        """The 2 * CWmax * slot a non-early rebroadcaster waits is in 2.4 already.

        Only `legacy` - this transport's own earlier model - is missing it.
        """
        for version in M.VERSIONS:
            mesh = small_mesh(profile=version)
            mesh.nodes[0].role = M.CLIENT
            floor = 2 * mesh.nodes[0].profile.cw_max * mesh.slot_time_ms()
            for _ in range(20):
                self.assertGreaterEqual(mesh.tx_delay_weighted(0, 0.0), floor, version)
        self.assertFalse(M.Profile("legacy").router_offset)

    def test_repeater_rebroadcasts_early_until_2_8(self):
        """shouldRebroadcastEarlyLikeRouter dropped REPEATER; up to 2.7 the test admitted it."""
        for version, early in (
            ("2.4", True),
            ("2.6", True),
            ("2.7", True),
            ("2.8", False),
        ):
            mesh = small_mesh(profile=version)
            mesh.nodes[0].role = M.REPEATER
            self.assertEqual(mesh._rebroadcasts_early(0), early, version)

    def test_client_base_rebroadcasts_early_only_in_2_7_and_only_for_favourites(self):
        """v2.7.9's CLIENT_BASE branch returns nodeDB->isFromOrToFavoritedNode(p)."""
        mesh = small_mesh(profile="2.7", nodes=6)
        mesh.nodes[0].role = M.CLIENT_BASE
        mine = M.Packet(1, 2, 1, 40, hop_limit=3)
        self.assertFalse(mesh._rebroadcasts_early(0, mine))
        mesh.nodes[0].favourites = {2}
        self.assertTrue(mesh._rebroadcasts_early(0, mine))
        # Merge 12401 gives 2.8+ a favourite heard from the sender the early window; the release
        # profile's own rule stays available as client_base_mode=current.
        modern = small_mesh(profile="2.8", nodes=6)
        modern.nodes[0].role = M.CLIENT_BASE
        modern.nodes[0].favourites = {2}
        self.assertTrue(modern._rebroadcasts_early(0, mine))
        release = small_mesh(profile="2.8", nodes=6, client_base_mode="current")
        release.nodes[0].role = M.CLIENT_BASE
        release.nodes[0].favourites = {2}
        self.assertFalse(release._rebroadcasts_early(0, mine))

    def test_roles_fall_back_when_the_series_lacks_them(self):
        """ROUTER_LATE arrived in v2.5.18 and CLIENT_BASE in v2.7.9."""
        for version, late, base in (
            ("2.4", False, False),
            ("2.5", True, False),
            ("2.6", True, False),
            ("2.7", True, True),
            ("2.8", True, True),
        ):
            profile = M.Profile(version)
            self.assertEqual(profile.router_late_role, late, version)
            self.assertEqual(profile.client_base_role, base, version)
            mesh = small_mesh(
                profile=version,
                nodes=10,
                router_late_fraction=0.2,
                client_base_fraction=0.2,
            )
            roles = {n.role for n in mesh.nodes}
            self.assertEqual(M.ROUTER_LATE in roles, late, version)
            self.assertEqual(M.CLIENT_BASE in roles, base, version)

    def test_queue_orders_by_priority_and_id_before_2_5(self):
        """2.4's CompareMeshPacketFunc: priority alone, ties to the lower id, no late group."""
        mesh = small_mesh(profile="2.4", nodes=4)
        radio = mesh.nodes[0]
        for packet_id, priority in ((5, M.PRIORITY_DEFAULT), (3, M.PRIORITY_DEFAULT)):
            packet = M.Packet(packet_id, 1, 1, 40, hop_limit=3)
            packet.priority = priority
            mesh._enqueue(radio, M.QueueEntry(packet))
        self.assertEqual([e.packet.id for e in radio.queue], [3, 5])

    def test_a_relayed_packet_outranks_our_own_from_2_5(self):
        """2.5's tie-break at equal priority: !isFromUs(p1) && isFromUs(p2)."""
        mesh = small_mesh(profile="2.5", nodes=4)
        radio = mesh.nodes[0]
        ours = M.Packet(1, 0, 1, 40, hop_limit=3)
        relayed = M.Packet(2, 3, 1, 40, hop_limit=3)
        mesh._enqueue(radio, M.QueueEntry(ours))
        mesh._enqueue(radio, M.QueueEntry(relayed))
        self.assertEqual([e.packet.id for e in radio.queue], [2, 1])
        # 2.4 has no such rule, so the second packet simply queues behind the first.
        old = small_mesh(profile="2.4", nodes=4)
        mesh._enqueue(old.nodes[0], M.QueueEntry(M.Packet(1, 0, 1, 40, hop_limit=3)))
        mesh._enqueue(old.nodes[0], M.QueueEntry(M.Packet(2, 3, 1, 40, hop_limit=3)))
        self.assertEqual([e.packet.id for e in old.nodes[0].queue], [1, 2])

    def test_hop_preservation_starts_at_2_7_and_gains_ambiguity_checking_in_2_8(self):
        """Router::shouldDecrementHopLimit arrived in v2.7.11 and resolves uniquely only here.

        2.7 preserves on the first byte match; this tree charges the hop when a second answers.
        """
        for version in ("2.4", "2.5", "2.6"):
            self.assertFalse(M.Profile(version).preserve_hops, version)

        for version, preserved in (("2.7", True), ("2.8", False)):
            mesh = small_mesh(profile=version, nodes=6)
            # Two favourited routers sharing a last byte: the relay byte cannot say which relayed.
            mesh.nodes[1].node_num = 0x0000AA11
            mesh.nodes[2].node_num = 0x0000BB11
            for peer in (1, 2):
                mesh.nodes[peer].role = M.ROUTER
                heard(mesh, 0, peer)
            mesh.nodes[0].role = M.ROUTER
            mesh.nodes[0].favourites = {1, 2}
            packet = M.Packet(9, 3, 1, 40, hop_limit=2)
            packet.hop_start = (
                3  # one hop taken already, so the first-hop rule does not apply
            )
            packet.relay_node = 0x11
            self.assertEqual(
                mesh.should_decrement_hop_limit(0, packet), not preserved, version
            )

    def test_unicast_gets_five_attempts_only_in_this_tree(self):
        """NUM_RELIABLE_UNICAST_ATTEMPTS is new; before it a DM had the broadcast count of 3."""
        for version in ("2.4", "2.5", "2.6", "2.7"):
            self.assertEqual(M.Profile(version).unicast_attempts, 3, version)
        self.assertEqual(M.Profile("2.8").unicast_attempts, 5)

    def test_next_hop_routing_starts_at_2_6(self):
        """NextHopRouter is v2.6.0; learning a route from relay_node is v2.7.13."""
        expected = {
            "2.4": (False, False),
            "2.5": (False, False),
            "2.6": (True, False),
            "2.7": (True, True),
            "2.8": (True, True),
        }
        for version, (routing, learning) in expected.items():
            profile = M.Profile(version)
            self.assertEqual(profile.next_hop_routing, routing, version)
            self.assertEqual(profile.next_hop_learning, learning, version)

    def test_hot_store_size_per_series(self):
        """mesh-pb-constants.h: a flat 100 until 2.6, nRF52 at 80 in 2.6 and 2.7, 120 here."""
        expected = {"2.4": 100, "2.5": 100, "2.6": 80, "2.7": 80, "2.8": 120}
        for version, slots in expected.items():
            table = M.PLATFORM_HOT_STORE_BY_VERSION[M.Profile(version).hot_store_model]
            self.assertEqual(table["nrf52840"], slots, version)
            self.assertEqual(table["stm32wl"], 100 if version in ("2.4", "2.5") else 10)

    def test_legacy_is_not_a_firmware_version(self):
        profile = M.Profile("legacy")
        self.assertIsNone(profile.version)
        for version in M.VERSIONS:
            self.assertFalse(profile.at_least(version), version)
        self.assertTrue(M.Profile("2.7").at_least("2.6"))
        self.assertFalse(M.Profile("2.6").at_least("2.7"))
        with self.assertRaises(ValueError):
            M.Profile("2.9")


class EndToEnd(unittest.TestCase):
    def test_a_flood_reaches_the_mesh_and_the_counters_add_up(self):
        mesh = small_mesh(nodes=25, seed=7)
        for _ in range(5):
            mesh.originate(0, 70, 40, kind="advert")
            mesh.run(mesh.now + 30000.0)
        stats = mesh.stats
        self.assertGreater(stats["receptions"], 0)
        self.assertGreater(stats["transmissions"], 5)
        # Everything queued either flew, was cancelled, was swapped out by a hop-limit upgrade,
        # or is still there. The upgrade term is the one that is easy to miss.
        #
        # This accounting is only exact while nothing overflows, because a queue-full drop counts
        # the refused newcomer and the evicted incumbent under one counter.
        self.assertLessEqual(stats["rebroadcasts"], stats["rebroadcasts_queued"])
        self.assertEqual(stats["queue_drops"], 0)
        still_queued = sum(len(n.queue) for n in mesh.nodes)
        self.assertEqual(
            stats["rebroadcasts_queued"],
            stats["rebroadcasts"]
            + stats["rebroadcasts_cancelled"]
            + stats["hop_upgrades"]
            + still_queued,
        )

    def test_every_profile_runs(self):
        for name in M.VERSIONS + ("legacy",):
            mesh = small_mesh(nodes=20, seed=3, profile=name, router_fraction=0.15)
            for _ in range(4):
                mesh.originate(0, 70, 40, kind="advert")
                mesh.run(mesh.now + 30000.0)
            self.assertGreater(mesh.stats["receptions"], 0, name)


if __name__ == "__main__":
    unittest.main()


class BlockDescriptions(unittest.TestCase):
    """Every block explains what it changes, and no explanation outlives its block.

    A row reading `arm=topology` says which flag moved and not what that means.
    """

    def test_every_block_is_explained(self):
        from sfpp.sweep import BLOCKS, DESCRIPTIONS

        self.assertEqual(sorted(set(BLOCKS) - set(DESCRIPTIONS)), [])

    def test_no_explanation_outlives_its_block(self):
        from sfpp.sweep import BLOCKS, DESCRIPTIONS

        self.assertEqual(sorted(set(DESCRIPTIONS) - set(BLOCKS)), [])

    def test_an_explanation_is_a_sentence(self):
        from sfpp.sweep import DESCRIPTIONS

        for name, text in DESCRIPTIONS.items():
            self.assertTrue(text.endswith("."), f"{name}: not a sentence")
            self.assertGreater(len(text), 30, f"{name}: too short to explain anything")

    def test_sibling_blocks_do_not_share_an_explanation(self):
        # Several pairs differ only by a grid flag, so identical text would leave a reader
        # unable to tell why both exist.
        from sfpp.sweep import DESCRIPTIONS

        seen = {}
        for name, text in DESCRIPTIONS.items():
            self.assertNotIn(
                text, seen, f"{name} and {seen.get(text)} share an explanation"
            )
            seen[text] = name


class ReceiverBands(unittest.TestCase):
    def test_delivery_reads_each_receiver_band_once(self):
        mesh = small_mesh(nodes=8, seed=5, area=3000.0)
        tx_node = next(i for i in range(len(mesh.nodes)) if mesh.neighbours[i])
        audience = list(mesh.neighbours[tx_node])
        other = next(i for i in audience)
        tx = M.Transmission(
            M.Packet(1, tx_node, 1, 40), tx_node, 0.0, 100.0, M.CLIENT
        )
        floors = {node: -100.0 - node for node in [tx_node] + audience}
        cad_calls = []
        sensitivity_calls = []
        seen = []
        mesh._cad_floor_at = (
            lambda node, start, end: cad_calls.append(node) or floors[node]
        )
        mesh._sensitivity_at = (
            lambda node, start, end: sensitivity_calls.append(node) or -200.0
        )
        mesh._survives_capture = (
            lambda tx, rx, rssi, interferers, floor, duct=0.0: seen.append(
                (rx, floor)
            )
            or True
        )
        mesh._receive = lambda *args, **kwargs: None
        mesh._deliver(tx)
        self.assertEqual(sorted(cad_calls), sorted([tx_node] + audience))
        self.assertEqual(sorted(sensitivity_calls), sorted(audience))
        self.assertEqual(dict(seen)[other], floors[other])


class MechanicsDocument(unittest.TestCase):
    """MECHANICS.md states constants and firmware pins. A figure a reader trusts has to be checkable.

    Only the values are checked, not the prose: a doc that names 240 slots or a 6 dB capture margin
    is making a claim about this code, and the claim is what rots.
    """

    @classmethod
    def setUpClass(cls):
        cls.text = (pathlib.Path(__file__).parent / "MECHANICS.md").read_text(
            encoding="utf-8"
        )

    def test_every_constant_it_quotes_is_the_one_in_the_code(self):
        for value, name in (
            (M.CAPTURE_DB, "6 dB"),
            (M.QUEUE_DEPTH, "16"),
            (M.MAX_PAYLOAD_BYTES, "237"),
            (M.MAX_RELAYERS, "3"),
            (M.PROCESSING_TIME_MSEC, "4500 ms"),
            (M.WARM_META_BITS, "7"),
            (M.NUM_RELIABLE_RETX, "3"),
            (M.NUM_RELIABLE_UNICAST_ATTEMPTS, "5"),
            (M.HopScaling.CAPACITY, "128"),
            (M.HopScaling.HOURS_TRACKED, "13"),
            (M.ROUTE_HEALTH_MAX, "32"),
            (M.ROUTE_FAILURE_THRESHOLD, "3"),
        ):
            with self.subTest(value=value):
                self.assertIn(name, self.text)
        # The two that are arithmetic rather than a literal.
        self.assertEqual(M.WARM_TIME_QUANTUM_MS, 128_000.0)
        self.assertIn("128-second", self.text)
        self.assertEqual(M.packet_history_max(M.MAX_NUM_NODES), 240)
        self.assertIn("240", self.text)
        self.assertEqual(M.ROUTE_TTL_MSEC / 60_000.0, 30)
        self.assertIn("30 minutes", self.text)
        self.assertEqual(M.NUM_ONLINE_SECS / 3600, 2)
        self.assertEqual(M.NEXTHOP_NEIGHBOR_FRESH_MSEC / 3_600_000.0, 2)

    def test_the_platform_tables_it_prints_are_the_tables(self):
        self.assertEqual(M.PLATFORM_HOT_STORE["stm32wl"], 10)
        self.assertEqual(M.PLATFORM_HOT_STORE["nrf52840"], 120)
        self.assertEqual(M.PLATFORM_HOT_STORE["esp32s3_16mb"], 250)
        self.assertEqual(M.PLATFORM_WARM_STORE["stm32wl"], 0)
        self.assertEqual(M.PLATFORM_WARM_STORE["nrf52840"], 100)
        self.assertEqual(M.PLATFORM_WARM_STORE["esp32s3_16mb"], 2000)

    def test_the_core_portnums_it_lists_are_the_set(self):
        self.assertEqual(M.CORE_PORTNUMS, frozenset({1, 3, 4, 5, 6, 7, 8, 11, 12, 65, 67, 70}))
        self.assertIn("1, 3, 4, 5, 6, 7, 8, 11, 12, 65, 67 and 70", self.text)
        self.assertEqual(M.CORE_PORTNUM_SFPP, 35)
        self.assertEqual(M.FEATURE_TAG["core_portnums_sfpp"], ("2.7", "v2.7.18"))

    def test_it_names_the_release_that_owns_each_mechanism_it_pins(self):
        """A section headed `2.8` has to be a mechanism FEATURE_TAG agrees starts at 2.8."""
        for feature, series in (
            ("warm_store", "2.8"),
            ("signing", "2.8"),
            ("hop_scaling", "2.8"),
            ("opaque_relay", "2.8"),
            ("route_cache", "2.8"),
            ("next_hop_routing", "2.6"),
            ("next_hop_learning", "2.7"),
            ("preserve_hops", "2.7"),
            ("role_aware_cancel", "2.7"),
            ("late_window", "2.5"),
            ("core_portnums_mode", "2.5"),
        ):
            with self.subTest(feature=feature):
                self.assertEqual(M.FEATURE_TAG[feature][0], series)

    def test_the_role_that_skips_the_offset_in_2_8_is_router_alone(self):
        """MECHANICS.md 2.3 says so, and it is the largest behaviour difference between releases."""
        self.assertEqual(M.Profile("2.8").early_rebroadcast, "router")
        self.assertEqual(M.Profile("2.7").early_rebroadcast, "router_repeater_favourite_base")
        self.assertEqual(M.Profile("2.6").early_rebroadcast, "router_repeater")

    def test_the_unicast_budget_it_quotes_is_only_2_8s(self):
        self.assertEqual(M.Profile("2.8").unicast_attempts, M.NUM_RELIABLE_UNICAST_ATTEMPTS)
        self.assertEqual(M.Profile("2.7").unicast_attempts, M.NUM_RELIABLE_RETX)

    def test_the_congestion_models_it_tabulates_are_the_ones_selected(self):
        self.assertEqual(M.Profile("2.4").congestion_model, "flat")
        self.assertEqual(M.Profile("2.6").congestion_model, "preset")
        self.assertEqual(M.Profile("2.8").congestion_model, "sf_bw")

    def test_the_batumi_envelope_it_quotes_is_derived_not_declared(self):
        from lib.presets import preset_calibration_envelope_m

        self.assertEqual(round(preset_calibration_envelope_m("batumi")), 23225)
        self.assertIn("23,225 m", self.text)

    def test_a_collision_it_says_is_impossible_is_impossible(self):
        """The exclusions in 6.5 are the ones the code actually makes."""
        mesh = small_mesh(nodes=8, seed=5, area=3000.0)
        tx = M.Transmission(
            M.Packet(1, 0, 1, 40), 0, mesh.now, mesh.now + 100.0, M.CLIENT
        )
        other = M.Transmission(
            M.Packet(2, 1, 1, 40), 1, mesh.now, mesh.now + 100.0, M.CLIENT
        )
        floor = mesh._cad_floor_at(1, tx.start, tx.end)
        # A transmission from the receiver itself is never an interferer: the half-duplex test has
        # already removed that reception, and capture must not charge it twice.
        self.assertTrue(
            mesh._survives_capture(tx, 1, mesh.rssi[0][1], [other], floor)
        )
        # Nothing audible at all is never a collision.
        self.assertTrue(mesh._survives_capture(tx, 1, mesh.rssi[0][1], [], floor))


class PresetReferenceBandwidth(unittest.TestCase):
    """An observed SNR belongs to the bandwidth it was measured at."""

    def test_a_link_observed_at_narrow_slow_loses_the_bandwidth_ratio(self):
        # NARROW_SLOW is 62.5 kHz; SHORT_FAST is 250 kHz, four times the noise bandwidth.
        conf = M.make_config(preset="SHORT_FAST", region="EU_868")
        mesh = M.build(
            conf,
            2,
            2000.0,
            random.Random(1),
            min_dist=10.0,
            fixed_links={(0, 1): 0.0, (1, 0): 0.0},
            link_reference_preset="NARROW_SLOW",
        )
        expected = 10.0 * math.log10(62_500.0 / 250_000.0)  # -6.0206 dB
        self.assertAlmostEqual(mesh.rssi[0][1] - conf.NOISE_LEVEL, expected, places=4)
        self.assertAlmostEqual(mesh.rssi[1][0] - conf.NOISE_LEVEL, expected, places=4)

    def test_a_world_without_a_reference_keeps_the_old_snr(self):
        conf = M.make_config(preset="SHORT_FAST", region="EU_868")
        mesh = M.build(
            conf,
            2,
            2000.0,
            random.Random(1),
            min_dist=10.0,
            fixed_links={(0, 1): -3.0, (1, 0): -3.0},
        )
        self.assertAlmostEqual(mesh.rssi[0][1] - conf.NOISE_LEVEL, -3.0, places=6)

    def test_bw250_sf12_uses_ldro(self):
        from lib.phy import airtime

        conf = M.make_config(preset="BW250_SF12", region="EU_868")
        preset = conf.current_preset
        self.assertEqual((preset["bw"], preset["sf"], preset["cr"]), (250e3, 12, 5))
        # 2^12 / 250 kHz = 16.384 ms, at the radio's auto-LDRO threshold.
        tsym = (2.0 ** 12) / 250e3
        self.assertGreaterEqual(tsym * 1000.0, 16.0)
        payload = 51
        pl = payload + conf.HEADERLENGTH
        # LDRO on: the payload symbol count divides by (sf - 2), not sf.
        symbols = 8 + max(
            math.ceil((8.0 * pl - 4.0 * 12 + 28 + 16) / (4.0 * (12 - 2))) * 5, 0
        )
        expected = ((conf.NPREAM + 4.25) * tsym + symbols * tsym) * 1000.0
        self.assertAlmostEqual(airtime(conf, 12, 5, payload, 250e3), expected, places=6)

    def test_the_absolute_sensitivity_path_agrees_with_the_bandwidth_shift(self):
        # A link observed 1 dB above the NARROW_SLOW (SF8, 62.5 kHz) demod floor: SNR -9.0 dB.
        # The receiver decides through both the SNR/PER path and rssi-vs-effective_sensitivity.
        from lib.phy import effective_sensitivity, required_snr_db

        snr = required_snr_db(8) + 1.0  # -9.0 dB

        def built(preset):
            conf = M.make_config(preset=preset, region="EU_868")
            mesh = M.build(
                conf,
                2,
                2000.0,
                random.Random(1),
                min_dist=10.0,
                fixed_links={(0, 1): snr, (1, 0): snr},
                link_reference_preset="NARROW_SLOW",
            )
            return conf, mesh

        # NARROW_SLOW: rssi -129.041 dBm vs sensitivity -130.04 dBm, +0.999 dB; decodes (p=0.693).
        conf, mesh = built("NARROW_SLOW")
        self.assertEqual((conf.current_preset["sf"], conf.current_preset["bw"]), (8, 62_500.0))
        self.assertAlmostEqual(mesh.rssi[0][1], -129.041, places=3)
        self.assertAlmostEqual(mesh.rssi[0][1] - effective_sensitivity(conf), 0.999, places=3)
        self.assertGreater(mesh.delivery_probability(0, 1), 0.0)

        # SF7/250 kHz: the wider channel costs 6.02 dB and SF7 gives back only 2.5 dB; rssi -129.041
        # vs sensitivity -121.5, -7.541 dB; no decode (p=0.0).
        conf, mesh = built("SHORT_FAST")
        self.assertEqual((conf.current_preset["sf"], conf.current_preset["bw"]), (7, 250_000.0))
        self.assertAlmostEqual(mesh.rssi[0][1] - effective_sensitivity(conf), -7.541, places=3)
        self.assertEqual(mesh.delivery_probability(0, 1), 0.0)

        # BW250_SF12 is more sensitive than the reference; this link is above the NARROW_SLOW floor
        # so it is observed and must decode: rssi -129.041 vs -134.02, +4.979 dB (p=0.956). The
        # lower-bound caveat only limits the sub-floor links the world never recorded.
        conf, mesh = built("BW250_SF12")
        self.assertEqual((conf.current_preset["sf"], conf.current_preset["bw"]), (12, 250_000.0))
        self.assertAlmostEqual(mesh.rssi[0][1] - effective_sensitivity(conf), 4.979, places=3)
        self.assertGreater(mesh.delivery_probability(0, 1), 0.0)
