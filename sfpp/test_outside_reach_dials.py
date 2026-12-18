"""Outside-reach dials 2 and 4: observer-unheard modes and tail-host spreading.

Files are new replay variants; the base replay and the earlier hidden-host files are
untouched.  Outside-unheard variants mark each outside row `observer_heard`:
low-reach moves observer-unheard rows to observer-free low-reach hosts with hop_limit 0,
drop removes them.  Tail-host variants spread tail sources at source level over K
low-reach hosts in K = 4, 16, 64, 128, 256.
"""

import collections
import hashlib
import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent
REPLAYS = ROOT / "replays"
BASE = REPLAYS / "v4-3-pooled-0006-all44-slot1.json"
LOW_REACH = REPLAYS / "v4-3-outside-unheard-low-reach-all44-slot1.json"
DROP = REPLAYS / "v4-3-outside-unheard-drop-all44-slot1.json"
TAIL_HOST_DIALS = (4, 16, 64, 128, 256)
TAIL_PREFIX = "v4-3-tail-hosts-k%03d-all44-slot1.json"
BASE_SHA256 = "473774518d1d11c413f6e256af8c9f29027fda671dd2109a9e62de3d4e4323a7"
TOPOLOGY = ROOT / "worlds/290_westcoast-v4-3-relays/topology.json"
MASK = ROOT / "worlds/290_westcoast-v4-3-relays/290_westcoast-v4-3-relays-mask-all44.json"


def load(path):
    return json.loads(Path(path).read_text())


def outside(row):
    return bool(row.get("proxy") or row.get("tail"))


def key_of(row):
    return (row["t"], row["portnum"], row["source_id"],
            bool(row.get("proxy")), bool(row.get("tail")))


