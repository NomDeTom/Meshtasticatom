"""The scaled advert cadence: doubling, the 8x cap, and each reset."""

import unittest

from . import bench

HOUR = 3600_000.0
SERVER, PEER, OTHER = 4, 6, 9


def _campaign(*flags):
    return bench._campaign(
        "enum",
        "SHORT_FAST",
        6.0,
        1,
        60,
        extra=[
            "--advert-arm",
            "W",
            "--window-hours",
            "24",
            "--object-time",
            "stamped",
            *flags,
        ],
    )


class AdvertCadence(unittest.TestCase):
    def _scaled(self):
        c = _campaign("--advert-cadence", "scaled")
        c.mesh.now = 10 * HOUR
        return c

    def test_it_doubles_on_matching_hole_free_intervals_and_caps_at_eight(self):
        c = self._scaled()
        try:
            server = c.servers[SERVER]
            # The first sight of a peer is "new" and resets; after that a matching peer scales.
            c._cadence_peer_heard(server, PEER, True)
            c._update_cadence(server)
            self.assertEqual(server.cadence_x, 1.0)
            for expected in (2.0, 4.0, 8.0, 8.0):
                c._cadence_peer_heard(server, PEER, True)
                c._update_cadence(server)
                self.assertEqual(server.cadence_x, expected)
        finally:
            c.close()

    def test_a_summary_mismatch_resets_to_the_base(self):
        c = self._scaled()
        try:
            server = c.servers[SERVER]
            c._cadence_peer_heard(server, PEER, True)
            c._update_cadence(server)
            c._cadence_peer_heard(server, PEER, True)
            c._update_cadence(server)
            self.assertEqual(server.cadence_x, 2.0)
            c._cadence_peer_heard(server, PEER, False)
            c._update_cadence(server)
            self.assertEqual(server.cadence_x, 1.0)
        finally:
            c.close()

    def test_an_open_hole_resets_to_the_base(self):
        c = self._scaled()
        try:
            server = c.servers[SERVER]
            c._cadence_peer_heard(server, PEER, True)
            c._update_cadence(server)
            c._cadence_peer_heard(server, PEER, True)
            c._update_cadence(server)
            self.assertEqual(server.cadence_x, 2.0)
            server.pending_exchanges[(PEER, 0)] = 0.0
            c._update_cadence(server)
            self.assertEqual(server.cadence_x, 1.0)
        finally:
            c.close()

    def test_a_newly_heard_peer_resets_to_the_base(self):
        c = self._scaled()
        try:
            server = c.servers[SERVER]
            c._cadence_peer_heard(server, PEER, True)
            c._update_cadence(server)
            c._cadence_peer_heard(server, PEER, True)
            c._update_cadence(server)
            self.assertEqual(server.cadence_x, 2.0)
            c._cadence_peer_heard(server, OTHER, True)
            c._update_cadence(server)
            self.assertEqual(server.cadence_x, 1.0)
            self.assertIn(OTHER, server.known_peers)
        finally:
            c.close()

    def test_fixed_keeps_the_base_and_never_moves(self):
        c = _campaign()
        try:
            server = c.servers[SERVER]
            c._cadence_peer_heard(server, PEER, True)
            c._update_cadence(server)
            self.assertEqual(c._cadence_multiplier(server), 1.0)
            self.assertFalse(hasattr(server, "cadence_x"))
        finally:
            c.close()

    def test_it_never_schedules_an_advert_for_a_hole(self):
        c = self._scaled()
        try:
            server = c.servers[SERVER]
            sent = []
            c._advertise_whole_window = lambda s: sent.append(s.index)
            c._advertise = lambda s, b: sent.append(s.index)
            server.pending_exchanges[(PEER, 0)] = 0.0
            c._update_cadence(server)
            self.assertEqual(sent, [])
        finally:
            c.close()

    def test_detection_latency_is_the_first_ask_elsewhere(self):
        c = self._campaign_with_tracking()
        try:
            c.detection["held"][b"a"] = (1000.0, SERVER)
            c.detection["requested"][b"a"] = (11_000.0, PEER)
            c.detection["held"][b"b"] = (1000.0, SERVER)
            c.detection["requested"][b"b"] = (5000.0, SERVER)
            summary = c.detection_summary()
            self.assertEqual(summary["pairs"], 1)
            self.assertEqual(summary["p50_s"], 10.0)
        finally:
            c.close()

    def test_a_small_run_carries_the_cadence_and_detection(self):
        result = bench.scenario_t2(
            arm="enum",
            preset="SHORT_FAST",
            n=3,
            seed=1,
            hours=0.3,
            preload_buckets=1,
            extra=[
                "--advert-arm",
                "W",
                "--window-hours",
                "24",
                "--object-time",
                "stamped",
                "--advert-cadence",
                "scaled",
                "--track-detection",
            ],
        )
        self.assertEqual(result["advert_cadence"]["mode"], "scaled")
        self.assertIn("final_x", result["advert_cadence"])
        self.assertIn("detection_latency", result)
        self.assertIn("pairs", result["detection_latency"])

    def _campaign_with_tracking(self):
        c = _campaign("--advert-cadence", "scaled", "--track-detection")
        c.mesh.now = 10 * HOUR
        return c


if __name__ == "__main__":
    unittest.main()
