"""Channel utilisation is the union of busy intervals; typed entries are a breakdown, not extra."""

import random
import unittest

from . import campaign as C
from . import mesh as M


def _busy_ms(node):
    return sum(node.util_ring)


def _cat_ms(node, kind):
    return sum(node.util_cat[kind])


def _pair(snr=20.0, **kwargs):
    conf = M.make_config(preset="MEDIUM_FAST", region="US")
    return M.build(
        conf,
        2,
        2000.0,
        random.Random(1),
        min_dist=10.0,
        fixed_links={(0, 1): snr, (1, 0): snr},
        **kwargs,
    )


def _tx(packet_id=1, start=0.0, end=100.0, tx_node=0):
    return M.Transmission(
        M.Packet(packet_id, tx_node, M.BROADCAST, 40),
        tx_node,
        start,
        end,
        M.CLIENT,
    )


def _deliver(mesh, tx):
    mesh.now = tx.end
    mesh._deliver(tx)


class ChannelUtil(unittest.TestCase):
    def test_overlapping_frames_count_once(self):
        ch = M.RadioChannel()
        ch.sense_busy(0.0, 100.0)
        ch.sense_busy(50.0, 150.0)
        self.assertEqual(sum(ch.util_ring), 150.0)

    def test_own_tx_interval_is_in_the_union(self):
        # _deliver charges the transmitter's own interval through sense_busy (mesh.py:4221).
        ch = M.RadioChannel()
        ch.sense_busy(0.0, 100.0)
        self.assertEqual(sum(ch.util_ring), 100.0)

    def test_own_tx_is_not_counted_twice(self):
        ch = M.RadioChannel()
        ch.log_tx_airtime(100.0, 100.0)
        ch.sense_busy(100.0, 200.0)
        self.assertEqual(sum(ch.util_ring), 100.0)

    def test_rx_all_is_not_counted_twice(self):
        ch = M.RadioChannel()
        ch.sense_busy(0.0, 100.0)
        ch.log_airtime(100.0, 100.0, kind="rx_all")
        self.assertEqual(sum(ch.util_ring), 100.0)


class RxBusyOptions(unittest.TestCase):
    def test_the_default_is_legacy_and_the_dial_is_validated(self):
        opts = C.build_parser(length_defaults="legacy").parse_args([])
        self.assertEqual(opts.rx_busy_mode, "legacy")
        self.assertEqual(opts.rx_crc_share, 0.0)
        opts = C.build_parser(length_defaults="legacy").parse_args(
            ["--rx-busy-mode", "firmware-split", "--rx-crc-share", "0.5"]
        )
        self.assertEqual(opts.rx_busy_mode, "firmware-split")
        self.assertEqual(opts.rx_crc_share, 0.5)
        with self.assertRaises((SystemExit, ValueError)):
            C.build_parser(length_defaults="legacy").parse_args(["--rx-crc-share", "1.5"])
        with self.assertRaises(ValueError):
            _pair(rx_busy_mode="firmware-split", rx_crc_share=1.5)
        for argv in (["--rx-busy-mode", "legacy", "--rx-crc-share", "1.0"],
                     ["--rx-crc-share", "0.5"]):
            opts = C.build_parser(length_defaults="legacy").parse_args(argv)
            with self.assertRaisesRegex(ValueError, "inert.*legacy"):
                C.validate_rx_busy_options(opts)
        with self.assertRaisesRegex(ValueError, "inert.*legacy"):
            _pair(rx_busy_mode="legacy", rx_crc_share=0.5)
        C.validate_rx_busy_options(C.build_parser(length_defaults="legacy").parse_args(
            ["--rx-busy-mode", "legacy"]))
        C.validate_rx_busy_options(C.build_parser(length_defaults="legacy").parse_args(
            ["--rx-busy-mode", "firmware-split", "--rx-crc-share", "1.0"]))


