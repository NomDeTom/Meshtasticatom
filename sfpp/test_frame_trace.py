"""--frame-trace writes one ndjson line per transmission, with an outcome for every listener."""

import io
import json
import random
import unittest

from . import mesh as M


def _mesh(trace):
    rng = random.Random(7)
    conf = M.make_config()
    mesh = M.build(conf, 4, 4000.0, rng, hop_limit=3, frame_trace=trace)
    mesh.neighbours[0] = [1, 2]
    mesh.rssi[0][1] = -50.0
    mesh.rssi[0][2] = -50.0
    return mesh


def _tx(mesh, packet_id=1):
    packet = M.Packet(packet_id, 0, 1, 40, hop_limit=3)
    packet.hop_start = 3
    packet.relay_node = mesh.nodes[0].relay_byte
    return M.Transmission(packet, 0, 0.0, 100.0, M.ROUTER, packet_id)


class Trace(unittest.TestCase):
    def test_one_line_per_transmission_with_each_audience_outcome(self):
        trace = io.StringIO()
        mesh = _mesh(trace)
        mesh._deliver(_tx(mesh))
        lines = trace.getvalue().splitlines()
        self.assertEqual(len(lines), 1)
        row = json.loads(lines[0])
        self.assertEqual(row["tx_node"], 0)
        self.assertEqual(row["origin"], 0)
        self.assertEqual(row["id"], 1)
        self.assertEqual(row["length"], 40)
        self.assertEqual(row["hop"], 0)
        self.assertEqual(row["hop_start"], 3)
        self.assertEqual(row["start"], 0.0)
        self.assertEqual(row["end"], 100.0)
        self.assertEqual(row["audience"], {"1": "received", "2": "received"})

    def test_an_ignored_relay_is_its_own_outcome(self):
        trace = io.StringIO()
        mesh = _mesh(trace)
        mesh.ignore_relays[1] = {mesh.nodes[0].relay_byte}
        mesh._deliver(_tx(mesh, packet_id=2))
        row = json.loads(trace.getvalue().splitlines()[0])
        self.assertEqual(row["audience"]["1"], "ignored_relay")
        self.assertEqual(row["audience"]["2"], "received")

    def test_off_writes_nothing(self):
        trace = io.StringIO()
        mesh = _mesh(None)
        mesh._deliver(_tx(mesh))
        self.assertEqual(trace.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
