"""Hidden proxy hosts for the v4-3 real-rate replay: replay variants and the dial spec."""

import json
import unittest
from pathlib import Path

from . import campaign

ROOT = Path(__file__).resolve().parent
REPLAYS = ROOT / "replays"
BASE = REPLAYS / "v4-3-pooled-0006-all44-slot1.json"
DIALS = (4, 16, 64, 128, 192, 256, 290)
PREFIX = "v4-3-hidden-hosts-k%03d-all44-slot1.json"
CELL_DIALS = {k: ("v43m-r1-hp%03d" % k, "v43m-dd-r1-hp%03d" % k) for k in DIALS}
ARMS = ("v43m-r1-cmp-packet-m150", "v43m-r1-cmp-presence-m200")


def load(path):
    return json.loads(Path(path).read_text())


class HiddenHostReplays(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = load(BASE)
        cls.docs = {k: load(REPLAYS / (PREFIX % k)) for k in DIALS}

    def test_all_dial_variants_exist_and_keep_the_replay_window_and_mask(self):
        self.assertEqual(self.base["tail_emitters"], [145, 70, 170, 117])
        for k, doc in self.docs.items():
            self.assertEqual(doc["window"], self.base["window"], k)
            self.assertEqual(doc["mask"], self.base["mask"], k)
            self.assertEqual(doc["half_window_s"], self.base["half_window_s"], k)
            self.assertEqual(doc["synthetic_role"], self.base["synthetic_role"], k)
            self.assertEqual(doc["outside_thin"], self.base["outside_thin"], k)
            self.assertEqual(len(doc["packets"]), len(self.base["packets"]), k)

    def test_only_tail_rows_change_and_keep_time_class_length_and_hop_limit(self):
        base_rows = self.base["packets"]
        base_tail_rows = sum(1 for p in base_rows if p.get("tail"))
        self.assertEqual(base_tail_rows, 312)
        for k, doc in self.docs.items():
            rows = doc["packets"]
            changed = 0
            for old, new in zip(base_rows, rows):
                if not old.get("tail"):
                    self.assertEqual(old, new, (k, old["t"]))
                    continue
                changed += 1
                for field in ("t", "portnum", "length", "hop_limit"):
                    self.assertEqual(old[field], new[field], (k, field, old["t"]))
                self.assertTrue(new.get("proxy"), k)
                self.assertFalse(new.get("tail"), k)
                self.assertTrue(new.get("hidden_host"), k)
                self.assertIn(new["src"], doc["hidden_hosts"], k)
            self.assertEqual(changed, base_tail_rows, k)
            self.assertEqual(doc["hidden_rows"], changed, k)
            self.assertEqual(doc["tail_packets"], 0, k)
            self.assertEqual(doc["tail_emitters"], [], k)

    def test_outside_rate_and_row_origin_counts_are_unchanged(self):
        base_proxy = sum(1 for p in self.base["packets"] if p.get("proxy"))
        base_tail = sum(1 for p in self.base["packets"] if p.get("tail"))
        base_hidden = 0
        for k, doc in self.docs.items():
            proxy = sum(1 for p in doc["packets"] if p.get("proxy"))
            tail = sum(1 for p in doc["packets"] if p.get("tail"))
            hidden = sum(1 for p in doc["packets"] if p.get("hidden_host"))
            self.assertEqual(proxy, base_proxy + base_tail, k)
            self.assertEqual(tail, 0, k)
            self.assertEqual(hidden, base_tail, k)
            self.assertEqual(proxy + tail, base_proxy + base_tail, k)
            self.assertEqual(base_hidden, 0, k)

    def test_the_number_of_hosts_is_the_dial_and_hosts_are_world_indices(self):
        base_tail_sources = len({p["source_id"] for p in self.base["packets"]
                                 if p.get("tail")})
        self.assertEqual(base_tail_sources, 180)
        for k, doc in self.docs.items():
            self.assertEqual(doc["hidden_host_dial"], k, k)
            hosts = doc["hidden_hosts"]
            effective = min(k, base_tail_sources)
            self.assertEqual(len(hosts), effective, k)
            self.assertEqual(doc["hidden_host_effective"], effective, k)
            self.assertEqual(hosts, sorted(set(hosts)), k)
            self.assertTrue(all(isinstance(h, int) and 0 <= h < 290 for h in hosts), k)
            rows = [p["src"] for p in doc["packets"] if p.get("hidden_host")]
            self.assertEqual(set(rows), set(hosts), k)
            self.assertEqual(sorted(doc["hidden_host_sources"]),
                             sorted(str(h) for h in hosts), k)
            self.assertEqual(sorted(doc["hidden_host_rows"]),
                             sorted(str(h) for h in hosts), k)
            self.assertEqual(sum(doc["hidden_host_rows"].values()),
                             doc["hidden_rows"], k)
            self.assertTrue(all(v > 0 for v in doc["hidden_host_rows"].values()), k)
            self.assertTrue(all(v > 0 for v in doc["hidden_host_sources"].values()), k)

    def test_the_host_count_grows_from_four_to_the_candidate_pool(self):
        for k in DIALS[1:]:
            self.assertGreaterEqual(len(self.docs[k]["hidden_hosts"]),
                                    len(self.docs[DIALS[DIALS.index(k) - 1]]["hidden_hosts"]))
        self.assertEqual(len(self.docs[192]["hidden_hosts"]), 180)
        self.assertEqual(len(self.docs[256]["hidden_hosts"]), 180)
        self.assertEqual(len(self.docs[290]["hidden_hosts"]), 180)


class HiddenHostSpec(unittest.TestCase):
    spec_path = ROOT / "campaigns" / "v43-hidden-hosts-r1.json"

    def setUp(self):
        self.spec = load(self.spec_path)

    def test_schema_cells_arms_and_seeds(self):
        self.assertEqual(self.spec["schema"], "sfpp-campaign-spec-v1")
        self.assertEqual(self.spec["tool"], "campaign")
        self.assertEqual(self.spec["seeds"], [7, 11, 13, 17, 19])
        expected_cells = sorted(c for pair in CELL_DIALS.values() for c in pair)
        self.assertEqual(sorted(self.spec["cells"]), expected_cells)
        self.assertEqual(sorted(self.spec["arms"]), sorted(ARMS))

    def test_each_cell_names_its_dial_replay_and_dedup_setting(self):
        parser = campaign.build_parser(length_defaults="legacy")
        for k, (off_cell, on_cell) in CELL_DIALS.items():
            replay = "sfpp/replays/" + (PREFIX % k)
            for cell, dedup in ((off_cell, False), (on_cell, True)):
                args = self.spec["cells"][cell]
                self.assertEqual(args[args.index("--replay") + 1], replay, cell)
                self.assertEqual(args[args.index("--source-fit") + 1], replay, cell)
                self.assertEqual(args[args.index("--traffic-profile") + 1],
                                 "westcoast-v4-3-relays-measured", cell)
                opts = parser.parse_args(self.spec["base"] + args)
                self.assertEqual(opts.position_relay_dedup, dedup, cell)
                topology = args[args.index("--topology-file") + 1]
                self.assertTrue(topology.endswith(
                    "topology-dedup.json" if dedup else "topology.json"), cell)

    def test_the_families_are_at_the_real_rate_lead_dials(self):
        parser = campaign.build_parser(length_defaults="legacy")
        cell = CELL_DIALS[DIALS[0]][0]
        opts = {
            arm: parser.parse_args(
                self.spec["base"] + self.spec["cells"][cell] + flags)
            for arm, flags in self.spec["arms"].items()
        }
        self.assertEqual(opts["v43m-r1-cmp-packet-m150"].availability_field, "avail_base")
        self.assertEqual(opts["v43m-r1-cmp-packet-m150"].availability_scale, 1.5)
        self.assertEqual(opts["v43m-r1-cmp-presence-m200"].availability_field, "avail")
        self.assertEqual(opts["v43m-r1-cmp-presence-m200"].availability_scale, 2.0)
        self.assertNotIn("--source-hop-map",
                         self.spec["base"] + self.spec["cells"][cell] + list(
                             self.spec["arms"]["v43m-r1-cmp-packet-m150"]))


if __name__ == "__main__":
    unittest.main()
