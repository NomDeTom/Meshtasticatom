"""Next outside-reach dials: fine K tier, combined low-reach + K, dominant-source split."""

import collections
import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent
REPLAYS = ROOT / "replays"
BASE_NAME = "v4-3-pooled-0006-all44-slot1.json"
LOW_NAME = "v4-3-outside-unheard-low-reach-all44-slot1.json"
FINE = (80, 96, 112)
COMBINED = (64, 96, 128, 256)
SPLITS = (2, 4, 8, 16, 32, 64)
TOPOLOGY = ROOT / "worlds/290_westcoast-v4-3-relays/topology.json"
MASK = ROOT / "worlds/290_westcoast-v4-3-relays/290_westcoast-v4-3-relays-mask-all44.json"


def load(name):
    return json.loads((REPLAYS / name).read_text())


def key(row):
    return (row["t"], row["portnum"], row["source_id"],
            bool(row.get("proxy")), bool(row.get("tail")))


class NextDialsBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = load(BASE_NAME)
        cls.low = load(LOW_NAME)
        cls.k64 = load("v4-3-tail-hosts-k064-all44-slot1.json")
        cls.k128 = load("v4-3-tail-hosts-k128-all44-slot1.json")
        topo = json.loads(TOPOLOGY.read_text())
        mask = json.loads(MASK.read_text())["mask"]
        observers = {int(k) for k in mask}
        adj = collections.defaultdict(set)
        for link in topo["links"]:
            a, b = int(link["a"]), int(link["b"])
            adj[a].add(b)
            adj[b].add(a)
        cls.obs = observers
        cls.low_hosts = {
            i for i in sorted(int(n["index"]) for n in topo["nodes"])
            if i not in observers and not (adj[i] & observers)
        }
        cls.base_tail = [r for r in cls.base["packets"] if r.get("tail")]
        cls.base_outside = [
            r for r in cls.base["packets"] if r.get("proxy") or r.get("tail")
        ]

    def assertPositionFields(self, doc):
        for row in doc["packets"]:
            if not (row.get("proxy") or row.get("tail")):
                continue
            self.assertEqual(row.get("position_key"), row.get("source_id"))
            self.assertIn("position_change_share", row)


class FineHostTier(NextDialsBase):
    def test_fine_k_files_exist_shape_and_metadata(self):
        for k in FINE:
            doc = load(f"v4-3-tail-hosts-k{k:03d}-all44-slot1.json")
            self.assertEqual(len(doc["packets"]), len(self.base["packets"]), k)
            self.assertEqual(doc["tail_host_dial"], k)
            self.assertEqual(len(doc["tail_hosts"]), k)
            self.assertEqual(sum(doc["tail_host_rows"].values()), len(self.base_tail))
            self.assertEqual(doc["tail_packets"], 0)
            self.assertEqual(doc["tail_emitters"], [])
            self.assertPositionFields(doc)

    def test_fine_k_hosts_nest_between_k64_and_k128(self):
        chain = [self.k64]
        chain += [load(f"v4-3-tail-hosts-k{k:03d}-all44-slot1.json") for k in FINE]
        chain += [self.k128]
        previous = None
        for doc in chain:
            hosts = set(doc["tail_hosts"])
            self.assertEqual(len(hosts), doc["tail_host_dial"])
            if previous is not None:
                self.assertTrue(previous <= hosts)
            previous = hosts

    def test_only_tail_rows_change_and_every_source_has_one_host(self):
        for k in FINE:
            doc = load(f"v4-3-tail-hosts-k{k:03d}-all44-slot1.json")
            hosts = set(doc["tail_hosts"])
            source_host = {}
            for old, new in zip(self.base["packets"], doc["packets"]):
                if not old.get("tail"):
                    self.assertEqual(old, new, (k, old["t"]))
                    continue
                for field in ("t", "portnum", "length", "hop_limit", "source_id"):
                    self.assertEqual(old[field], new[field], (k, field))
                self.assertTrue(new.get("proxy"))
                self.assertFalse(new.get("tail"))
                self.assertTrue(new.get("hidden_host"))
                self.assertIn(new["src"], hosts)
                source_host.setdefault(new["source_id"], new["src"])
                self.assertEqual(source_host[new["source_id"]], new["src"])
            self.assertEqual(len(source_host), len({r["source_id"] for r in self.base_tail}))


