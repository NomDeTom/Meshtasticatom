"""RED first: the six directed classes, the named profiles and the packet-share check."""
import unittest

from sfpp import traffic


class DirectedProfiles(unittest.TestCase):
    def test_broadcast_only_profile_is_directed_off(self):
        mix = traffic.mix_for_profile("broadcast-only")
        self.assertEqual([c.name for c in mix if c.directed and c.per_hour], [])

    def test_the_default_profile_is_the_capture_mix(self):
        mix = traffic.mix_for_profile("default")
        self.assertIn("traceroute", {c.name for c in mix if c.directed})
        self.assertIn("neighbourinfo_nolora", {c.name for c in mix if c.nolora})

    def test_westcoast_profile_has_the_six_classes(self):
        mix = traffic.mix_for_profile("westcoast")
        got = {c.name for c in mix if c.directed and (c.per_hour or c.reply_to)}
        self.assertEqual(got, {"nodeinfo_reply", "neighbourinfo", "pki_dm",
                               "traceroute", "routing_ack", "position_request"})

    def test_eastcoast_profile_directed_share_is_21_5_percent(self):
        shares = traffic.packet_shares(traffic.mix_for_profile("eastcoast"))
        self.assertAlmostEqual(sum(v for k, v in shares.items() if k in traffic.DIRECTED), 0.215, places=2)

    def test_westcoast_directed_share_is_12_2_percent(self):
        shares = traffic.packet_shares(traffic.mix_for_profile("westcoast"))
        self.assertAlmostEqual(sum(v for k, v in shares.items() if k in traffic.DIRECTED), 0.122, places=2)

    def test_westcoast_carries_the_captured_per_role_rates(self):
        cls = next(c for c in traffic.mix_for_profile("westcoast") if c.name == "nodeinfo_reply")
        rates = dict(cls.role_rates)
        self.assertAlmostEqual(rates["CLIENT"], 0.007)
        self.assertAlmostEqual(rates["CLIENT_BASE"], 0.004)
        self.assertAlmostEqual(rates["ROUTER"], 0.019)

    def test_the_generator_uses_the_role_rate(self):
        mesh = _mesh()
        mesh.nodes[0].role = M.ROUTER
        mesh.nodes[1].role = M.CLIENT
        cls = next(c for c in traffic.mix_for_profile("westcoast") if c.name == "nodeinfo_reply")
        gen = traffic.Generator(mesh, random.Random(7), bytes(range(16)), mix=(cls,))
        self.assertAlmostEqual(gen.class_rate("nodeinfo_reply", 0), 0.019)
        self.assertAlmostEqual(gen.class_rate("nodeinfo_reply", 1), 0.007)

    def test_replies_are_caused_by_the_request_not_a_timer(self):
        mix = {c.name: c for c in traffic.mix_for_profile("westcoast")}
        self.assertTrue(mix["nodeinfo_reply"].reply_to)
        self.assertTrue(mix["position_request"].reply_to)
        # per_hour records the captured count for the share check; the trigger is the reply_to.
        self.assertNotEqual(mix["nodeinfo_reply"].reply_to, "timer")


if __name__ == "__main__":
    unittest.main()


import random

from . import campaign as C
from . import mesh as M

HOUR_MS = 3_600_000.0


def _mesh(seed=5):
    return M.build(M.make_config(), 12, 6000.0, random.Random(seed), hop_limit=3, profile="2.8")


def _schedule_one(name, duration_ms=1000 * HOUR_MS):
    """Run one profile class on its own and return every packet it put through originate."""
    mesh = _mesh()
    for peer in range(1, len(mesh.nodes)):
        mesh.note_heard(peer, 0)
    cls = next(c for c in traffic.mix_for_profile("westcoast") if c.name == name)
    gen = traffic.Generator(mesh, random.Random(7), bytes(range(16)), mix=(cls,))
    sent = []
    originate = mesh.originate

    def record(node, portnum, size, **kwargs):
        packet = originate(node, portnum, size, **kwargs)
        if packet is not None:
            sent.append(packet)
        return packet

    mesh.originate = record
    gen.schedule(duration_ms)
    mesh.run(duration_ms)
    return sent, gen


