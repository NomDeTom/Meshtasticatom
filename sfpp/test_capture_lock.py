"""Consistent receiver lock in the capture predicate: two equal frames cannot both win (bug 16)."""

import itertools
import random
import unittest

from . import campaign as C
from . import mesh as M

RX = 3
FLOOR = -115.0


def _mesh(capture_lock="consistent"):
    conf = M.make_config(preset="MEDIUM_FAST", region="US")
    mesh = M.build(
        conf, 4, 3000.0, random.Random(5), min_dist=10.0,
        capture_lock=capture_lock,
    )
    mesh.neighbours = {0: [RX], 1: [RX], 2: [RX], 3: []}
    mesh.duct_reach = {0: [], 1: [], 2: [], 3: []}
    mesh._cad_floor_at = lambda *a, **k: FLOOR
    mesh._sensitivity_at = lambda *a, **k: -200.0
    mesh._lost_to_phy = lambda *a, **k: False
    return mesh


def _set(mesh, powers):
    for node, rssi in powers.items():
        mesh.rssi[node][RX] = rssi


def _frame(packet_id, tx_node, start, end):
    return M.Transmission(
        M.Packet(packet_id, tx_node, M.BROADCAST, 40),
        tx_node, start, end, M.CLIENT,
    )


def _survives(mesh, tx, order, powers):
    others = [o for o in order if o is not tx]
    rssi = powers[tx.tx_node] + tx.packet.tx_power_delta
    return mesh._survives_capture(tx, RX, rssi, others, FLOOR, 0.0)


def _abc():
    frames = [
        _frame(1, 0, 0.0, 150.0),
        _frame(2, 1, 10.0, 160.0),
        _frame(3, 2, 20.0, 170.0),
    ]
    powers = {0: -105.0, 1: -90.0, 2: -90.0}
    return frames, powers


def _deliver_all(mesh, frames):
    received = []
    mesh._receive = (
        lambda rx, packet, rssi: received.append((rx, packet.id)) or "received"
    )
    mesh.transmissions = sorted(frames, key=lambda f: f.start)
    for frame in sorted(frames, key=lambda f: f.end):
        mesh.now = frame.end
        mesh._deliver(frame)
    return received


