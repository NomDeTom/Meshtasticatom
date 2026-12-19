"""An addressed SF++ frame floods within its hop limit, as the firmware sends it.

The firmware's `sendEnumMessage` sets no `want_ack` and no `request_id`, so `NextHopRouter` learns
no route from SF++ traffic; a frame addressed to a node it has no route for floods like a
broadcast, less the destination. Every expected count below is hand-computed from that rule.
"""

import json
import os
import tempfile
import unittest

from . import campaign as C


def _topology(directory, nodes, links):
    path = os.path.join(directory, "topology.json")
    with open(path, "w", encoding="utf-8") as handle:
        json.dump({"schema": "sfpp-topology-v3", "nodes": nodes, "links": links}, handle)
    return path


def _campaign(directory, nodes, links, *flags):
    args = C.build_parser(length_defaults="legacy").parse_args(
        [
            "--topology-file",
            _topology(directory, nodes, links),
            "--protocol",
            "enum",
            "--preset",
            "SHORT_FAST",
            "--hours",
            "1",
            "--no-charts",
            "--traffic-profile",
            "neutral",
            "--provide-transport",
            "addressed",
            *flags,
        ]
    )
    return C.Campaign(args, 1)


def _line():
    nodes = [
        {
            "index": index,
            "x": index * 100.0,
            "y": 0.0,
            "role": "REPEATER",
            "archive": index == 0,
        }
        for index in range(5)
    ]
    links = [
        {"a": a, "b": b, "snr": 12.0} for a, b in ((0, 1), (1, 2), (2, 3), (3, 4))
    ]
    return nodes, links


def _fork():
    # 0 - 1 - 3 - 4 and 0 - 2 - 3: two disjoint first hops, then one destination and one node
    # beyond it. The branches cannot hear each other, so neither cancels the other's relay.
    nodes = [
        {
            "index": index,
            "x": index * 100.0,
            "y": 0.0,
            "role": "REPEATER",
            "archive": index == 0,
        }
        for index in range(5)
    ]
    links = [
        {"a": a, "b": b, "snr": 12.0} for a, b in ((0, 1), (0, 2), (1, 3), (2, 3), (3, 4))
    ]
    return nodes, links


class AddressedFlood(unittest.TestCase):
    def _run(self, nodes, links, hop_limit):
        directory = tempfile.mkdtemp()
        c = _campaign(directory, nodes, links, "--dm-transport", "flood")
        try:
            # Nothing the campaign scheduled at setup: the frame under test is the only event.
            c.mesh._queue.clear()
            self.assertTrue(
                c._sr_send(
                    0,
                    "sr:item_frame",
                    {"src": 0, "dst": 4},
                    60,
                    dst=4,
                    hop_limit=hop_limit,
                )
            )
            c.mesh.run(600_000.0)
            txs = [
                (t.tx_node, t.packet.hop_limit)
                for t in c.mesh.transmissions
                if t.packet.kind == "sr:item_frame"
            ]
            packet_id = next(
                t.packet.id
                for t in c.mesh.transmissions
                if t.packet.kind == "sr:item_frame"
            )
            received = {
                node.index
                for node in c.mesh.nodes
                if node.index != 0 and packet_id in node.history
            }
            return txs, received
        finally:
            c.close()
            for name in os.listdir(directory):
                os.unlink(os.path.join(directory, name))
            os.rmdir(directory)

    def test_a_line_frame_floods_one_hop_per_relay(self):
        """0-1-2-3-4 at hop limit 2: 0 sends 2, 1 sends 1, 2 sends 0, and stops short of 4."""
        txs, received = self._run(*_line(), hop_limit=2)
        self.assertEqual(txs, [(0, 2), (1, 1), (2, 0)])
        self.assertEqual(received, {1, 2, 3})

    def test_three_hops_reach_the_last_node_in_the_line(self):
        txs, received = self._run(*_line(), hop_limit=3)
        self.assertEqual(txs, [(0, 3), (1, 2), (2, 1), (3, 0)])
        self.assertEqual(received, {1, 2, 3, 4})

    def test_a_zero_hop_limit_is_heard_by_direct_neighbours_only(self):
        txs, received = self._run(*_line(), hop_limit=0)
        self.assertEqual(txs, [(0, 0)])
        self.assertEqual(received, {1})

    def test_a_forked_flood_repeats_once_on_each_branch(self):
        """The destination has hops left but does not repeat, and neither branch hears the other."""
        txs, received = self._run(*_fork(), hop_limit=3)
        self.assertEqual(sorted(txs), [(0, 3), (1, 2), (2, 2)])
        self.assertEqual(received, {1, 2, 3})

    def test_the_destination_is_reached_but_never_repeats(self):
        """At hop 3 the destination has a hop left; it delivers the frame and stays quiet."""
        txs, received = self._run(*_fork(), hop_limit=3)
        self.assertIn(3, received)
        self.assertNotIn(3, [node for node, _ in txs])
        self.assertNotIn(4, received)

    def test_sfpp_flooding_teaches_no_route(self):
        directory = tempfile.mkdtemp()
        c = _campaign(directory, *_line(), "--dm-transport", "flood")
        try:
            c.mesh._queue.clear()
            c._sr_send(
                0, "sr:item_frame", {"src": 0, "dst": 4}, 60, dst=4, hop_limit=3
            )
            c.mesh.run(600_000.0)
            self.assertEqual(c.mesh.stats["next_hop_learned"], 0)
            for node in c.mesh.nodes:
                self.assertEqual(node.route_health, {})
                record = node.nodedb.get(4)
                if record is not None:
                    self.assertEqual(
                        record.next_hop, C.M.NO_NEXT_HOP_PREFERENCE
                    )
        finally:
            c.close()
            for name in os.listdir(directory):
                os.unlink(os.path.join(directory, name))
            os.rmdir(directory)


class Selection(unittest.TestCase):
    def test_hop_by_hop_stays_the_default(self):
        opts = C.build_parser(length_defaults="legacy").parse_args(["--protocol", "enum"])
        self.assertEqual(opts.dm_transport, "hop-by-hop")

    def test_flood_is_selectable_by_name(self):
        opts = C.build_parser(length_defaults="legacy").parse_args(
            ["--protocol", "enum", "--dm-transport", "flood"]
        )
        self.assertEqual(opts.dm_transport, "flood")
