"""Relay-cost campaign arms: reply hop limits and the peer-archive advert table.

The default path must keep every value 38946c0 produced; the fixture under
`fixtures/relaycost_default_2ba69c48.json` is that commit's result for the small seeded cell
below, with only run metadata (commit, wall time, cell name, version) removed. Later bases add
fields (the gate and code-stamp blocks); those are ignored, but no pre-existing value may move.
"""

import json
import os
import unittest
from types import SimpleNamespace

from . import bench
from . import campaign as C
from . import campaign_runner as CR

HOUR = 3600_000.0
ARCHIVES = (4, 6, 9)


def _campaign(*flags):
    return bench._campaign(
        "enum",
        "SHORT_FAST",
        6.0,
        1,
        60,
        extra=["--advert-arm", "W", "--window-hours", "24", "--object-time", "stamped",
               "--traffic-profile", "broadcast-only", "--congestion-scaling",
               "--hop-assign", "centrality", *flags],
    )


def _small_cell(*flags):
    return bench.scenario_t2(
        arm="enum",
        preset="SHORT_FAST",
        n=10,
        seed=7,
        hours=1,
        preload_buckets=1,
        extra=[
            "--advert-arm",
            "W",
            "--window-hours",
            "24",
            "--object-time",
            "stamped",
            "--window-margin-s",
            "300",
            "--retention-hours",
            "48",
            "--item-dedupe",
            "--elapsed-windows",
            "--provide-transport",
            "broadcast",
            "--traffic-profile", "broadcast-only", "--congestion-scaling",
            "--hop-assign", "centrality",
            *flags,
        ],
        away_archive=0,
        away_h="0.3,0.6",
    )


class DefaultIsUnchanged(unittest.TestCase):
    def _assert_unchanged(self, expected, got, path=""):
        """Every value the fixture has must still be there; added fields are allowed."""
        if isinstance(expected, dict):
            for key, value in expected.items():
                self.assertIn(key, got, path)
                self._assert_unchanged(value, got[key], f"{path}/{key}")
        elif isinstance(expected, list):
            self.assertEqual(len(expected), len(got), path)
            for index, (want, have) in enumerate(zip(expected, got)):
                self._assert_unchanged(want, have, f"{path}[{index}]")
        else:
            self.assertEqual(expected, got, path)

    def test_the_default_cell_matches_the_observed_base(self):
        # The default cell now carries the observed per-role sender spread and, since 1.61.0,
        # the sender's 6 h 6 min stationary floor and the relay-side 6 h position dedup (both
        # are develop defaults). On this 10-node, 1 h cell those two controls are the only
        # movers of advert_bytes_d22: the floor suppresses 9 of 15 position originations and
        # the relay dedup drops 64 relay copies, so position packets fall 33 -> 12 and the
        # whole-window advert cadence falls 182 -> 180 adverts. Each advert is 222 B including
        # the 3 B d22 overhead, so the 2-advert drop is 444 B: 40404 -> 39960. The send gate
        # refused no periodic sends here (--no-channel-util-gate leaves 39960), and the text
        # class uses port 1, so TEXT_PORTNUMS cannot move it. The fixture is refreshed from
        # 2ba69c48 for this intended default change.
        # Since the 2026-12-10 channel-utilisation fix (2f91b94) the 6 x 10 s ring is the busy
        # union and own TX / RX_ALL are not charged into it twice. Every chutil field in the
        # fixture therefore falls to the union value (archive channels 1.767, d19 p90 2.359);
        # the fixture is refreshed again for that intended fix, with no other field moving.
        # Since the 2026-12-16 mid-bucket sampling fix (bug 8) the 6 x 10 s ring is sampled at
        # tick + 5 s, matching firmware telemetry's 11/12 expectation instead of the boundary
        # read's 5/6. Every chutil field in the fixture rises by 11/10 (archive channels 1.966,
        # d19 p90 2.514), and the hourly TX ring's tiny tick-phase bias moves the airutil fields
        # by at most ~0.001 pp; the fixture is refreshed again for these intended fix values.
        here = os.path.dirname(__file__)
        with open(
            os.path.join(here, "fixtures", "relaycost_default_2ba69c48.json"),
            encoding="utf-8",
        ) as handle:
            expected = json.load(handle)
        self._assert_unchanged(expected, _small_cell())

    def test_the_floor_and_relay_dedup_are_the_only_movers_of_the_advert_bytes(self):
        # Isolated controls on the same cell. Both off is the old observed base; the floor and
        # the relay dedup each reduce the position traffic, and the 1 h run ends two whole-window
        # adverts earlier. The two controls interact: with the floor on the relay dedup adds one
        # advert, while with the floor off the relay's extra advert coincides with one of the
        # floor's two, so both off is still 182 adverts.
        both_off = _small_cell("--no-position-floor", "--no-position-relay-dedup")
        floor_off = _small_cell("--no-position-floor")
        relay_off = _small_cell("--no-position-relay-dedup")
        both_on = _small_cell()
        self.assertEqual(both_off["advert_bytes_d22"], 40404)
        self.assertEqual(both_off["whole_window_adverts"], 182)
        self.assertEqual(floor_off["advert_bytes_d22"], 40182)
        self.assertEqual(relay_off["advert_bytes_d22"], 40182)
        self.assertEqual(relay_off["whole_window_adverts"], 181)
        self.assertEqual(both_on["advert_bytes_d22"], 40182)
        self.assertEqual(both_on["whole_window_adverts"], 181)
        self.assertEqual(both_off["traffic"]["packets_by_kind"]["position"], 33)
        self.assertEqual(relay_off["traffic"]["packets_by_kind"]["position"], 15)
        self.assertEqual(both_on["traffic"]["packets_by_kind"]["position"], 15)


