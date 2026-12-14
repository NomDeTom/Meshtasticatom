"""The synthetic-proxy replay builder: deficit rows, emitters, flags and tail scaling."""

import json
import unittest

from sfpp import build_synthetic_proxies as B

WORLD = {
    "links": [
        {"a": 0, "b": 10, "avail_base": 0.4, "snr": 3.0},
        {"a": 1, "b": 10, "avail_base": 0.6, "snr": 1.0},
        {"a": 1, "b": 11, "avail_base": 0.2, "snr": -2.0},
    ],
}
REPLAY = {
    "window": [1000.0, 22600.0],
    "packets": [
        {"t": 1001.0, "src": 0, "portnum": 1, "length": 40, "hop_limit": 3},
        {"t": 1002.0, "src": 1, "portnum": 3, "length": 30, "hop_limit": 2},
        {"t": 1003.0, "src": 50, "portnum": 1, "length": 20, "hop_limit": 7, "proxy": True},
        {"t": 1004.0, "src": 51, "portnum": 1, "length": 21, "hop_limit": 7, "proxy": True},
        {"t": 1005.0, "src": 52, "portnum": 3, "length": 22, "hop_limit": 7, "tail": True},
        {"t": 1006.0, "src": 53, "portnum": 3, "length": 23, "hop_limit": 7, "tail": True},
    ],
}


class Deficit(unittest.TestCase):
    def test_only_positive_deficits_grow_rows(self):
        rows = B.deficit_rows({10: 10.0, 11: 5.0}, {10: 4.0, 11: 6.0}, 1.0)
        self.assertEqual(rows, {10: 36})
        self.assertEqual(B.deficit_rows({10: 10.0}, {10: 4.0}, 0.5), {10: 18})
        self.assertEqual(B.deficit_rows({10: 4.0}, {10: 4.0}, 1.0), {})

    def test_negative_injection_is_refused(self):
        with self.assertRaisesRegex(ValueError, "non-negative"):
            B.deficit_rows({10: 5.0}, {}, -0.5)


class Emitter(unittest.TestCase):
    def test_the_strongest_inbound_link_names_the_emitter(self):
        self.assertEqual(B.strongest_inbound(WORLD, 10), 1)
        self.assertEqual(B.strongest_inbound(WORLD, 11), 1)
        self.assertIsNone(B.strongest_inbound(WORLD, 12))


class Variant(unittest.TestCase):
    def _build(self, seed=7, mix=None):
        return B.build(WORLD, REPLAY, {10: 10.0}, {10: 4.0}, 1.0, 0.5,
                       seed=seed, gateway_mix=mix)

    def test_it_adds_the_deficit_and_halves_the_outside(self):
        out = self._build()
        synthetic = [p for p in out["packets"] if p.get("synthetic")]
        outside = [p for p in out["packets"] if p.get("proxy") or p.get("tail")]
        inside = [p for p in out["packets"] if not p.get("proxy") and not p.get("tail")
                  and not p.get("synthetic")]
        self.assertEqual(len(synthetic), 36)
        self.assertEqual(len(outside), 2)
        self.assertEqual(len(inside), 2)
        self.assertEqual(out["synthetic"]["rows"], 36)
        self.assertEqual(out["synthetic"]["per_gateway"], {"10": 36})
        for row in synthetic:
            self.assertEqual(row["src"], 1)
            self.assertFalse(row.get("proxy"))
            self.assertFalse(row.get("tail"))
            self.assertTrue(1000.0 <= row["t"] <= 22600.0)
            self.assertIn(row["portnum"], (1, 3))

    def test_the_seed_makes_it_deterministic(self):
        first = json.dumps(self._build(seed=7))
        second = json.dumps(self._build(seed=7))
        self.assertEqual(first, second)
        self.assertNotEqual(first, json.dumps(self._build(seed=8)))

    def test_a_gateway_profile_supplies_the_mix(self):
        out = self._build(mix={10: [(71, 55, 0)]})
        for row in (p for p in out["packets"] if p.get("synthetic")):
            self.assertEqual((row["portnum"], row["length"], row["hop_limit"]), (71, 55, 0))

    def test_the_metadata_separates_the_rows(self):
        out = self._build()
        self.assertEqual(out["synthetic"]["mix"], "replay-in-world")
        self.assertEqual(out["synthetic"]["injection"], 1.0)
        self.assertEqual(out["synthetic"]["tail_scale"], 0.5)


class Rates(unittest.TestCase):
    def test_a_reference_volume_reads_per_gateway_per_hour(self):
        document = {"volume": {"pooled": {"per_hour": {"10": 12.5, "11": 3.0}}}}
        self.assertEqual(B.rates_from_reference(document), {10: 12.5, 11: 3.0})

    def test_a_run_document_counts_observer_rows_per_gateway(self):
        document = {"observer_packets": [
            {"observers": [10, 11]}, {"observers": [10]}, {"observers": [11]},
            {"observers": [10, 11]},
        ]}
        self.assertEqual(B.rates_from_run(document, hours=2.0), {10: 1.5, 11: 1.5})

    def test_a_plain_mapping_loads(self):
        self.assertEqual(B.rates_from_mapping({"10": 2.0}), {10: 2.0})

    def test_a_replay_without_in_world_rows_is_refused(self):
        with self.assertRaisesRegex(ValueError, "in-world"):
            B.replay_mix({"packets": [{"src": 1, "proxy": True}]})


if __name__ == "__main__":
    unittest.main()
