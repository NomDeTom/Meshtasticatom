"""Unmeasured sub-noise links: deterministic load-only busy time charged as rx_all."""

import json
import random
import tempfile
import unittest
from pathlib import Path

from . import campaign as C
from . import mesh as M
from . import topology_real as TR

FIT = {"n": 3.0, "intercept": -13.5, "height_a": 0.0, "height_b": 0.0}


def _busy_ms(node):
    return sum(node.util_ring)


def _cat_ms(node, kind):
    return sum(node.util_cat.get(kind, [0.0]))


def _mesh(links=None, enabled=False, density=1.0, fade=2.0, shadow=0.0,
          fit=FIT, seed=1):
    conf = M.make_config(preset="MEDIUM_FAST", region="US")
    return M.build(
        conf,
        3,
        5000.0,
        random.Random(seed),
        min_dist=10.0,
        fixed_links=dict(links or {}),
        unmeasured_links=enabled,
        unmeasured_density=density,
        unmeasured_fade_db=fade,
        unmeasured_shadow_db=shadow,
        unmeasured_path_loss_fit=fit,
    )


def _place(mesh):
    for index, (x, y) in enumerate(((0.0, 0.0), (1000.0, 0.0), (1000.0, 0.0))):
        mesh.nodes[index].x = x
        mesh.nodes[index].y = y
        mesh.nodes[index].antenna_height_m = 1.5
    mesh._init_unmeasured_links()


def _tx(packet_id=1, start=0.0, end=100.0, tx_node=0):
    return M.Transmission(
        M.Packet(packet_id, tx_node, M.BROADCAST, 40),
        tx_node,
        start,
        end,
        M.CLIENT,
    )


class UnmeasuredOptions(unittest.TestCase):
    def test_the_default_is_off_and_the_dials_are_validated(self):
        opts = C.build_parser(length_defaults="legacy").parse_args([])
        self.assertFalse(opts.unmeasured_links)
        self.assertEqual(opts.unmeasured_density, 1.0)
        self.assertEqual(opts.unmeasured_fade_db, 2.0)
        self.assertEqual(opts.unmeasured_shadow_db, M.UNMEASURED_SHADOW_SD_DB)
        opts = C.build_parser(length_defaults="legacy").parse_args([
            "--unmeasured-links", "--unmeasured-density", "0.5",
            "--unmeasured-fade-db", "4", "--unmeasured-shadow-db", "0",
        ])
        self.assertTrue(opts.unmeasured_links)
        self.assertEqual(opts.unmeasured_density, 0.5)
        self.assertEqual(opts.unmeasured_fade_db, 4.0)
        self.assertEqual(opts.unmeasured_shadow_db, 0.0)
        for flag, value in (("--unmeasured-density", "1.5"),
                            ("--unmeasured-fade-db", "-1"),
                            ("--unmeasured-shadow-db", "-1")):
            with self.assertRaises((SystemExit, ValueError)):
                C.build_parser(length_defaults="legacy").parse_args([flag, value])
        with self.assertRaises(ValueError):
            _mesh(enabled=True, fit=None)

    def test_enabled_dial_refuses_dead_density_and_fade_and_records_mode(self):
        parser = C.build_parser(length_defaults="legacy")
        for flag, value in (("--unmeasured-density", "0"),
                            ("--unmeasured-fade-db", "0")):
            opts = parser.parse_args(["--unmeasured-links", flag, value])
            with self.assertRaisesRegex(ValueError, "greater than 0"):
                C.validate_unmeasured_options(opts)
        ok = parser.parse_args([
            "--unmeasured-links", "--unmeasured-density", "1",
            "--unmeasured-fade-db", "2", "--unmeasured-shadow-db", "0"])
        C.validate_unmeasured_options(ok)
        mesh = _mesh(enabled=True)
        self.assertEqual(mesh.unmeasured_mode, "load-only")
        self.assertEqual(mesh.unmeasured_reach_mode, "unimplemented")
        action = next(a for a in parser._actions if a.dest == "unmeasured_links")
        self.assertIn("reach mode is not implemented", action.help.lower())
        spec = json.loads(
            (Path(__file__).resolve().parent / "campaigns" /
             "v43m-load-unmeasured-links.json").read_text())
        self.assertIn("reach mode", spec["decision"].lower())
        self.assertIn("unimplemented", spec["decision"].lower())

    def test_the_topology_path_loss_fit_is_loaded(self):
        world = Path(__file__).resolve().parent / "worlds" / "290_westcoast-v4-3-relays"
        scenario = TR.load_topology(world / "topology.json")
        self.assertAlmostEqual(scenario.path_loss_fit["intercept"], 34.5528, places=3)
        self.assertAlmostEqual(scenario.path_loss_fit["n"], 3.0, places=3)
        self.assertAlmostEqual(scenario.path_loss_fit["height_a"], 3.3582, places=3)
        self.assertAlmostEqual(scenario.path_loss_fit["height_b"], -0.2906, places=3)