class ReplyHopLimit(unittest.TestCase):
    def _served_limit(self, arm, hops):
        c = _campaign(
            "--provide-transport", "broadcast", "--reply-hop-limit", arm
        )
        try:
            obj = c.generator._make_object(0, c.mesh.new_packet_id(), 10)
            c.generator.objects[obj.message_hash] = obj
            seen = []
            c._send_served = (
                lambda server, kind, payload, length, dst=None, hop_limit=None, requester=None: seen.append(
                    hop_limit
                )
            )
            c._send_frame(
                c.servers[ARCHIVES[0]],
                ARCHIVES[1],
                obj.message_hash,
                10,
                0,
                1,
                b"x",
                True,
                reply_hops=hops,
            )
            return seen[-1]
        finally:
            c.close()

    def test_fixed_is_the_operator_limit(self):
        self.assertIsNone(self._served_limit("fixed", 2))

    def test_the_request_hops_plus_one_and_plus_two(self):
        self.assertEqual(self._served_limit("request-plus-1", 2), 3)
        self.assertEqual(self._served_limit("request-plus-2", 2), 4)
        self.assertEqual(self._served_limit("request-plus-2", 0), 2)

    def test_the_request_hops_reach_the_serve(self):
        c = _campaign(
            "--provide-transport", "broadcast", "--reply-hop-limit", "request-plus-2"
        )
        try:
            seen = []
            c._send_object = (
                lambda server, peer, message_hash, **kwargs: seen.append(
                    kwargs.get("reply_hops")
                )
            )
            c._hashes_for = lambda server, sid, bucket, salt: [b"h" * 32]
            c._recv_item_request(
                c.servers[ARCHIVES[0]],
                {"src": ARCHIVES[1], "bucket": 0, "ids": [1]},
                hops=3,
            )
            self.assertEqual(seen, [3])
        finally:
            c.close()


class ReviewFollowUps(unittest.TestCase):
    def test_addressed_hops_are_links_minus_one(self):
        c = _campaign()
        try:
            self.assertEqual(c._addressed_hops([4, 6]), 0)
            self.assertEqual(c._addressed_hops([4, 7, 6]), 1)
            self.assertEqual(c._addressed_hops([1, 2, 3, 4, 5, 6]), 4)
        finally:
            c.close()

    def test_the_d22_counter_includes_the_sequence_byte(self):
        c = _campaign("--advert-hop-limit", "peer-table")
        try:
            c.mesh.now = 10 * HOUR
            c._advertise_whole_window(c.servers[ARCHIVES[0]])
            self.assertEqual(
                c.counters.advert_bytes_d22,
                c.counters.advert_bytes + C.WAGE_SCOPE_EXTRA_BYTES,
            )
        finally:
            c.close()