class FirmwareSplitBusy(unittest.TestCase):
    def test_a_decoded_reception_charges_tx_and_rx_with_disjoint_categories(self):
        received = []
        mesh = _pair(rx_busy_mode="firmware-split")
        mesh._receive = lambda rx, packet, rssi: received.append(rx) or "received"
        _deliver(mesh, _tx())
        self.assertEqual(received, [1])
        self.assertEqual(_busy_ms(mesh.nodes[0]), 100.0)
        self.assertEqual(_busy_ms(mesh.nodes[1]), 100.0)
        self.assertEqual(_cat_ms(mesh.nodes[0], "own_tx"), 100.0)
        self.assertEqual(_cat_ms(mesh.nodes[1], "rx_first"), 100.0)
        self.assertEqual(_cat_ms(mesh.nodes[1], "rx_dup"), 0.0)
        self.assertEqual(_cat_ms(mesh.nodes[1], "rx_all"), 0.0)
        self.assertEqual(
            sum(_cat_ms(mesh.nodes[1], k)
                for k in ("own_tx", "rx_first", "rx_dup", "rx_all")),
            _busy_ms(mesh.nodes[1]),
        )

    def test_decoded_busy_time_matches_the_legacy_mode(self):
        legacy = _pair()
        split = _pair(rx_busy_mode="firmware-split")
        for mesh in (legacy, split):
            mesh._receive = lambda rx, packet, rssi: "received"
            _deliver(mesh, _tx())
        self.assertEqual(_busy_ms(split.nodes[1]), _busy_ms(legacy.nodes[1]))
        self.assertEqual(_busy_ms(split.nodes[0]), _busy_ms(legacy.nodes[0]))

    def test_first_and_duplicate_decoded_receptions_are_disjoint_categories(self):
        mesh = _pair(rx_busy_mode="firmware-split")
        packet = M.Packet(7, 0, M.BROADCAST, 40)
        for start in (0.0, 200.0):
            _deliver(
                mesh,
                M.Transmission(packet, 0, start, start + 100.0, M.CLIENT),
            )
        self.assertEqual(_cat_ms(mesh.nodes[1], "rx_first"), 100.0)
        self.assertEqual(_cat_ms(mesh.nodes[1], "rx_dup"), 100.0)
        self.assertEqual(_busy_ms(mesh.nodes[1]), 200.0)
        self.assertEqual(_busy_ms(mesh.nodes[0]), 200.0)

    def test_an_availability_failure_is_not_charged_in_firmware_split(self):
        mesh = _pair(
            link_availability={(0, 1): 0.0},
            availability_k=1.0,
            rx_busy_mode="firmware-split",
        )
        received = []
        mesh._receive = lambda rx, packet, rssi: received.append(rx) or "received"
        _deliver(mesh, _tx())
        self.assertEqual(received, [])
        self.assertEqual(_busy_ms(mesh.nodes[1]), 0.0)
        self.assertEqual(_cat_ms(mesh.nodes[1], "rx_all"), 0.0)
        self.assertEqual(_busy_ms(mesh.nodes[0]), 100.0)

    def test_a_sense_only_pair_is_not_charged_in_firmware_split(self):
        conf = M.make_config(preset="MEDIUM_FAST", region="US")
        from lib.phy import effective_cad_threshold, effective_sensitivity

        floor = effective_cad_threshold(conf)
        sensitivity = effective_sensitivity(conf)
        rssi = (floor + sensitivity) / 2.0
        mesh = M.build(
            conf,
            2,
            2000.0,
            random.Random(2),
            min_dist=10.0,
            fixed_links={},
            sense=[(0, 1, rssi)],
            rx_busy_mode="firmware-split",
        )
        mesh._receive = lambda rx, packet, rssi: "received"
        _deliver(mesh, _tx())
        self.assertEqual(_busy_ms(mesh.nodes[1]), 0.0)
        self.assertEqual(_busy_ms(mesh.nodes[0]), 100.0)

    def test_a_frame_below_decode_sensitivity_is_not_charged(self):
        mesh = _pair(rx_busy_mode="firmware-split")
        from lib.phy import effective_sensitivity

        conf = mesh.conf
        mesh.rssi[0][1] = effective_sensitivity(conf) - 1.0
        received = []
        mesh._receive = lambda rx, packet, rssi: received.append(rx) or "received"
        _deliver(mesh, _tx())
        self.assertEqual(received, [])
        self.assertEqual(mesh.stats["lost_to_noise_floor"], 1)
        self.assertEqual(_busy_ms(mesh.nodes[1]), 0.0)
        self.assertEqual(_busy_ms(mesh.nodes[0]), 100.0)

    def test_above_sensitivity_phy_failures_follow_the_crc_share(self):
        def charged(share, trials=100):
            mesh = _pair(rx_busy_mode="firmware-split", rx_crc_share=share)
            mesh._lost_to_phy = lambda *args, **kwargs: True
            for i in range(trials):
                start = i * 200.0
                _deliver(mesh, _tx(packet_id=i + 1, start=start, end=start + 100.0))
            return _busy_ms(mesh.nodes[1]), _cat_ms(mesh.nodes[1], "rx_first")

        zero, decoded = charged(0.0)
        self.assertEqual(zero, 0.0)
        self.assertEqual(decoded, 0.0)
        full, decoded = charged(1.0)
        self.assertEqual(full, 10000.0)
        self.assertEqual(decoded, 0.0)
        half, decoded = charged(0.5)
        self.assertEqual(decoded, 0.0)
        self.assertGreater(half, 3500.0)
        self.assertLess(half, 6500.0)

    def test_the_legacy_mode_still_charges_availability_and_sense_only(self):
        mesh = _pair(link_availability={(0, 1): 0.0}, availability_k=1.0)
        mesh._receive = lambda rx, packet, rssi: "received"
        _deliver(mesh, _tx())
        self.assertEqual(_busy_ms(mesh.nodes[1]), 100.0)

        conf = M.make_config(preset="MEDIUM_FAST", region="US")
        from lib.phy import effective_cad_threshold, effective_sensitivity

        rssi = (
            effective_cad_threshold(conf) + effective_sensitivity(conf)
        ) / 2.0
        mesh = M.build(
            conf,
            2,
            2000.0,
            random.Random(2),
            min_dist=10.0,
            fixed_links={},
            sense=[(0, 1, rssi)],
        )
        mesh._receive = lambda rx, packet, rssi: "received"
        _deliver(mesh, _tx())
        self.assertEqual(_busy_ms(mesh.nodes[1]), 100.0)


if __name__ == "__main__":
    unittest.main()
