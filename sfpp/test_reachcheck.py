"""Reach checks read a finished run without changing it."""

import unittest

from sfpp import reachcheck as R


def _doc():
    return {
        "traffic": {
            "originated": {
                "position": 12, "nodeinfo": 6, "telemetry": 4,
                "neighbourinfo": 2, "neighbourinfo_nolora": 1,
                "text": 3,
            },
            "originated_hop_start": {"0": 1, "1": 2, "2": 3, "3": 4, "4": 5, "7": 6},
            "originated_by_sender": {
                "position": {"0": 2, "1": 4},
                "nodeinfo": {"1": 3},
                "telemetry": {"0": 1},
            },
            "channel_util_blocked_sends": 7,
            "firmware_gate_blocked_sends": 5,
            "node_channel_util_series_10s": [[1.0, 2.0, 3.0], [4.0, 5.0, 6.0]],
            "node_air_util_series_10s": [[0.1, 0.2, 0.3], [0.4, 0.5, 0.6]],
        },
        "observer_packets": [
            {"kind": "position", "nodes": 2, "hop": 0, "sender": 0,
             "proxy": False, "tail": False, "observers": [10, 11]},
            {"kind": "position", "nodes": 1, "hop": 1, "sender": 1,
             "proxy": False, "tail": False, "observers": [10]},
            {"kind": "position", "nodes": 1, "hop": 4, "sender": 2,
             "proxy": True, "tail": False, "observers": [12]},
        ],
    }


class TypeCounts(unittest.TestCase):
    def test_types_are_per_hour_and_neighbourinfo_is_summed(self):
        counts = R.type_counts(_doc(), hours=6.0)
        self.assertEqual(counts["position"], 2.0)
        self.assertEqual(counts["nodeinfo"], 1.0)
        self.assertEqual(counts["telemetry"], 4 / 6)
        self.assertEqual(counts["neighbourinfo"], 0.5)


class HopHistogram(unittest.TestCase):
    def test_in_world_hops_are_binned_at_four_plus_and_proxies_are_left_out(self):
        hops = R.hop_histogram(_doc(), in_world=3)
        self.assertEqual(hops, {"0": 1, "1": 1, "2": 0, "3": 0, "4+": 0})


class PerGateway(unittest.TestCase):
    def test_gateway_counts_and_snr_are_read_when_present(self):
        doc = _doc()
        doc["observer_packets"][0]["rx_snr"] = -7.5
        counts, snr = R.per_gateway(doc)
        self.assertEqual(counts, {10: 2, 11: 1})
        self.assertEqual(snr, {10: [-7.5], 11: [-7.5]})


class PerNodeOriginated(unittest.TestCase):
    def test_originated_counts_are_summed_over_classes(self):
        self.assertEqual(R.per_node_originated(_doc()), {0: 3, 1: 7})


class MedianPeak(unittest.TestCase):
    def test_chutil_and_airutil_are_reduced_per_node_to_median_and_peak(self):
        out = R.median_peak(_doc())
        self.assertEqual(out["chutil"]["median"], [2.0, 5.0])
        self.assertEqual(out["chutil"]["peak"], [3.0, 6.0])
        self.assertEqual(out["airutil"]["median"], [0.2, 0.5])


class GateBlocks(unittest.TestCase):
    def test_gate_blocks_and_offered_ratio_are_reported(self):
        out = R.gate_blocks(_doc())
        self.assertEqual(out["channel_util_blocked_sends"], 7)
        self.assertEqual(out["firmware_gate_blocked_sends"], 5)
        self.assertAlmostEqual(R.offered_ratio(240.0, 120.0), 2.0)


if __name__ == "__main__":
    unittest.main()

class ReachShape(unittest.TestCase):
    def test_a_tie_takes_the_larger_gateway_count(self):
        counts = [0] * 12
        counts[9] = 4
        counts[10] = 4
        self.assertEqual(R.reach_shape(counts)["far_hump_position"], 11)

    def test_three_numbers_use_bins_one_and_two_and_the_far_peak(self):
        counts = [5, 3, 2, 0, 0, 0, 0, 0, 0, 4, 1, 0]
        out = R.reach_shape(counts)
        self.assertEqual(out["local_peak_12"], 8 / 15 * 100)
        self.assertEqual(out["far_hump_position"], 10)
        self.assertEqual(out["far_hump_height"], 4 / 15 * 100)

class ReceivedCounts(unittest.TestCase):
    def _doc(self):
        d = _doc()
        d["traffic"]["node_roles"] = ["CLIENT", "ROUTER", "CLIENT_BASE"]
        d["observer_packets"] = [
            {"kind": "position", "nodes": 2, "hop": 0, "sender": 0,
             "proxy": False, "tail": False, "observers": [10]},
            {"kind": "nodeinfo", "nodes": 1, "hop": 1, "sender": 1,
             "proxy": False, "tail": False, "observers": [10]},
            {"kind": "telemetry", "nodes": 1, "hop": 4, "sender": 2,
             "proxy": False, "tail": False, "observers": [10]},
            {"kind": "position", "nodes": 3, "hop": 1, "sender": 0,
             "proxy": True, "tail": False, "observers": [10]},
            {"kind": "position", "nodes": 1, "hop": 1, "sender": 9,
             "proxy": False, "tail": False, "observers": [10]},
        ]
        return d

    def test_received_types_map_directed_and_neighbourinfo_and_skip_proxy(self):
        got = R.received_type_counts(self._doc(), in_world=3, hours=2.0)
        self.assertEqual(got["position"], 0.5)
        self.assertEqual(got["nodeinfo"], 0.5)
        self.assertEqual(got["telemetry"], 0.5)
        self.assertEqual(got["neighbourinfo"], 0.0)

    def test_received_roles_use_the_node_role_table(self):
        got = R.received_role_counts(self._doc(), in_world=3)
        self.assertEqual(got, {"CLIENT": 1, "ROUTER": 1, "CLIENT_BASE": 1})

    def test_per_node_air_ch_ratio_uses_the_series_means(self):
        got = R.per_node_air_ch_ratio(_doc())
        self.assertEqual(got[0]["node"], 0)
        self.assertAlmostEqual(got[0]["ratio"], 0.1)
        self.assertAlmostEqual(got[1]["ratio"], 0.1)

class AirutilCorrection(unittest.TestCase):
    def test_expected_packets_and_hidden_fraction(self):
        out = R.airutil_correction(60, 1.0, 100)
        self.assertAlmostEqual(out["expected_packets"], 3600)
        self.assertAlmostEqual(out["hidden_fraction"], 1 - 60 / 3600)