class UnmeasuredLinks(unittest.TestCase):
    def test_legacy_is_unchanged_when_the_dial_is_off(self):
        base = _mesh(links={(0, 1): 20.0, (1, 0): 20.0})
        off = _mesh(
            links={(0, 1): 20.0, (1, 0): 20.0},
            enabled=False, density=0.5, fade=4.0, shadow=0.0,
        )
        for mesh in (base, off):
            mesh._receive = lambda rx, packet, rssi: "received"
            mesh.now = 100.0
            mesh._deliver(_tx())
        self.assertEqual(base.stats, off.stats)
        self.assertEqual(base.nodes[2].channel_utilization_breakdown(100.0),
                         off.nodes[2].channel_utilization_breakdown(100.0))
        self.assertEqual(_busy_ms(base.nodes[2]), _busy_ms(off.nodes[2]))

    def test_the_population_and_frames_are_deterministic(self):
        runs = []
        for _ in range(2):
            mesh = _mesh(enabled=True, fade=2.0, shadow=0.0, seed=4)
            _place(mesh)
            for i in range(80):
                start = i * 200.0
                mesh.now = start + 100.0
                mesh._deliver(_tx(packet_id=i + 1, start=start, end=start + 100.0))
            runs.append(mesh)
        a, b = runs
        self.assertEqual(a.nodes[2].util_ring, b.nodes[2].util_ring)
        self.assertEqual(a.nodes[2].util_cat["rx_all"], b.nodes[2].util_cat["rx_all"])
        self.assertEqual(a.stats["unmeasured_link_frames"], b.stats["unmeasured_link_frames"])
        self.assertEqual(a.stats["unmeasured_link_charged_ms"], b.stats["unmeasured_link_charged_ms"])
        self.assertGreater(a.stats["unmeasured_link_frames"], 0)

    def test_the_shared_rng_is_not_touched(self):
        mesh = _mesh(enabled=True, fade=4.0, shadow=0.0, seed=2)
        _place(mesh)
        before = mesh.rng.getstate()
        for i in range(40):
            start = i * 200.0
            mesh.now = start + 100.0
            mesh._deliver(_tx(packet_id=i + 1, start=start, end=start + 100.0))
        self.assertEqual(mesh.rng.getstate(), before)
        self.assertGreater(mesh.stats["unmeasured_link_frames"], 0)

    def test_unmeasured_frames_never_reach_receive_or_change_hearings(self):
        received_off = []
        off = _mesh(links={(0, 1): 20.0, (1, 0): 20.0})
        off._receive = lambda rx, packet, rssi: received_off.append(rx) or "received"
        for i in range(30):
            start = i * 200.0
            off.now = start + 100.0
            off._deliver(_tx(packet_id=i + 1, start=start, end=start + 100.0))
        received_on = []
        on = _mesh(links={(0, 1): 20.0, (1, 0): 20.0},
                   enabled=True, fade=8.0, shadow=0.0)
        _place(on)
        on._receive = lambda rx, packet, rssi: received_on.append(rx) or "received"
        for i in range(30):
            start = i * 200.0
            on.now = start + 100.0
            on._deliver(_tx(packet_id=i + 1, start=start, end=start + 100.0))
        self.assertEqual(received_off, received_on)
        self.assertEqual(on.stats["receptions"], off.stats["receptions"])
        self.assertEqual(on.stats["transmissions"], off.stats["transmissions"])
        self.assertEqual(on.neighbours, off.neighbours)
        self.assertGreater(_cat_ms(on.nodes[2], "rx_all"), 0.0)


class UnmeasuredTargetRate(unittest.TestCase):
    def test_a_pair_just_below_sensitivity_crosses_at_the_fade_probability(self):
        mesh = _mesh(enabled=True, density=1.0, fade=2.0, shadow=0.0, seed=1)
        _place(mesh)
        self.assertTrue(any(rx == 2 for rx, _draw, _p in mesh._unmeasured_by_tx[0]))
        p = next(p for rx, _draw, p in mesh._unmeasured_by_tx[0] if rx == 2)
        # 1.02 dB below the -12.48 dB threshold, 2 dB fade: Phi(-0.51) ~ 0.305.
        self.assertAlmostEqual(p, 0.3049, places=3)


if __name__ == "__main__":
    unittest.main()
