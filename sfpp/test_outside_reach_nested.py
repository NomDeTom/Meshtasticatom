"""Nested reach-budget tail-host variants: monotonic K and separate zero branch."""

import collections
import hashlib
import heapq
import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent
REPLAYS = ROOT / "replays"
BASE = REPLAYS / "v4-3-pooled-0006-all44-slot1.json"
NESTED_DIALS = (4, 16, 64, 80, 96, 112, 128, 256)
NESTED_PREFIX = "v4-3-tail-hosts-nested-k%03d-all44-slot1.json"
DOMINANT_SOURCE = "bb003614"
TOPOLOGY = ROOT / "worlds/290_westcoast-v4-3-relays/topology.json"
MASK = ROOT / "worlds/290_westcoast-v4-3-relays/290_westcoast-v4-3-relays-mask-all44.json"


def load(path):
    return json.loads(Path(path).read_text())


def outside(row):
    return bool(row.get("proxy") or row.get("tail"))


def widest_path_reach(topology, gateways):
    """Sum of max-product link availability from each node to the observers."""
    nodes = sorted(int(n["index"]) for n in topology["nodes"])
    reverse = {i: [] for i in nodes}
    for link in topology.get("links") or ():
        a, b = int(link["a"]), int(link["b"])
        w = link.get("avail_base")
        if w is None:
            w = link.get("avail")
        if w is None:
            w = 0.5
        w = max(0.0, min(1.0, float(w)))
        if w > 0.0:
            reverse.setdefault(b, []).append((a, w))
    totals = {i: 0.0 for i in nodes}
    for gateway in gateways:
        dist = {gateway: 1.0}
        heap = [(-1.0, gateway)]
        while heap:
            neg, node = heapq.heappop(heap)
            value = -neg
            if value < dist.get(node, 0.0) - 1e-15:
                continue
            for prev, weight in reverse.get(node, ()):
                cand = value * weight
                if cand > dist.get(prev, 0.0) + 1e-15:
                    dist[prev] = cand
                    heapq.heappush(heap, (-cand, prev))
        for node in nodes:
            totals[node] += dist.get(node, 0.0)
    return totals