class PeerArchiveTable(unittest.TestCase):
    def _c(self, *flags):
        return _campaign("--advert-hop-limit", "peer-table", *flags)

    def _advert(self, c, server):
        sent = []
        original = c._sr_send
        c._sr_send = (
            lambda src, kind, payload, length, dst=None, hop_limit=None: sent.append(
                (kind, dict(payload), hop_limit)
            )
        )
        try:
            c._advertise_whole_window(server)
        finally:
            c._sr_send = original
        return sent[-1]

    def test_before_any_peer_it_falls_back_to_the_operator_limit(self):
        c = self._c()
        try:
            self.assertIsNone(c._peer_farthest(ARCHIVES[0]))
            self.assertEqual(
                c._advert_hop_limit(c.servers[ARCHIVES[0]]),
                c.mesh.hop_limit_for(ARCHIVES[0]),
            )
            kind, payload, limit = self._advert(c, c.servers[ARCHIVES[0]])
            self.assertEqual(kind, "sr:advert")
            self.assertEqual(limit, 3)
            self.assertEqual(payload["seq"], 1)
        finally:
            c.close()

    def test_it_learns_hops_and_sizes_to_the_farthest_peer_plus_one(self):
        c = self._c()
        try:
            c._peer_note_advert(ARCHIVES[0], {"src": ARCHIVES[1], "seq": 1}, hops=2)
            c._peer_note_advert(ARCHIVES[0], {"src": ARCHIVES[2], "seq": 1}, hops=4)
            self.assertEqual(c._peer_farthest(ARCHIVES[0]), 4)
            _, _, limit = self._advert(c, c.servers[ARCHIVES[0]])
            self.assertEqual(limit, 5)
        finally:
            c.close()

    def test_a_silent_peer_expires_and_the_limit_falls_back(self):
        c = self._c("--peer-expiry-s", "60")
        try:
            c._peer_note_advert(ARCHIVES[0], {"src": ARCHIVES[1], "seq": 1}, hops=4)
            self.assertEqual(c._advert_hop_limit(c.servers[ARCHIVES[0]]), 5)
            c.mesh.now += 61_000.0
            self.assertIsNone(c._peer_farthest(ARCHIVES[0]))
            self.assertEqual(c._advert_hop_limit(c.servers[ARCHIVES[0]]), 3)
        finally:
            c.close()

    def test_the_loss_rule_reads_a_gapped_advert_sequence(self):
        c = self._c()
        try:
            for seq in range(1, 11):
                c._peer_note_advert(
                    ARCHIVES[0], {"src": ARCHIVES[1], "seq": 2 * seq}, hops=1
                )
            row = c.peer_table[ARCHIVES[0]][ARCHIVES[1]]
            self.assertEqual(row["samples"], 19)
            self.assertGreater(row["loss"], 0.3)
            self.assertEqual(row["hops"], 1)
        finally:
            c.close()

    def test_the_fixed_arm_adds_no_sequence_and_no_limit(self):
        c = _campaign()
        try:
            sent = []
            original = c._sr_send
            c._sr_send = (
                lambda src, kind, payload, length, dst=None, hop_limit=None: sent.append(
                    (dict(payload), hop_limit)
                )
            )
            try:
                c._advertise_whole_window(c.servers[ARCHIVES[0]])
            finally:
                c._sr_send = original
            payload, limit = sent[-1]
            self.assertNotIn("seq", payload)
            self.assertIsNone(limit)
        finally:
            c.close()

    def test_the_result_carries_the_learned_table(self):
        result = bench.scenario_t2(
            arm="enum",
            preset="SHORT_FAST",
            n=5,
            seed=1,
            hours=0.5,
            extra=[
                "--advert-arm",
                "W",
                "--window-hours",
                "24",
                "--advert-hop-limit",
                "peer-table",
            ],
        )
        self.assertEqual(result["relay_hops"]["advert_hop_limit"], "peer-table")
        self.assertIn("peer_archives", result["relay_hops"])


class RelayCostSwitches(unittest.TestCase):
    def test_the_switches_are_off_by_default(self):
        c = _campaign()
        try:
            self.assertFalse(c.mesh.sfpp_relay_dedupe)
            self.assertEqual(c.counters.relay_dedupe_dropped, 0)
            self.assertEqual(c.counters.hop_by_reach_frames, 0)
        finally:
            c.close()

    def test_relay_dedupe_drops_a_second_copy_of_the_same_frame(self):
        c = _campaign("--sfpp-relay-dedupe")
        try:
            packet = SimpleNamespace(
                kind="sr:item_frame",
                payload={"hash": b"\x01" * 16, "frame": 3},
            )
            self.assertFalse(c.mesh.sfpp_relay_dedupe_drop(0, packet))
            self.assertTrue(c.mesh.sfpp_relay_dedupe_drop(0, packet))
            self.assertEqual(c.counters.relay_dedupe_dropped, 1)
            other = SimpleNamespace(
                kind="sr:item_frame",
                payload={"hash": b"\x01" * 16, "frame": 4},
            )
            self.assertFalse(c.mesh.sfpp_relay_dedupe_drop(0, other))
        finally:
            c.close()

    def test_hop_by_reach_sizes_an_item_frame_from_the_request(self):
        c = _campaign("--sfpp-hop-by-reach")
        try:
            self.assertEqual(c._frame_hop_limit(2, None), 3)
            self.assertEqual(c.counters.hop_by_reach_frames, 1)
            self.assertEqual(c._frame_hop_limit(None, 5), 5)
        finally:
            c.close()

    def test_hop_by_reach_is_off_by_default(self):
        c = _campaign()
        try:
            self.assertIsNone(c._frame_hop_limit(2, None))
            self.assertEqual(c.counters.hop_by_reach_frames, 0)
        finally:
            c.close()