class TriggerWiring(unittest.TestCase):
    def test_traffic_profile_defaults_off(self):
        opts = C.build_parser(length_defaults="legacy").parse_args([])
        self.assertEqual(opts.traffic_profile, "default")

    def test_traffic_profile_names_a_profile(self):
        opts = C.build_parser(length_defaults="legacy").parse_args(["--traffic-profile", "westcoast"])
        self.assertEqual(opts.traffic_profile, "westcoast")

    def test_an_unknown_profile_is_a_parser_error(self):
        with self.assertRaises(SystemExit):
            C.build_parser(length_defaults="legacy").parse_args(["--traffic-profile", "bogus"])

    def test_dm_per_hour_does_not_zero_the_profile_classes(self):
        opts = C.build_parser(length_defaults="legacy").parse_args(
            ["--traffic-profile", "westcoast", "--dm-per-hour", "6"]
        )
        mix = [C._traffic_class(opts, c) for c in traffic.mix_for_profile("westcoast")]
        reply = next(c for c in mix if c.name == "nodeinfo_reply")
        self.assertGreater(reply.per_hour, 0.0)
        dm = next(c for c in C.MIX if c.name == "dm")
        self.assertEqual(C._traffic_class(opts, dm).per_hour, 6.0)

    def test_dm_per_hour_wins_over_a_profile_dm_class_with_zero_node_rates(self):
        """The v4-4 measured profile's dm class carries all-zero node rates; --dm-per-hour must
        still give every DM sender that rate (the void 2026-12-18 DM/ACK control)."""
        opts = C.build_parser(length_defaults="legacy").parse_args(
            ["--traffic-profile", "westcoast-v4-4-relays-measured", "--dm-per-hour", "0.1"]
        )
        profile_dm = next(
            c for c in traffic.mix_for_profile("westcoast-v4-4-relays-measured") if c.name == "dm"
        )
        self.assertTrue(profile_dm.node_rates, "fixture: the profile dm class has node rates")
        dm = C._traffic_class(opts, profile_dm)
        mesh = _mesh()
        gen = traffic.Generator(mesh, random.Random(7), bytes(range(16)), mix=(dm,))
        self.assertTrue(gen.emitters["dm"], "no DM emitter was drawn")
        for node in gen.emitters["dm"]:
            self.assertAlmostEqual(gen.class_rate("dm", node), 0.1)

    def test_a_dm_spec_on_the_v44_profile_generates_dms(self):
        opts = C.build_parser(length_defaults="legacy").parse_args(
            ["--traffic-profile", "westcoast-v4-4-relays-measured", "--dm-per-hour", "0.1"]
        )
        profile_dm = next(
            c for c in traffic.mix_for_profile("westcoast-v4-4-relays-measured") if c.name == "dm"
        )
        mesh = _mesh()
        for node in range(len(mesh.nodes)):
            for peer in range(len(mesh.nodes)):
                if peer != node:
                    mesh.note_heard(peer, node)
                    mesh.nodes[peer].nodedb[node].has_key = True
        gen = traffic.Generator(
            mesh, random.Random(7), bytes(range(16)), mix=(C._traffic_class(opts, profile_dm),)
        )
        sent = []
        originate = mesh.originate

        def record(node, portnum, size, **kwargs):
            packet = originate(node, portnum, size, **kwargs)
            if packet is not None:
                sent.append(packet)
            return packet

        mesh.originate = record
        gen.schedule(100 * HOUR_MS)
        mesh.run(100 * HOUR_MS)
        dms = [p for p in sent if p.kind == "dm"]
        self.assertTrue(dms, "a --dm-per-hour 0.1 run on the v4-4 profile originated no DM")
        self.assertTrue(all(p.want_ack and p.destination != M.BROADCAST for p in dms))

    def test_dm_per_hour_zero_keeps_a_profile_dm_class_node_rates(self):
        opts = C.build_parser(length_defaults="legacy").parse_args([])
        cls = traffic.Class("dm", 1, 0.0, 53, 20, 1.0, directed=True, node_rates=((3, 0.5),))
        self.assertEqual(C._traffic_class(opts, cls).node_rates, ((3, 0.5),))

    def test_traceroute_uses_the_route_discovery_trigger(self):
        sent, _ = _schedule_one("traceroute")
        probes = [p for p in sent if p.portnum == M.TRACEROUTE_PORTNUM]
        self.assertTrue(probes, "no traceroute request was originated")
        self.assertTrue(all(p.route is not None for p in probes))

    def test_position_request_sets_want_response_and_is_addressed(self):
        sent, _ = _schedule_one("position_request")
        requests = [p for p in sent if p.kind == "position_request"]
        self.assertTrue(requests, "no position request was originated")
        self.assertTrue(all(p.want_response for p in requests))
        self.assertTrue(all(p.destination != M.BROADCAST for p in requests))

    def test_nodeinfo_reply_is_requested_not_timer_emitted(self):
        sent, _ = _schedule_one("nodeinfo_reply")
        requests = [p for p in sent if p.kind == "nodeinfo_request"]
        self.assertTrue(requests, "no nodeinfo request was originated")
        self.assertTrue(all(p.want_response for p in requests))
        replies = [p for p in sent if p.kind == "nodeinfo_reply"]
        self.assertTrue(replies, "a delivered request did not cause a reply")
        self.assertLessEqual(len(replies), len(requests), "one reply per request at most")

    def test_neighbour_info_is_a_broadcast_not_a_dm(self):
        sent, _ = _schedule_one("neighbourinfo")
        packets = [p for p in sent if p.portnum == traffic.NEIGHBORINFO_APP]
        self.assertTrue(packets, "no neighbour-info was originated")
        self.assertTrue(all(p.destination == M.BROADCAST for p in packets))

    def test_no_peer_means_no_request_and_no_reply_class_packet(self):
        """A reply class has no timer: with nobody known, the run sends no request or reply."""
        mesh = _mesh()
        cls = [c for c in traffic.mix_for_profile("westcoast")
               if c.name in ("nodeinfo_reply", "position_request", "traceroute")]
        gen = traffic.Generator(mesh, random.Random(7), bytes(range(16)), mix=tuple(cls))
        sent = []
        originate = mesh.originate

        def record(node, portnum, size, **kwargs):
            packet = originate(node, portnum, size, **kwargs)
            if packet is not None:
                sent.append(packet)
            return packet

        mesh.originate = record
        gen.schedule(1000 * HOUR_MS)
        mesh.run(1000 * HOUR_MS)
        self.assertFalse([p for p in sent if p.kind in
                          ("nodeinfo_request", "nodeinfo_reply", "position_request", "traceroute")])

    def test_a_no_lora_packet_is_marked_and_never_rebroadcast(self):
        mesh = _mesh()
        packet = mesh.originate(
            0, M.NEIGHBORINFO_PORTNUM, 42, kind="neighbourinfo_nolora", no_lora=True)
        self.assertIsNotNone(packet)
        self.assertTrue(packet.no_lora)
        self.assertFalse(mesh.is_rebroadcaster(0, packet))

    def test_a_hop_limit_zero_broadcast_is_not_relayed(self):
        mesh = _mesh()
        for peer in range(1, len(mesh.nodes)):
            mesh.note_heard(peer, 0)
        packet = mesh.originate(0, M.NEIGHBORINFO_PORTNUM, 42,
                                kind="neighbourinfo", hop_limit=0, skip_hop_policy=True)
        self.assertEqual(packet.hop_limit, 0)
        mesh.run(1000)
        self.assertEqual(mesh.stats.get("rebroadcasts", 0), 0)

    def test_a_no_lora_packet_reaches_one_observer_and_no_relay(self):
        mesh = _mesh()
        for peer in range(1, len(mesh.nodes)):
            mesh.note_heard(peer, 0)
        mesh.nolora_observers = {1, 2, 3}
        before = mesh.stats["receptions"]
        mesh.originate(0, M.NEIGHBORINFO_PORTNUM, 42,
                       kind="neighbourinfo_nolora", no_lora=True)
        mesh.run(1000)
        self.assertEqual(mesh.stats["receptions"] - before, 1)
        self.assertEqual(mesh.stats.get("rebroadcasts", 0), 0)

    def test_a_nodeinfo_request_causes_a_reply_at_the_addressee(self):
        mesh = _mesh()
        mesh.note_heard(1, 0)
        request = mesh.originate(
            0,
            M.NODEINFO_PORTNUM,
            40,
            kind="nodeinfo_request",
            destination=1,
            want_response=True,
            hop_limit=3,
        )
        reply = mesh._perhaps_nodeinfo_reply(1, request)
        self.assertIsNotNone(reply)
        self.assertEqual(reply.kind, "nodeinfo_reply")
        self.assertEqual(reply.destination, 0)
        self.assertEqual(reply.portnum, M.NODEINFO_PORTNUM)
        self.assertIsNone(mesh._perhaps_nodeinfo_reply(0, request), "the requester is not the addressee")
        self.assertIsNone(mesh._perhaps_nodeinfo_reply(1, reply), "a reply is not re-answered")

    def test_a_position_request_causes_a_reply_at_the_addressee(self):
        mesh = _mesh()
        mesh.note_heard(1, 0)
        request = mesh.originate(
            0,
            traffic.POSITION_APP,
            30,
            kind="position_request",
            destination=1,
            want_response=True,
            hop_limit=3,
        )
        reply = mesh._perhaps_position_reply(1, request)
        self.assertIsNotNone(reply)
        self.assertEqual(reply.kind, "position_reply")
        self.assertEqual(reply.destination, 0)
        self.assertIsNone(mesh._perhaps_position_reply(0, request))
