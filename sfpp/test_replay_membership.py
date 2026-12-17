"""Bug 10: replay membership uses old_to_new keys and restored relays are assigned once.

The v4-2 pooled replay selected its in-world raw source set from the dense new ids
(new_to_old keys) as if they were old indices, swapping 40 retained nodes for 40
removed ones.  Correct membership uses the old ids that are old_to_new keys.  The
v4-3 relays restored at world indices 250-289 already have profile and synthetic_role
traffic for source fitting; their captured outside replay rows must be removed so
their offered traffic is assigned once.
"""

import collections
import hashlib
import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent
REPLAYS = ROOT / "replays"
WORLDS = ROOT / "worlds"
V42_MAP = WORLDS / "250_westcoast-v4-2b-gatewayfix" / "index_map.json"
V43_MAP = WORLDS / "290_westcoast-v4-3-relays" / "index_map.json"
V43_NOBIT = WORLDS / "290_westcoast-v4-3-relays" / "nobit-indices.json"


def load(path):
    return json.loads(Path(path).read_text())


def outside(row):
    return bool(row.get("proxy") or row.get("tail"))


class MembershipIndexMap(unittest.TestCase):
    def test_v42b_map_keys_are_old_indices_and_v43_readds_250_to_289(self):
        m42 = load(V42_MAP)
        m43 = load(V43_MAP)
        self.assertEqual(m42["in_world_old"], 292)
        self.assertEqual(len(m42["old_to_new"]), 250)
        self.assertEqual(sorted(map(int, m42["old_to_new"].values())), list(range(250)))
        # The frozen v4-2 filter removed 42 old nodes: old_to_new keys are not 0..249.
        old_ids = sorted(map(int, m42["old_to_new"]))
        self.assertNotEqual(old_ids, list(range(250)))
        self.assertTrue(any(old >= 250 for old in old_ids))
        self.assertTrue(any(old < 250 and old not in old_ids for old in range(250)))
        self.assertEqual(len(m43["old_to_new"]), 290)
        re_added = {int(k): int(v) for k, v in m43["re_added_nobit_old"].items()}
        self.assertEqual(len(re_added), 40)
        self.assertEqual(sorted(re_added.values()), list(range(250, 290)))
        self.assertTrue(all(old not in m42["old_to_new"] for old in re_added))

    def test_restored_relays_are_the_synthetic_role_nodes(self):
        base = load(REPLAYS / "v4-3-pooled-0006-all44-slot1.json")
        nobit = [int(x) for x in load(V43_NOBIT)["indices"]]
        self.assertEqual(nobit, list(range(250, 290)))
        synthetic_nodes = {p["src"] for p in base["packets"] if p.get("synthetic_role")}
        self.assertEqual(synthetic_nodes, set(nobit))
        in_world = {p["src"] for p in base["packets"]
                    if not outside(p) and not p.get("synthetic_role")}
        self.assertTrue(in_world <= set(range(250)))


class CorrectedMembershipCounts(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.v42 = load(REPLAYS / "v4-2-pooled-0006.json")
        cls.v42b = load(REPLAYS / "v4-2b-pooled-0006-all44.json")
        cls.stacked = load(REPLAYS / "v4-3-pooled-0006-all44.json")
        cls.base = load(REPLAYS / "v4-3-pooled-0006-all44-slot1.json")

    def test_corrected_v42_membership_rows_match_the_audit(self):
        # Audit corrected membership: 236 proxy host assignments, 9,417 stacked proxy rows,
        # 7,100 tail rows (old wrong membership: 5,400 proxy / 11,117 tail).
        for doc, name in ((self.v42, "v4-2 stacked"), (self.v42b, "v4-2b all44")):
            rows = doc["packets"]
            self.assertEqual(len(rows), 24170, name)
            proxy = sum(bool(p.get("proxy")) for p in rows)
            tail = sum(bool(p.get("tail")) for p in rows)
            self.assertEqual(proxy, 9417, name)
            self.assertEqual(tail, 7100, name)
            self.assertEqual(proxy + tail, 9417 + 7100, name)
            self.assertLessEqual({p["src"] for p in rows if p.get("proxy")},
                                 set(range(250)), name)

    def test_restored_outside_rows_are_removed_before_thinning(self):
        excl = self.base["restored_outside_excluded"]
        self.assertEqual(excl["source_count"], 37)
        self.assertEqual(excl["rows"], 1349)
        self.assertEqual(excl["by_class"], {"proxy": 1269, "tail": 80})
        self.assertEqual(len(excl["source_ids"]), 37)
        self.assertEqual(len(set(excl["source_ids"])), 37)
        self.assertTrue(all(isinstance(s, str) and len(s) == 8
                            for s in excl["source_ids"]))
        self.assertEqual(self.stacked["restored_outside_excluded"], excl)
        for doc, name in ((self.stacked, "stacked"), (self.base, "slot1")):
            rows = doc["packets"]
            excluded = set(excl["source_ids"])
            self.assertFalse([p for p in rows if outside(p)
                              and p.get("source_id") in excluded], name)
            self.assertEqual(sum(bool(p.get("synthetic_role")) for p in rows), 144, name)

    def test_v43_replay_counts_after_once_assignment_and_thinning(self):
        rows = self.stacked["packets"]
        self.assertEqual(len(rows), 22965)
        self.assertEqual(sum(bool(p.get("proxy")) for p in rows), 8148)
        self.assertEqual(sum(bool(p.get("tail")) for p in rows), 7020)
        self.assertEqual(sum(bool(p.get("synthetic_role")) for p in rows), 144)
        slot = self.base["packets"]
        self.assertEqual(len(slot), 9693)
        self.assertEqual(sum(bool(p.get("proxy")) for p in slot), 1018)
        self.assertEqual(sum(bool(p.get("tail")) for p in slot), 878)
        self.assertEqual(sum(outside(p) for p in slot), 1896)
        self.assertEqual(len({p["source_id"] for p in slot if p.get("tail")}), 220)

    def test_no_v43_variant_reintroduces_restored_outside_sources(self):
        for path in sorted(REPLAYS.glob("v4-3-*.json")):
            doc = load(path)
            excluded = set(doc["restored_outside_excluded"]["source_ids"])
            bad = [p for p in doc["packets"] if outside(p)
                   and p.get("source_id") in excluded]
            self.assertEqual(bad, [], path.name)


if __name__ == "__main__":
    unittest.main()
