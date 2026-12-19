"""Per-night outside replay pool: frozen hashes, partition and load-base spec."""

import hashlib
import json
import unittest
from pathlib import Path

from . import campaign

ROOT = Path(__file__).resolve().parent
REPLAYS = ROOT / "replays"
BASE = REPLAYS / "v4-3-pooled-0006-all44.json"
SLOT1 = REPLAYS / "v4-3-pooled-0006-all44-slot1.json"
SPEC = ROOT / "campaigns" / "v43m-outside-pool.json"
LOAD_BASE = ROOT / "campaigns" / "v43m-load-base.json"
SEEDS = [7, 11, 13, 17, 19]
NIGHTS = 8
INPUT_SHA = {
    "stacked_replay_sha256": "e0e95e83be8ba048445dd96679e12a3ef78335f84512a49e90dcecd18287eb04",
    "capture_db_sha256": "cc5d0480e17a6526ce1802b0afaa5911c393f1df0041703296879c08436c64c3",
}
# night: (file, outside rows, proxy, tail, sources, sha256)
PINNED = {
    1: ("v4-3-outside-pool-n1-all44.json", 1250, 864, 386, 363,
        "8cb3f8342716d8956f463c5a72058d37c50443a042c10547bac2e903621cbb7e"),
    2: ("v4-3-outside-pool-n2-all44.json", 1327, 990, 337, 357,
        "6f3a9471e7e196d330de21f3f3de478130a8595284f91c834a83606353e0e219"),
    3: ("v4-3-outside-pool-n3-all44.json", 1304, 983, 321, 363,
        "bc3ff2acf193d095a1c1dd50243ff6dad952693b590fce521a5095760405428e"),
    4: ("v4-3-outside-pool-n4-all44.json", 1272, 976, 296, 347,
        "6877ed603f2a78cd334a530715328b36819892f4aa66d092149d47b4ea07018d"),
    5: ("v4-3-outside-pool-n5-all44.json", 1245, 959, 286, 346,
        "45da946af66899263e9e25c3fbb7e6eaf7054a1991405a1aa384cc469b95280e"),
    6: ("v4-3-outside-pool-n6-all44.json", 1368, 1093, 275, 323,
        "bf4491a0ef24aae41c2d391972e4b17e51d11cc8e81b937abbd590d28ca946aa"),
    7: ("v4-3-outside-pool-n7-all44.json", 1387, 1112, 275, 346,
        "c9a33147e219747b431c7622ca1e1f6f6202d472aad5790f8fef9b5485deded1"),
    8: ("v4-3-outside-pool-n8-all44.json", 1488, 1171, 317, 351,
        "9eb2e822bf066db7ecfd1542a68f00d2867c8072b539888d8a132a97c0897f29"),
}


def load(path):
    return json.loads(Path(path).read_text())


def outside(row):
    return bool(row.get("proxy") or row.get("tail") or row.get("synthetic"))


def identity(row):
    return (row.get("source_id"), row.get("capture_packet_id"), row.get("t"))


