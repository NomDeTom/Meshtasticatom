"""The v4-4 world, profiles, replays, masks and ten spec skeletons."""

import json
import unittest
from pathlib import Path

from . import campaign
from . import traffic as T

ROOT = Path(__file__).resolve().parent
WORLD = "275_westcoast-v4-4"
BASE_NODES = 229
NOBIT_NODES = 46
OBSERVERS = 43
SEEDS = [7, 11, 13, 17, 19]
PROFILE_MEASURED = "westcoast-v4-4-relays-measured"
PROFILE_FITPOOL = "westcoast-v4-4-relays-measured-fitpool"
PROFILE_ROLE_MEAN = "westcoast-v4-4-relays-nobit-filtered"
SPECS = (
    "v44m-cmp-global", "v44m-cmp-packet", "v44m-cmp-presence",
    "v44m-dd-cmp-global", "v44m-dd-cmp-packet", "v44m-dd-cmp-presence",
    "v44m-r1-cmp-packet", "v44m-r1-cmp-presence",
    "v44m-dd-r1-cmp-packet", "v44m-dd-r1-cmp-presence",
)
STACKED = "sfpp/replays/v4-4-pooled-6h-all44.json"
SLOT1 = "sfpp/replays/v4-4-pooled-6h-all44-slot1.json"
MASK = f"sfpp/worlds/{WORLD}/{WORLD}-mask-all44.json"


class V44WorldFiles(unittest.TestCase):
    def test_world_folder_and_masks(self):
        folder = ROOT / "worlds" / WORLD
        topo = json.loads((folder / "topology.json").read_text())
        self.assertEqual(topo["node_count"], BASE_NODES + NOBIT_NODES)
        self.assertEqual(len(topo["nodes"]), BASE_NODES + NOBIT_NODES)
        self.assertEqual(sum(1 for n in topo["nodes"] if n.get("nobit")), NOBIT_NODES)
        self.assertEqual(topo["observer_count"], OBSERVERS)
        self.assertEqual(len(topo["links"]), 1836)
        obs = {n["index"] for n in topo["nodes"] if n.get("observer")}
        self.assertEqual(len(obs), OBSERVERS)
        nobit = json.loads((folder / "nobit-indices.json").read_text())
        self.assertEqual(nobit["indices"], list(range(BASE_NODES, len(topo["nodes"]))))
        dedup = json.loads((folder / "topology-dedup.json").read_text())
        self.assertTrue(all("position_change_share" in n for n in dedup["nodes"]))
        all44 = json.loads((folder / f"{WORLD}-mask-all44.json").read_text())
        self.assertEqual(set(int(k) for k in all44["mask"]), obs)
        self.assertEqual(all44["observers_fixed"], 44)
        self.assertEqual(all44["observers_mapped"], OBSERVERS)
        self.assertEqual(all44["observers_missing_from_world"], 1)
        held = sorted(folder.glob(f"{WORLD}-mask-heldout-*.json"))
        self.assertEqual(len(held), 8)
        for path in held:
            doc = json.loads(path.read_text())
            self.assertTrue(doc["window"][1] > doc["window"][0])
            self.assertTrue(doc["mask"])
            self.assertTrue(set(int(k) for k in doc["mask"]) <= obs)
            self.assertEqual(doc["observers_fixed"], 44)
            self.assertEqual(doc["observers_mapped"], OBSERVERS)
            self.assertEqual(doc["observers_missing_from_world"], 1)
            self.assertIn("rule", doc)

    def test_three_profiles_register_and_match_the_world(self):
        for name in (PROFILE_MEASURED, PROFILE_FITPOOL, PROFILE_ROLE_MEAN):
            self.assertIn(name, T.PROFILES)
            doc = T.profile_document(name)
            self.assertEqual(doc["world"], WORLD, name)
            self.assertEqual(doc["node_count"], BASE_NODES + NOBIT_NODES, name)
            self.assertTrue(T.mix_for_profile(name), name)
        measured = T.profile_document(PROFILE_MEASURED)
        self.assertEqual(len(measured["measured_relays"]["relay_indices"]), NOBIT_NODES)
        fitpool = T.profile_document(PROFILE_FITPOOL)
        self.assertTrue(fitpool.get("source_fit_active_senders"))
        self.assertEqual(len(fitpool["fitpool_rates"]["windows"]), 8)
        self.assertEqual(fitpool["fitpool_rates"]["node_range"], [0, BASE_NODES - 1])
        active = measured["source_fit_active_senders"]
        self.assertEqual(active, fitpool["source_fit_active_senders"])
        self.assertEqual(len(active), 252)
        self.assertIn(128, active)
        self.assertIn(138, active)
        self.assertNotIn(239, active)
        self.assertNotIn(243, active)

    def test_all_four_replays_carry_source_position_keys(self):
        replays = ROOT / "replays"
        names = ("v4-4-pooled-6h.json", "v4-4-pooled-6h-slot1.json",
                 "v4-4-pooled-6h-all44.json", "v4-4-pooled-6h-all44-slot1.json")
        for name in names:
            doc = json.loads((replays / name).read_text())
            outside = [p for p in doc["packets"] if p.get("proxy") or p.get("tail")]
            self.assertTrue(outside, name)
            self.assertTrue(all(p.get("position_key") == p.get("source_id")
                                for p in outside), name)
            self.assertTrue(all(isinstance(p.get("position_change_share"), (int, float))
                                for p in outside), name)
            ids = {p["source_id"] for p in outside}
            keys = {p["position_key"] for p in outside}
            self.assertEqual(keys, ids, name)
            hosts = {}
            for p in outside:
                hosts.setdefault(p["src"], set()).add(p["source_id"])
            self.assertGreater(len(ids), len(hosts), name)
            self.assertTrue(any(p["position_change_share"] > 0 for p in outside), name)

    def test_replays_are_four_v44_all44_variants(self):
        replays = ROOT / "replays"
        stacked = json.loads((replays / "v4-4-pooled-6h-all44.json").read_text())
        slot1 = json.loads((replays / "v4-4-pooled-6h-all44-slot1.json").read_text())
        self.assertEqual(len(stacked["mask"]), OBSERVERS)
        self.assertEqual(len(slot1["mask"]), OBSERVERS)
        self.assertEqual(stacked["window"], slot1["window"])
        self.assertGreater(len(stacked["packets"]), len(slot1["packets"]))
        self.assertTrue(any(p.get("synthetic_role") for p in stacked["packets"]))
        outside = lambda rows: sum(1 for p in rows if p.get("proxy") or p.get("tail"))
        self.assertLess(outside(slot1["packets"]), outside(stacked["packets"]))
        for row in stacked["packets"]:
            if not (row.get("proxy") or row.get("tail")):
                self.assertLess(int(row["src"]), BASE_NODES + NOBIT_NODES)


