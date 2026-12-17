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
    "stacked_replay_sha256": "983773867df4f89182b60844dacdc4b8ec911714d91cb9722e841f8c25ed1045",
    "capture_db_sha256": "cc5d0480e17a6526ce1802b0afaa5911c393f1df0041703296879c08436c64c3",
}
# night: (file, outside rows, proxy, tail, sources, sha256)
PINNED = {
    1: ("v4-3-outside-pool-n1-all44.json", 1445, 864, 581, 390,
        "68b728ba1029e1038e22d404e5c4a16d0a7aa8705f9b71597b1cc62836c242c1"),
    2: ("v4-3-outside-pool-n2-all44.json", 1920, 990, 930, 386,
        "766eec2dcc6bb31c97de05fa653b5a625daa5d7930967add50f1b1c603241ecc"),
    3: ("v4-3-outside-pool-n3-all44.json", 1820, 983, 837, 397,
        "3d637e64a496f06292038790bc99536f4968daf347c073e065ab191395346285"),
    4: ("v4-3-outside-pool-n4-all44.json", 1481, 976, 505, 383,
        "25b10c5974307fb807cd9a391c6253d5e502a3cbac2555abcfc12394c49eff37"),
    5: ("v4-3-outside-pool-n5-all44.json", 1532, 959, 573, 384,
        "7f4a5fa7ad30b559556555139f89e69f071dc9e050d0b7584ca17d886dcd9d21"),
    6: ("v4-3-outside-pool-n6-all44.json", 2241, 1093, 1148, 362,
        "bd1841a27734ddce67181cbbc2a289e29543530423ed9517e219a59b92a2ba49"),
    7: ("v4-3-outside-pool-n7-all44.json", 2309, 1112, 1197, 383,
        "7bc168caf591b53c2c4678cb668f00a1e10a4bd328d068452b94804b619dbf00"),
    8: ("v4-3-outside-pool-n8-all44.json", 2420, 1171, 1249, 394,
        "e09cee6c727d942365b251c7b2edc48e3e2144fcf455b351e10d9e256caefef7"),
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
        self.assertAlmostEqual(sum(PINNED[n][1] for n in PINNED) / 48.0, 316.0, places=3)
        self.assertAlmostEqual(sum(rates) / len(rates), 316.0, places=3)
        self.assertEqual(len({r["source_id"] for r in self.base_outside}), 691)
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
        parser = campaign.build_parser()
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