class CombinedLowReachAndK(NextDialsBase):
    def test_combined_files_and_metadata(self):
        self.assertEqual(len(self.low_hosts), 34)
        for k in COMBINED:
            doc = load(f"v4-3-low-reach-tail-hosts-k{k:03d}-all44-slot1.json")
            self.assertEqual(len(doc["packets"]), len(self.base["packets"]), k)
            self.assertEqual(doc["low_reach_tail_host_dial"], k)
            self.assertEqual(doc["low_reach_tail_hosts"], self.k_hosts(k))
            self.assertEqual(doc["low_reach_tail_host_rows_total"], 192)
            self.assertEqual(sum(doc["low_reach_tail_host_rows"].values()), 192)
            self.assertEqual(doc["outside_unheard_mode"], "low-reach")
            self.assertEqual(doc["outside_heard_rows"], 1035)
            self.assertEqual(doc["outside_unheard_rows"], 295)
            self.assertPositionFields(doc)

    def k_hosts(self, k):
        if k == 64:
            return self.k64["tail_hosts"]
        if k == 128:
            return self.k128["tail_hosts"]
        return load(f"v4-3-low-reach-tail-hosts-k{k:03d}-all44-slot1.json")[
            "low_reach_tail_hosts"]

    def test_row_ownership_low_reach_unheard_and_k_heard_tail(self):
        for k in COMBINED:
            doc = load(f"v4-3-low-reach-tail-hosts-k{k:03d}-all44-slot1.json")
            hosts = set(doc["low_reach_tail_hosts"])
            heard_tail = collections.Counter()
            unheard_tail = collections.Counter()
            heard_proxy = 0
            for low_row, new in zip(self.low["packets"], doc["packets"]):
                if not (low_row.get("proxy") or low_row.get("tail")):
                    self.assertEqual(low_row, new, (k, low_row["t"]))
                    continue
                if low_row.get("tail") and low_row.get("observer_heard"):
                    self.assertTrue(new.get("hidden_host"), k)
                    self.assertTrue(new.get("proxy"), k)
                    self.assertFalse(new.get("tail"), k)
                    self.assertTrue(new.get("observer_heard"), k)
                    self.assertIn(new["src"], hosts, k)
                    for field in ("t", "portnum", "length", "hop_limit", "source_id"):
                        self.assertEqual(low_row[field], new[field], (k, field))
                    heard_tail[new["source_id"]] += 1
                elif low_row.get("observer_heard"):
                    self.assertEqual(low_row, new, (k, low_row["t"]))
                    self.assertNotIn("hidden_host", new)
                    heard_proxy += 1
                else:
                    self.assertEqual(low_row, new, (k, low_row["t"]))
                    self.assertEqual(new["hop_limit"], 0, k)
                    self.assertFalse(new["observer_heard"], k)
                    self.assertIn(new["src"], self.low_hosts, k)
                    if new.get("tail"):
                        unheard_tail[new["source_id"]] += 1
            self.assertEqual(sum(heard_tail.values()), 192, k)
            self.assertEqual(heard_proxy, 843, k)
            self.assertEqual(sum(unheard_tail.values()), 120, k)
            mixed = [s for s in heard_tail if s in unheard_tail]
            self.assertEqual(len(mixed), 24, k)

    def test_combined_host_sets_nest(self):
        chain = [load(f"v4-3-low-reach-tail-hosts-k{k:03d}-all44-slot1.json")
                 for k in COMBINED]
        previous = None
        for doc in chain:
            hosts = set(doc["low_reach_tail_hosts"])
            if previous is not None:
                self.assertTrue(previous <= hosts)
            previous = hosts

    def test_maximum_heard_tail_rows_per_host_falls_with_k(self):
        maxima = [max(load(f"v4-3-low-reach-tail-hosts-k{k:03d}-all44-slot1.json")[
            "low_reach_tail_host_rows"].values()) for k in COMBINED]
        self.assertGreater(maxima[0], maxima[1])
        self.assertGreater(maxima[1], maxima[2])
        self.assertGreater(maxima[2], maxima[3])


class DominantSourceSplit(NextDialsBase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.k128_rank = cls.k128["tail_host_low_reach_rank"]

    def test_split_files_exist_and_only_dominant_rows_differ_from_k128(self):
        for n in SPLITS:
            doc = load(f"v4-3-tail-hosts-k128-split{n:02d}-all44-slot1.json")
            self.assertEqual(len(doc["packets"]), len(self.k128["packets"]), n)
            self.assertEqual(doc["tail_split_dominant"], n)
            self.assertEqual(doc["tail_split_dominant_rows"], 28)
            effective = min(n, doc["tail_split_dominant_rows"])
            self.assertEqual(doc["tail_split_source_count"], effective)
            self.assertEqual(sum(doc["tail_split_host_rows"].values()), 28)
            self.assertEqual(doc["tail_split_hosts"], self.k128_rank[:n])
            diff = [i for i, (a, b) in enumerate(zip(self.k128["packets"],
                                                     doc["packets"])) if a != b]
            self.assertEqual(len(diff), 28, n)
            original_sources = {self.k128["packets"][i]["source_id"] for i in diff}
            self.assertEqual(len(original_sources), 1, n)
            split_sources = {doc["packets"][i]["source_id"] for i in diff}
            self.assertEqual(len(split_sources), effective, n)
            counts = collections.Counter(doc["packets"][i]["source_id"] for i in diff)
            self.assertLessEqual(max(counts.values()), (28 + effective - 1) // effective, n)
            for i in diff:
                row = doc["packets"][i]
                before = self.k128["packets"][i]
                self.assertIn(row["src"], doc["tail_split_hosts"], n)
                self.assertNotEqual(row["source_id"], before["source_id"], n)
                self.assertEqual(row["position_key"], row["source_id"], n)
                self.assertIn("position_change_share", row, n)
                for field in ("t", "portnum", "length", "hop_limit"):
                    self.assertEqual(row[field], before[field], (n, field))
            self.assertPositionFields(doc)

    def test_split_hosts_are_nested_lowest_reach_hosts(self):
        previous = set()
        for n in SPLITS:
            doc = load(f"v4-3-tail-hosts-k128-split{n:02d}-all44-slot1.json")
            hosts = set(doc["tail_split_hosts"])
            self.assertEqual(len(hosts), n)
            self.assertTrue(previous <= hosts)
            self.assertTrue(hosts <= set(self.k128["tail_hosts"]))
            previous = hosts

    def test_number_of_hosts_carrying_two_split_rows_falls(self):
        maxima = []
        for n in SPLITS:
            doc = load(f"v4-3-tail-hosts-k128-split{n:02d}-all44-slot1.json")
            maxima.append(max(doc["tail_split_host_rows"].values()))
        self.assertEqual(maxima, sorted(maxima, reverse=True))
        self.assertLess(maxima[-1], maxima[0])


if __name__ == "__main__":
    unittest.main()