class V44SpecSkeletons(unittest.TestCase):
    def _spec(self, name):
        return json.loads((ROOT / "campaigns" / f"{name}.json").read_text())

    def test_ten_specs_with_families_arms_and_seeds(self):
        counts = {"global": 11, "packet": 6, "presence": 7}
        for name in SPECS:
            spec = self._spec(name)
            self.assertEqual(spec["schema"], "sfpp-campaign-spec-v1", name)
            self.assertEqual(spec["tool"], "campaign", name)
            self.assertEqual(spec["seeds"], SEEDS, name)
            self.assertNotIn("commit", spec, name)
            family = name.rsplit("-", 1)[-1]
            self.assertEqual(len(spec["arms"]), counts[family], name)
            for arm in spec["arms"]:
                self.assertTrue(arm.startswith(name + "-"), arm)

    def test_no_source_hop_map_and_measured_flags(self):
        for name in SPECS:
            spec = self._spec(name)
            texts = list(spec["base"]) + [x for c in spec["cells"].values() for x in c]
            self.assertNotIn("--source-hop-map", texts, name)
            self.assertEqual(spec["base"][spec["base"].index("--hours") + 1], "6", name)
            self.assertEqual(spec["base"][spec["base"].index("--preset") + 1],
                             "MEDIUM_FAST", name)

    def test_cells_use_v44_world_profiles_masks_and_replays(self):
        for name in SPECS:
            spec = self._spec(name)
            parser = campaign.build_parser()
            slot1 = "-r1-" in name
            dedup = "-dd-" in name
            replay = SLOT1 if slot1 else STACKED
            for cell, flags in spec["cells"].items():
                args = spec["base"] + flags
                opts = parser.parse_args(args)
                self.assertEqual(opts.topology_file,
                                 f"sfpp/worlds/{WORLD}/topology-dedup.json"
                                 if dedup else f"sfpp/worlds/{WORLD}/topology.json")
                self.assertEqual(opts.traffic_profile,
                                 PROFILE_ROLE_MEAN if cell == "v44" else PROFILE_MEASURED)
                self.assertEqual(opts.replay, replay)
                self.assertEqual(opts.source_fit, replay)
                self.assertEqual(opts.observer_uptime_mask, MASK)
                self.assertEqual(opts.position_relay_dedup, dedup)
                self.assertNotIn("--source-hop-map", args)

    def test_dd_family_has_measured_and_sensitivity_cells(self):
        for name in ("v44m-dd-cmp-global", "v44m-dd-cmp-packet",
                     "v44m-dd-cmp-presence"):
            spec = self._spec(name)
            self.assertEqual(sorted(spec["cells"]), ["v44", "v44m"], name)
        for name in ("v44m-cmp-global", "v44m-cmp-packet", "v44m-cmp-presence",
                     "v44m-r1-cmp-packet", "v44m-r1-cmp-presence",
                     "v44m-dd-r1-cmp-packet", "v44m-dd-r1-cmp-presence"):
            spec = self._spec(name)
            self.assertEqual(len(spec["cells"]), 1, name)
            self.assertIn("v44m", next(iter(spec["cells"])), name)


if __name__ == "__main__":
    unittest.main()