class NestedTailHostVariants(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = load(BASE)
        cls.docs = {
            k: load(REPLAYS / (NESTED_PREFIX % k)) for k in NESTED_DIALS
        }
        cls.base_tail = [p for p in cls.base["packets"] if p.get("tail")]
        cls.tail_sources = {p["source_id"] for p in cls.base_tail}
        topo = load(TOPOLOGY)
        mask = load(MASK)["mask"]
        cls.reach = widest_path_reach(topo, sorted(int(k) for k in mask))

    def _source_hosts(self, doc):
        source_host = {}
        for old, new in zip(self.base["packets"], doc["packets"]):
            if not old.get("tail"):
                continue
            source_host.setdefault(new["source_id"], new["src"])
            self.assertEqual(source_host[new["source_id"]], new["src"])
        return source_host

    def test_files_exist_shape_and_metadata(self):
        self.assertEqual(len(self.base_tail), 312)
        self.assertEqual(len(self.tail_sources), 180)
        for k, doc in self.docs.items():
            effective = min(k, len(self.tail_sources))
            self.assertEqual(len(doc["packets"]), len(self.base["packets"]), k)
            self.assertEqual(doc["window"], self.base["window"], k)
            self.assertEqual(doc["mask"], self.base["mask"], k)
            self.assertEqual(doc["half_window_s"], self.base["half_window_s"], k)
            self.assertEqual(doc["synthetic_role"], self.base["synthetic_role"], k)
            self.assertEqual(doc["outside_thin"], self.base["outside_thin"], k)
            self.assertEqual(doc["tail_host_base"], BASE.name, k)
            self.assertEqual(doc["tail_host_dial"], k, k)
            self.assertEqual(doc["tail_host_effective"], effective, k)
            self.assertEqual(doc["tail_host_mode"], "nested-reach-budget", k)
            self.assertEqual(doc["tail_host_zero_branch_sources"], 8, k)
            self.assertEqual(doc["tail_host_zero_branch_rows"], 16, k)
            self.assertEqual(len(doc["tail_hosts"]), effective, k)
            self.assertEqual(len(set(doc["tail_hosts"])), effective, k)
            self.assertEqual(doc["tail_hosts"], sorted(doc["tail_hosts"]), k)
            self.assertTrue(all(0 <= h < 290 for h in doc["tail_hosts"]), k)
            self.assertEqual(doc["tail_packets"], 0, k)
            self.assertEqual(doc["tail_emitters"], [], k)
            self.assertEqual(doc["tail_host_rows_total"], 312, k)
            self.assertEqual(sum(doc["tail_host_rows"].values()), 312, k)
            self.assertEqual(sum(doc["tail_host_sources"].values()), 180, k)
            self.assertIn("nested reach-budget", doc["tail_host_method"], k)
            self.assertIn("tail_host_row_weighted_reach", doc, k)

    def test_host_sets_are_nested_and_only_tail_rows_change(self):
        previous_hosts = None
        for k, doc in self.docs.items():
            hosts = set(doc["tail_hosts"])
            if previous_hosts is not None:
                self.assertTrue(previous_hosts <= hosts, k)
            previous_hosts = hosts
            source_host = {}
            rows_per_host = collections.Counter()
            sources_per_host = collections.Counter()
            for old, new in zip(self.base["packets"], doc["packets"]):
                if not old.get("tail"):
                    self.assertEqual(old, new, (k, old["t"]))
                    continue
                for field in ("t", "portnum", "length", "hop_limit", "source_id",
                              "position_key", "position_change_share"):
                    self.assertEqual(old[field], new[field], (k, field))
                self.assertTrue(new.get("proxy"), k)
                self.assertFalse(new.get("tail"), k)
                self.assertTrue(new.get("hidden_host"), k)
                self.assertIn(new["src"], hosts, k)
                source = new["source_id"]
                if source in source_host:
                    self.assertEqual(source_host[source], new["src"], (k, source))
                else:
                    source_host[source] = new["src"]
                    sources_per_host[new["src"]] += 1
                rows_per_host[new["src"]] += 1
            self.assertEqual(set(source_host), self.tail_sources, k)
            self.assertEqual(set(rows_per_host), hosts, k)
            self.assertEqual(
                {str(h): rows_per_host[h] for h in sorted(hosts)},
                doc["tail_host_rows"], k,
            )
            self.assertEqual(
                {str(h): sources_per_host[h] for h in sorted(hosts)},
                doc["tail_host_sources"], k,
            )

    def test_row_weighted_reach_is_monotonic_across_k(self):
        previous_rw = None
        previous_hosts = None
        for k in NESTED_DIALS:
            doc = self.docs[k]
            rw = sum(int(rows) * self.reach[int(host)]
                     for host, rows in doc["tail_host_rows"].items()) / 312.0
            self.assertAlmostEqual(doc["tail_host_row_weighted_reach"], rw, places=9)
            by_packets = sum(self.reach[new["src"]]
                             for old, new in zip(self.base["packets"], doc["packets"])
                             if old.get("tail")) / 312.0
            self.assertAlmostEqual(by_packets, rw, places=9)
            if previous_rw is not None:
                self.assertGreaterEqual(rw, previous_rw - 1e-9, k)
            previous_rw = rw
            source_hosts = self._source_hosts(doc)
            if previous_hosts is not None:
                for source, host in source_hosts.items():
                    self.assertGreaterEqual(
                        self.reach[host], self.reach[previous_hosts[source]] - 1e-9,
                        (k, source),
                    )
            previous_hosts = source_hosts

    def test_zero_branch_and_dominant_source(self):
        dominant_reach = []
        for k in NESTED_DIALS:
            doc = self.docs[k]
            source_hosts = self._source_hosts(doc)
            self.assertIn(DOMINANT_SOURCE, source_hosts)
            dominant_reach.append(self.reach[source_hosts[DOMINANT_SOURCE]])
        for a, b in zip(dominant_reach, dominant_reach[1:]):
            self.assertGreaterEqual(b, a - 1e-9)
        # K above the source count saturates at the full 180-host assignment.
        self.assertEqual(self.docs[256]["tail_host_effective"], 180)

    def test_nested_variants_have_pinned_deterministic_hashes(self):
        expected = {
            k: EXPECTED_SHA256[k] for k in NESTED_DIALS
        }
        for k, doc in self.docs.items():
            self.assertEqual(
                hashlib.sha256((REPLAYS / (NESTED_PREFIX % k)).read_bytes()).hexdigest(),
                expected[k], k,
            )


# Filled from the deterministic rebuild; a changed byte is a changed variant.
EXPECTED_SHA256 = {
    4: "776a74f34915622c6886f25b2088a9cffcfdca63643240a5183a3cd59a6fb718",
    16: "7901dbf2a7fdf294f7a461979034ad1cd3e334b53f229f10d50b45bbffdd2764",
    64: "d4ad861045c6d2bddec04ba29a19344502c3fd1f290c9aabaf401f6086f96a25",
    80: "90fcd76847b112a207a94306d87a9fbfc8011a71608ef11f0b3269b4fe3f334b",
    96: "03ab9fa5517f3cf765f5dc03424322254e294578d17e3560aaa2e6f847a8815c",
    112: "ae1cae10ebe4c489d1587c8c19d47ed6837f6d04f55c677db1982c9c8988bc77",
    128: "4c5915b751d90cd777e57cd3520a38578ba1bc125d60ddb0d410ed5a9db3a58d",
    256: "cc74a77b5536e9f680eefaba7591d28d0465ecef75ef851342b6fd0aa615547a",
}


if __name__ == "__main__":
    unittest.main()