class CaptureLockPredicate(unittest.TestCase):
    def test_reviewer_case_has_one_winner_and_b_and_c_never_both_win(self):
        frames, powers = _abc()
        mesh = _mesh()
        _set(mesh, powers)
        a, b, c = frames
        self.assertFalse(_survives(mesh, a, frames, powers))
        self.assertTrue(_survives(mesh, b, frames, powers))
        self.assertFalse(_survives(mesh, c, frames, powers))

    def test_b_and_c_only_has_one_winner(self):
        _, powers = _abc()
        frames = [_frame(2, 1, 10.0, 160.0), _frame(3, 2, 20.0, 170.0)]
        mesh = _mesh()
        _set(mesh, powers)
        self.assertTrue(_survives(mesh, frames[0], frames, powers))
        self.assertFalse(_survives(mesh, frames[1], frames, powers))

    def test_permuted_input_order_gives_the_same_winner(self):
        frames, powers = _abc()
        mesh = _mesh()
        _set(mesh, powers)
        for order in itertools.permutations(frames):
            with self.subTest(order=[f.packet.id for f in order]):
                self.assertTrue(_survives(mesh, frames[1], order, powers))
                self.assertFalse(_survives(mesh, frames[2], order, powers))
                self.assertFalse(_survives(mesh, frames[0], order, powers))

    def test_equal_starts_need_the_capture_margin(self):
        a = _frame(1, 0, 0.0, 100.0)
        b = _frame(2, 1, 0.0, 100.0)
        mesh = _mesh()
        _set(mesh, {0: -90.0, 1: -90.0})
        self.assertFalse(_survives(mesh, a, [a, b], {0: -90.0, 1: -90.0}))
        self.assertFalse(_survives(mesh, b, [b, a], {0: -90.0, 1: -90.0}))
        _set(mesh, {0: -96.0, 1: -90.0})
        self.assertTrue(_survives(mesh, b, [b, a], {0: -96.0, 1: -90.0}))
        self.assertFalse(_survives(mesh, a, [a, b], {0: -96.0, 1: -90.0}))
        _set(mesh, {0: -95.0, 1: -90.0})
        self.assertFalse(_survives(mesh, b, [b, a], {0: -95.0, 1: -90.0}))
        self.assertFalse(_survives(mesh, a, [a, b], {0: -95.0, 1: -90.0}))

    def test_early_strong_incumbent_holds_the_lock(self):
        a = _frame(1, 0, 0.0, 150.0)
        b = _frame(2, 1, 10.0, 160.0)
        powers = {0: -80.0, 1: -90.0}
        mesh = _mesh()
        _set(mesh, powers)
        self.assertTrue(_survives(mesh, a, [a, b], powers))
        self.assertFalse(_survives(mesh, b, [a, b], powers))

    def test_late_strong_challenger_captures_and_the_incumbent_loses(self):
        a = _frame(1, 0, 0.0, 150.0)
        b = _frame(2, 1, 10.0, 160.0)
        powers = {0: -100.0, 1: -90.0}
        mesh = _mesh()
        _set(mesh, powers)
        self.assertTrue(_survives(mesh, b, [a, b], powers))
        self.assertFalse(_survives(mesh, a, [a, b], powers))

    def test_disjoint_frames_both_survive_as_a_positive_control(self):
        a = _frame(1, 0, 0.0, 100.0)
        b = _frame(2, 1, 120.0, 220.0)
        powers = {0: -90.0, 1: -90.0}
        mesh = _mesh()
        _set(mesh, powers)
        self.assertTrue(_survives(mesh, a, [a, b], powers))
        self.assertTrue(_survives(mesh, b, [b, a], powers))

    def test_below_cad_floor_interference_is_ignored(self):
        a = _frame(1, 0, 0.0, 150.0)
        b = _frame(2, 1, 10.0, 160.0)
        powers = {0: FLOOR - 5.0, 1: -90.0}
        mesh = _mesh()
        _set(mesh, powers)
        self.assertTrue(_survives(mesh, b, [a, b], powers))

    def test_power_offsets_are_preserved(self):
        a = _frame(1, 0, 0.0, 150.0)
        b = _frame(2, 1, 10.0, 160.0)
        b.packet.tx_power_delta = -20.0
        powers = {0: -100.0, 1: -90.0}
        mesh = _mesh()
        _set(mesh, powers)
        self.assertTrue(_survives(mesh, a, [a, b], powers))
        self.assertFalse(_survives(mesh, b, [a, b], powers))

    def test_legacy_mode_keeps_the_two_winner_result(self):
        frames, powers = _abc()
        mesh = _mesh(capture_lock="legacy")
        _set(mesh, powers)
        self.assertTrue(_survives(mesh, frames[1], frames, powers))
        self.assertTrue(_survives(mesh, frames[2], frames, powers))

    def test_cli_and_build_accept_the_flag(self):
        opts = C.build_parser(length_defaults="legacy").parse_args([])
        self.assertEqual(opts.capture_lock, "consistent")
        opts = C.build_parser(length_defaults="legacy").parse_args(["--capture-lock", "legacy"])
        self.assertEqual(opts.capture_lock, "legacy")
        self.assertEqual(_mesh().capture_lock, "consistent")
        with self.assertRaises(ValueError):
            _mesh(capture_lock="bogus")


class CaptureLockDelivery(unittest.TestCase):
    def test_reviewer_case_through_delivery_decodes_only_one_of_b_and_c(self):
        frames, powers = _abc()
        mesh = _mesh()
        _set(mesh, powers)
        received = _deliver_all(mesh, frames)
        self.assertEqual(received, [(RX, 2)])
        self.assertEqual(mesh.stats["lost_to_collision"], 2)

    def test_b_and_c_only_through_delivery_decodes_one(self):
        _, powers = _abc()
        frames = [_frame(2, 1, 10.0, 160.0), _frame(3, 2, 20.0, 170.0)]
        mesh = _mesh()
        _set(mesh, powers)
        received = _deliver_all(mesh, frames)
        self.assertEqual(received, [(RX, 2)])

    def test_late_challenger_delivery_switches_winner(self):
        powers = {0: -100.0, 1: -90.0}
        frames = [_frame(1, 0, 0.0, 150.0), _frame(2, 1, 10.0, 160.0)]
        mesh = _mesh()
        _set(mesh, powers)
        self.assertEqual(_deliver_all(mesh, frames), [(RX, 2)])

    def test_disjoint_frames_through_delivery_both_decode(self):
        powers = {0: -90.0, 1: -90.0}
        frames = [_frame(1, 0, 0.0, 100.0), _frame(2, 1, 120.0, 220.0)]
        mesh = _mesh()
        _set(mesh, powers)
        self.assertEqual(sorted(_deliver_all(mesh, frames)), [(RX, 1), (RX, 2)])

    def test_legacy_delivery_still_decodes_both_b_and_c(self):
        frames, powers = _abc()
        mesh = _mesh(capture_lock="legacy")
        _set(mesh, powers)
        received = _deliver_all(mesh, frames)
        self.assertEqual(sorted(received), [(RX, 2), (RX, 3)])


if __name__ == "__main__":
    unittest.main()
