"""Unseen external channel traffic: deterministic load-only busy time with rx_unseen."""

import json
import random
import tempfile
import unittest
from pathlib import Path

from . import campaign as C
from . import mesh as M


def _busy_ms(node):
    return sum(node.util_ring)


def _cat_ms(node, kind):
    return sum(node.util_cat.get(kind, [0.0]))


def _mesh(scale=0.0, targets=None, seed=1, rx_busy_mode="legacy"):
    conf = M.make_config(preset="MEDIUM_FAST", region="US")
    return M.build(
        conf,
        2,
        2000.0,
        random.Random(seed),
        min_dist=10.0,
        fixed_links={(0, 1): 20.0, (1, 0): 20.0},
        rx_busy_mode=rx_busy_mode,
        unseen_traffic_scale=scale,
        unseen_traffic_targets=targets,
    )


def _tx(packet_id=1, start=0.0, end=100.0, tx_node=0):
    return M.Transmission(
        M.Packet(packet_id, tx_node, M.BROADCAST, 40),
        tx_node,
        start,
        end,
        M.CLIENT,
    )


class UnseenTrafficOptions(unittest.TestCase):
    def test_the_default_is_off_and_the_scale_is_validated(self):
        opts = C.build_parser(length_defaults="legacy").parse_args([])
        self.assertEqual(opts.unseen_traffic_scale, 0.0)
        self.assertIsNone(opts.unseen_traffic_target_file)
        opts = C.build_parser(length_defaults="legacy").parse_args(
            ["--unseen-traffic-scale", "0.5", "--unseen-traffic-target-file", "x.json"]
        )
        self.assertEqual(opts.unseen_traffic_scale, 0.5)
        self.assertEqual(opts.unseen_traffic_target_file, "x.json")
        with self.assertRaises((SystemExit, ValueError)):
            C.build_parser(length_defaults="legacy").parse_args(["--unseen-traffic-scale", "1.5"])
        with self.assertRaises(ValueError):
            _mesh(scale=0.5, targets=None)

    def test_a_target_file_is_loaded_and_validated(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "targets.json"
            path.write_text(json.dumps(
                {"schema": "sfpp-unseen-traffic-targets-v1",
                 "targets": {"0": 2.5, "1": 7.5}}
            ))
            self.assertEqual(C.load_unseen_traffic_targets(path), {0: 2.5, 1: 7.5})
            path.write_text(json.dumps({"targets": {"0": -1.0}}))
            with self.assertRaises(ValueError):
                C.load_unseen_traffic_targets(path)
        with self.assertRaises(ValueError):
            C.validate_unseen_traffic_options(
                C.build_parser(length_defaults="legacy").parse_args(["--unseen-traffic-scale", "0.5"])
            )


class UnseenTrafficLoad(unittest.TestCase):
    def test_legacy_is_unchanged_when_the_dial_is_off(self):
        base = _mesh()
        off = _mesh(scale=0.0, targets={0: 10.0, 1: 10.0})
        for mesh in (base, off):
            mesh._receive = lambda rx, packet, rssi: "received"
            mesh.now = 100.0
            mesh._deliver(_tx())
        self.assertEqual(base.nodes[1].util_cat.keys(), off.nodes[1].util_cat.keys())
        self.assertNotIn("rx_unseen", off.nodes[1].util_cat)
        self.assertEqual(base.stats, off.stats)
        self.assertEqual(_busy_ms(base.nodes[1]), _busy_ms(off.nodes[1]))
        self.assertEqual(
            base.nodes[1].channel_utilization_breakdown(100.0),
            off.nodes[1].channel_utilization_breakdown(100.0),
        )

    def test_the_schedule_is_deterministic(self):
        runs = []
        for _ in range(2):
            mesh = _mesh(scale=0.5, targets={1: 10.0}, seed=4)
            mesh.run(120000.0)
            runs.append(mesh)
        a, b = runs
        self.assertEqual(a.nodes[1].util_ring, b.nodes[1].util_ring)
        self.assertEqual(a.nodes[1].util_cat["rx_unseen"], b.nodes[1].util_cat["rx_unseen"])
        self.assertEqual(a.stats["unseen_traffic_frames"], b.stats["unseen_traffic_frames"])
        self.assertEqual(a.stats["unseen_traffic_charged_ms"], b.stats["unseen_traffic_charged_ms"])
        self.assertEqual(a.nodes[1].sense_until, b.nodes[1].sense_until)

    def test_the_shared_rng_is_not_touched(self):
        mesh = _mesh(scale=1.0, targets={1: 10.0}, seed=2)
        before = mesh.rng.getstate()
        mesh.run(30000.0)
        self.assertEqual(mesh.rng.getstate(), before)
        self.assertGreater(mesh.stats["unseen_traffic_frames"], 0)

    def test_unseen_frames_are_charged_and_hearings_are_unchanged(self):
        received_off = []
        off = _mesh(rx_busy_mode="firmware-split")
        off._receive = lambda rx, packet, rssi: received_off.append(rx) or "received"
        off.at(50.0, lambda: off._deliver(_tx()))
        off.run(20000.0)
        received_on = []
        on = _mesh(scale=1.0, targets={1: 10.0}, rx_busy_mode="firmware-split")
        on._receive = lambda rx, packet, rssi: received_on.append(rx) or "received"
        on.at(50.0, lambda: on._deliver(_tx()))
        on.run(20000.0)
        self.assertEqual(received_off, received_on)
        self.assertEqual(on.stats["transmissions"], off.stats["transmissions"])
        self.assertEqual(on.stats["receptions"], off.stats["receptions"])
        self.assertEqual(on.neighbours, off.neighbours)
        self.assertGreater(_cat_ms(on.nodes[1], "rx_unseen"), 0.0)
        self.assertEqual(
            _busy_ms(on.nodes[1]),
            _cat_ms(on.nodes[1], "rx_unseen") + _cat_ms(on.nodes[1], "rx_first"),
        )
        breakdown = on.nodes[1].channel_utilization_breakdown(20000.0)
        self.assertIn("rx_unseen", breakdown)
        self.assertAlmostEqual(
            breakdown["rx_unseen"],
            _cat_ms(on.nodes[1], "rx_unseen") / 60000.0 * 100.0,
            places=3,
        )

    def test_the_dial_reaches_the_target_rate(self):
        # 10 points over 10 simulated minutes = 60 s of counted busy time, less overlap with
        # anything else (nothing else is transmitting here).
        mesh = _mesh(scale=1.0, targets={1: 10.0})
        mesh.run(600000.0)
        charged = mesh.stats["unseen_traffic_charged_ms"]
        self.assertGreater(charged, 0.95 * 60000.0)
        self.assertLess(charged, 1.05 * 60000.0)

    def test_breakdown_helpers_keep_rx_unseen_only_when_present(self):
        plain = [{"own_tx": 1.0, "rx_first": 0.0, "rx_dup": 0.0, "rx_all": 0.0, "background": 0.0}]
        self.assertNotIn("rx_unseen", C.mean_breakdown(plain))
        with_unseen = [dict(plain[0], rx_unseen=2.0)]
        self.assertAlmostEqual(C.mean_breakdown(with_unseen)["rx_unseen"], 2.0)


if __name__ == "__main__":
    unittest.main()