class OutsideUnheardVariants(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = load(BASE)
        cls.low = load(LOW_REACH)
        cls.drop = load(DROP)
        cls.base_outside = [p for p in cls.base["packets"] if outside(p)]
        topo = load(TOPOLOGY)
        mask = load(MASK)["mask"]
        observers = {int(k) for k in mask}
        adj = collections.defaultdict(set)
        for link in topo["links"]:
            a, b = int(link["a"]), int(link["b"])
            adj[a].add(b)
            adj[b].add(a)
        cls.low_hosts = [
            i for i in sorted(int(n["index"]) for n in topo["nodes"])
            if i not in observers and not (adj[i] & observers)
        ]

    def test_base_replay_is_untouched_and_counts_are_marked(self):
        self.assertEqual(hashlib.sha256(BASE.read_bytes()).hexdigest(), BASE_SHA256)
        self.assertEqual(len(self.base_outside), 1330)
        self.assertEqual(len(self.low["packets"]), len(self.base["packets"]))
        self.assertEqual(self.low["outside_heard_rows"], 1035)
        self.assertEqual(self.low["outside_unheard_rows"], 295)
        self.assertEqual(self.low["outside_unheard_dropped"], 0)
        self.assertEqual(self.drop["outside_unheard_dropped"], 295)
        self.assertEqual(len(self.drop["packets"]), 8832)
        self.assertEqual(self.low["outside_unheard_low_reach_hosts"], self.low_hosts)

    def test_low_reach_keeps_offered_rows_and_moves_only_unheard(self):
        low_out = [p for p in self.low["packets"] if outside(p)]
        self.assertEqual(len(low_out), len(self.base_outside))
        dropped = 0
        for base_row, low_row in zip(self.base["packets"], self.low["packets"]):
            if not outside(base_row):
                self.assertEqual(base_row, low_row)
                continue
            self.assertIn("observer_heard", low_row)
            for field in ("t", "portnum", "length", "source_id"):
                self.assertEqual(base_row[field], low_row[field], field)
            for field in ("proxy", "tail"):
                self.assertEqual(bool(base_row.get(field)),
                                 bool(low_row.get(field)), field)
            plain = dict(low_row)
            heard = plain.pop("observer_heard")
            if heard:
                self.assertEqual(plain, base_row)
            else:
                dropped += 1
                self.assertIn(low_row["src"], self.low_hosts)
                self.assertEqual(low_row["hop_limit"], 0)
                self.assertNotIn("cosine", low_row)
        self.assertEqual(dropped, 295)
        self.assertEqual(sum(self.low["outside_unheard_host_rows"].values()), 295)
        self.assertTrue(
            set(map(int, self.low["outside_unheard_host_rows"])) <= set(self.low_hosts)
        )

    def test_drop_removes_only_observer_unheard_rows(self):
        drop_out = [p for p in self.drop["packets"] if outside(p)]
        self.assertEqual(len(drop_out), 1035)
        self.assertTrue(all(p.get("observer_heard") is True for p in drop_out))
        self.assertEqual(
            [p for p in self.drop["packets"] if not outside(p)],
            [p for p in self.base["packets"] if not outside(p)],
        )
        by_key = {}
        for p in drop_out:
            plain = dict(p)
            plain.pop("observer_heard")
            by_key[key_of(plain)] = plain
        matched = 0
        for p in self.base_outside:
            k = key_of(p)
            if k in by_key:
                self.assertEqual(by_key[k], p)
                matched += 1
        self.assertEqual(matched, 1035)


class TailHostVariants(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = load(BASE)
        cls.docs = {k: load(REPLAYS / (TAIL_PREFIX % k)) for k in TAIL_HOST_DIALS}
        cls.base_tail = [p for p in cls.base["packets"] if p.get("tail")]
        cls.tail_sources = {p["source_id"] for p in cls.base_tail}

    def test_tail_host_steps_exist_and_keep_replay_shape(self):
        self.assertEqual(len(self.base_tail), 312)
        self.assertEqual(len(self.tail_sources), 180)
        for k, doc in self.docs.items():
            self.assertEqual(len(doc["packets"]), len(self.base["packets"]), k)
            self.assertEqual(doc["window"], self.base["window"], k)
            self.assertEqual(doc["mask"], self.base["mask"], k)
            self.assertEqual(doc["half_window_s"], self.base["half_window_s"], k)
            self.assertEqual(doc["synthetic_role"], self.base["synthetic_role"], k)
            self.assertEqual(doc["outside_thin"], self.base["outside_thin"], k)
            self.assertEqual(doc["tail_host_dial"], k, k)
            self.assertEqual(doc["tail_host_base"], BASE.name, k)
            self.assertEqual(len(doc["tail_hosts"]), k, k)
            self.assertEqual(sorted(set(doc["tail_hosts"])), doc["tail_hosts"], k)
            self.assertTrue(all(0 <= h < 290 for h in doc["tail_hosts"]), k)

    def test_only_tail_rows_change_to_low_reach_hosts(self):
        for k, doc in self.docs.items():
            hosts = set(doc["tail_hosts"])
            source_host = {}
            rows_per_host = collections.Counter()
            for base_row, new_row in zip(self.base["packets"], doc["packets"]):
                if not base_row.get("tail"):
                    self.assertEqual(base_row, new_row, (k, base_row["t"]))
                    continue
                for field in ("t", "portnum", "length", "hop_limit", "source_id"):
                    self.assertEqual(base_row[field], new_row[field], (k, field))
                self.assertTrue(new_row.get("proxy"), k)
                self.assertFalse(new_row.get("tail"), k)
                self.assertTrue(new_row.get("hidden_host"), k)
                self.assertIn(new_row["src"], hosts, k)
                source = new_row["source_id"]
                if source in source_host:
                    self.assertEqual(source_host[source], new_row["src"], (k, source))
                source_host[source] = new_row["src"]
                rows_per_host[new_row["src"]] += 1
            self.assertEqual(len(source_host), len(self.tail_sources), k)
            self.assertEqual(set(source_host), self.tail_sources, k)
            effective = min(k, len(self.tail_sources))
            self.assertEqual(len(rows_per_host), effective, k)
            self.assertTrue(set(rows_per_host) <= hosts, k)
            self.assertEqual(doc["tail_host_effective"], effective, k)
            self.assertEqual(sum(rows_per_host.values()), 312, k)
            self.assertEqual(doc["tail_host_rows_total"], 312, k)
            self.assertEqual(doc["tail_packets"], 0, k)
            self.assertEqual(doc["tail_emitters"], [], k)
            self.assertEqual(
                {str(h): rows_per_host.get(h, 0) for h in sorted(hosts)},
                doc["tail_host_rows"], k)

    def test_tail_hosts_are_nested_low_reach_steps(self):
        previous = None
        for k in TAIL_HOST_DIALS:
            hosts = set(self.docs[k]["tail_hosts"])
            self.assertEqual(len(hosts), k)
            if previous is not None:
                self.assertTrue(previous <= hosts, k)
            previous = hosts


if __name__ == "__main__":
    unittest.main()