class RelayCostSummary(unittest.TestCase):
    def test_metrics_of_surfaces_the_liveness_counters(self):
        bench_result = {
            "sfpp": {"relay_dedupe_dropped": 2, "hop_by_reach_frames": 5}
        }
        metrics = CR.metrics_of(bench_result)
        self.assertEqual(metrics["relay_dedupe_dropped"], 2)
        self.assertEqual(metrics["hop_by_reach_frames"], 5)
        campaign_result = {
            "counters": {
                "relay_dedupe_dropped": 3,
                "hop_by_reach_frames": 7,
                "serve_peer_capped": 1,
                "range_listings_sent": 4,
                "range_listing_replies": 4,
                "range_listing_frames": 6,
                "range_listing_holes": 2,
                "doomed_decode_skips": 9,
            }
        }
        metrics = CR.metrics_of(campaign_result)
        self.assertEqual(metrics["hop_by_reach_frames"], 7)
        self.assertEqual(metrics["serve_peer_capped"], 1)
        self.assertEqual(metrics["range_listing_holes"], 2)
        self.assertEqual(metrics["doomed_decode_skips"], 9)

    def test_metrics_of_surfaces_the_gate_retry_wait(self):
        metrics = CR.metrics_of({"traffic": {"max_retry_wait_s": 268.0}})
        self.assertEqual(metrics["max_retry_wait_s"], 268.0)

    def test_metrics_of_surfaces_the_position_hearing_shape(self):
        report = {
            "by_class": {
                "position": {
                    "archive_heard_share": 0.656,
                    "archive_receivers_per_packet": {"mean": 4.64, "median": 4.0, "p90": 8.0},
                    "archive_snr": {"p10": -8.0, "median": 0.8, "p90": 9.0},
                    "archive_hop_counts": {
                        "0": 8, "1": 14, "2": 19, "3": 22,
                        "4": 18, "5": 11, "6": 5, "7": 3,
                    },
                }
            }
        }
        metrics = CR.metrics_of(report)
        self.assertEqual(metrics["hearing_heard_share"], 0.656)
        self.assertEqual(metrics["hearing_receivers_mean"], 4.64)
        self.assertEqual(metrics["hearing_receivers_p50"], 4.0)
        self.assertEqual(metrics["hearing_receivers_p90"], 8.0)
        self.assertEqual(metrics["hearing_snr_p10_db"], -8.0)
        self.assertEqual(metrics["hearing_snr_p50_db"], 0.8)
        self.assertEqual(metrics["hearing_snr_p90_db"], 9.0)
        for hop, want in enumerate((8, 14, 19, 22, 18, 11, 5, 3)):
            self.assertAlmostEqual(metrics[f"hearing_hops_{hop}_pct"], want, places=6)

        # The floor-corrected view divides by the sends that reached the air, not attempts.
        report["traffic"] = {
            "originated": {"position": 1000},
            "position_floor_suppressed": 900,
        }
        corrected = CR.metrics_of(report)
        self.assertEqual(corrected["hearing_position_sends"], 100)
        self.assertAlmostEqual(corrected["hearing_heard_share_on_air"], 6.56)
        self.assertAlmostEqual(corrected["hearing_receivers_mean_on_air"], 46.4)

    def test_the_spec_rule_passes_on_the_on_cell_counters(self):
        with open("sfpp/campaigns/relay-cost.json", encoding="utf-8") as handle:
            spec = CR.normalize(json.load(handle))
        base = {
            "m18_airtime_share": 1.0,
            "m13_tau90_s": 100.0,
            "m16_p90_s": 100.0,
            "relay_dedupe_dropped": 0,
            "hop_by_reach_frames": 0,
        }
        on = dict(base)
        on.update(m18_airtime_share=0.7, relay_dedupe_dropped=4, hop_by_reach_frames=9)
        decisions = CR.apply_rule(
            spec["rule"], {"standard": {"off": base, "both": on}}
        )
        self.assertEqual(decisions[0]["decision"], "both")
        # Without the counters the machinery looks inert and the rule keeps the baseline.
        inert = dict(base)
        inert.update(m18_airtime_share=0.7)
        decisions = CR.apply_rule(
            spec["rule"], {"standard": {"off": base, "both": inert}}
        )
        self.assertEqual(decisions[0]["decision"], "off")


if __name__ == "__main__":
    unittest.main()