class OutsidePoolReplays(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = load(BASE)
        cls.docs = {night: load(REPLAYS / pinned[0])
                    for night, pinned in PINNED.items()}
        cls.base_outside = [row for row in cls.base["packets"] if outside(row)]
        cls.base_inworld = [row for row in cls.base["packets"] if not outside(row)]

    def test_files_are_frozen_hashed_and_metadata_matches(self):
        for night, pinned in PINNED.items():
            name, rows, proxy, tail, sources, digest = pinned
            raw = (REPLAYS / name).read_bytes()
            self.assertEqual(hashlib.sha256(raw).hexdigest(), digest, name)
            meta = self.docs[night]["outside_pool"]
            self.assertEqual(meta["schema"], "sfpp-outside-pool-v1")
            self.assertEqual((meta["night"], meta["nights"]), (night, NIGHTS))
            self.assertEqual(meta["night_rows"], rows, name)
            self.assertEqual(meta["night_proxy_rows"], proxy, name)
            self.assertEqual(meta["night_tail_rows"], tail, name)
            self.assertEqual(meta["night_sources"], sources, name)
            self.assertEqual(meta["in_world_rows"], len(self.base_inworld), name)
            for key, value in INPUT_SHA.items():
                self.assertEqual(meta[key], value, (name, key))
            out = [row for row in self.docs[night]["packets"] if outside(row)]
            self.assertEqual(len(out), rows, name)
            self.assertEqual(sum(bool(r.get("proxy")) for r in out), proxy, name)
            self.assertEqual(sum(bool(r.get("tail")) for r in out), tail, name)
            self.assertEqual(len({r["source_id"] for r in out}), sources, name)

    def test_nights_partition_the_base_outside_rows_and_keep_in_world_rows(self):
        seen = []
        for night in sorted(PINNED):
            doc = self.docs[night]
            self.assertEqual([r for r in doc["packets"] if not outside(r)],
                             self.base_inworld, night)
            self.assertEqual(doc["window"], self.base["window"], night)
            self.assertEqual(doc["mask"], self.base["mask"], night)
            out_ids = [identity(r) for r in doc["packets"] if outside(r)]
            self.assertTrue(set(out_ids) <= {identity(r) for r in self.base_outside}, night)
            expected = [identity(r) for r in self.base["packets"]
                        if outside(r) and identity(r) in set(out_ids)]
            self.assertEqual(out_ids, expected, night)
            seen.extend(out_ids)
        self.assertEqual(len(seen), len(self.base_outside))
        self.assertEqual(set(seen), {identity(r) for r in self.base_outside})
        self.assertEqual(len(set(seen)), len(seen))

    def test_rates_average_one_pooled_slot_and_sources_are_complete_sets(self):
        rates = [PINNED[n][1] / 6.0 for n in sorted(PINNED)]
        self.assertAlmostEqual(sum(PINNED[n][1] for n in PINNED) / 48.0, 221.6875, places=3)
        self.assertAlmostEqual(sum(rates) / len(rates), 221.6875, places=3)
        self.assertEqual(len({r["source_id"] for r in self.base_outside}), 628)
        union = set()
        for night in sorted(PINNED):
            out = [r for r in self.docs[night]["packets"] if outside(r)]
            union |= {r["source_id"] for r in out}
        self.assertEqual(union, {r["source_id"] for r in self.base_outside})


class OutsidePoolSpec(unittest.TestCase):
    def _spec(self):
        return load(SPEC)

    def test_spec_is_load_base_plus_pooled_control_and_per_night_cells(self):
        spec = self._spec()
        base = load(LOAD_BASE)
        self.assertEqual(spec["schema"], "sfpp-campaign-spec-v1")
        self.assertEqual(spec["name"], "v43m-outside-pool")
        self.assertEqual(spec["tool"], "campaign")
        self.assertEqual(spec["seeds"], SEEDS)
        self.assertEqual(spec["base"], base["base"])
        self.assertEqual(spec["arms"], base["arms"])
        cells = set(spec["cells"])
        self.assertIn("v43m-r1", cells)
        self.assertIn("v43m-dd-r1", cells)
        for night in range(1, NIGHTS + 1):
            self.assertIn("v43m-r1-pooln%d" % night, cells)
            self.assertIn("v43m-dd-r1-pooln%d" % night, cells)
        self.assertEqual(len(cells), 2 + 2 * NIGHTS)
        self.assertEqual(len(cells) * len(spec["arms"]) * len(SEEDS), 270)
        self.assertEqual(spec["cells"]["v43m-r1"], base["cells"]["v43m-r1"])
        self.assertEqual(spec["cells"]["v43m-dd-r1"], base["cells"]["v43m-dd-r1"])

    def test_variant_cells_use_their_night_replay_for_replay_and_source_fit(self):
        spec = self._spec()
        parser = campaign.build_parser(length_defaults="legacy")
        base = load(LOAD_BASE)
        for cell, flags in spec["cells"].items():
            replay = flags[flags.index("--replay") + 1]
            self.assertEqual(flags[flags.index("--source-fit") + 1], replay, cell)
            if "-pooln" in cell:
                night = int(cell.rsplit("-pooln", 1)[1])
                self.assertEqual(replay, "sfpp/replays/" + PINNED[night][0], cell)
                self.assertNotEqual(flags[flags.index("--replay") + 1],
                                    base["cells"]["v43m-r1"][1], cell)
            else:
                self.assertEqual(replay, "sfpp/replays/v4-3-pooled-0006-all44-slot1.json",
                                 cell)
            dedup = "--position-relay-dedup" in flags
            self.assertEqual(dedup, "-dd-" in cell, cell)
            for arm, aflags in spec["arms"].items():
                opts = parser.parse_args(spec["base"] + flags + aflags)
                self.assertEqual(opts.position_relay_dedup, dedup, (cell, arm))
                self.assertEqual(opts.invisible_traffic_scale, 1.0, (cell, arm))
                self.assertEqual(opts.rx_crc_share, 1.0, (cell, arm))
                self.assertEqual(opts.traffic_profile,
                                 "westcoast-v4-3-relays-measured", (cell, arm))


if __name__ == "__main__":
    unittest.main()
