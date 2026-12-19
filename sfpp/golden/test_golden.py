"""The golden manifest and comparator reject real drift and ignore only bookkeeping."""

import copy
import json
import tempfile
import unittest
from pathlib import Path

from . import check_golden as G


class GoldenManifest(unittest.TestCase):
    def test_the_stored_golden_and_manifest_verify(self):
        self.assertEqual(G.verify_manifest(), [])

    def test_capture_golden_manifest_verifies(self):
        self.assertEqual(G.verify_capture_manifest(), [])

    def test_the_stored_goldens_pair_with_themselves(self):
        manifest = G.load_json(G.MANIFEST)
        for seed in manifest["seeds"]:
            stored = G.load_json(G.ROOT / manifest["runs"][str(seed)]["path"])
            self.assertEqual(G.diff_docs(stored, copy.deepcopy(stored)), [])

    def test_the_stored_legacy_golden_decompresses_to_the_manifest_hash(self):
        manifest = G.load_json(G.MANIFEST)
        for seed in manifest["seeds"]:
            doc = G.load_legacy_doc(seed, manifest)
            self.assertEqual(doc["seed"], seed)


class GoldenCompare(unittest.TestCase):
    def _base(self):
        return {
            "seed": 7,
            "transport": "55b9601",
            "wall_seconds": 33.6,
            "stamp": {"commit": "aaa", "content_sha256": "x", "at_utc": "y"},
            "stamp_start": {"commit": "aaa", "at_utc": "y"},
            "stamp_end": {"commit": "aaa", "at_utc": "z"},
            "opts": {"out": "/home/runner/work/out.json", "hours": 6, "seed": 7},
            "world": {"path": "sfpp/worlds/290_westcoast-v4-3-relays/topology.json",
                      "sha256": "abfc"},
            "traffic": {"airtime_ms": 123.0, "counts": [1, 2, 3]},
        }

    def test_time_run_id_and_output_path_are_ignored(self):
        stored = self._base()
        new = copy.deepcopy(stored)
        new["transport"] = "0dfcd4d"
        new["wall_seconds"] = 99.0
        new["stamp"] = {"commit": "bbb", "content_sha256": "z", "at_utc": "later"}
        new["stamp_start"] = {"commit": "bbb", "at_utc": "later"}
        new["stamp_end"] = {"commit": "bbb", "at_utc": "still later"}
        new["opts"]["out"] = "/tmp/other/golden.json"
        self.assertEqual(G.diff_docs(stored, new), [])

    def test_fingerprint_ignores_only_bookkeeping(self):
        stored = self._base()
        new = copy.deepcopy(stored)
        new["opts"]["out"] = "different.json"
        new["stamp"]["commit"] = "bbb"
        self.assertEqual(G.fingerprint(stored), G.fingerprint(new))
        new["traffic"]["counts"][0] += 1
        self.assertNotEqual(G.fingerprint(stored), G.fingerprint(new))

    def test_a_measurement_difference_is_reported(self):
        stored = self._base()
        new = copy.deepcopy(stored)
        new["traffic"]["airtime_ms"] = 124.0
        differences = G.diff_docs(stored, new)
        self.assertEqual(len(differences), 1)
        self.assertEqual(differences[0][0], "traffic.airtime_ms")

    def test_a_list_length_difference_is_reported(self):
        stored = self._base()
        new = copy.deepcopy(stored)
        new["traffic"]["counts"].append(4)
        differences = G.diff_docs(stored, new)
        self.assertTrue(any("counts.length" in row[0] for row in differences))

    def test_world_hash_and_other_options_are_not_ignored(self):
        stored = self._base()
        new = copy.deepcopy(stored)
        new["world"]["sha256"] = "changed"
        new["opts"]["hours"] = 7
        paths = [row[0] for row in G.diff_docs(stored, new)]
        self.assertIn("world.sha256", paths)
        self.assertIn("opts.hours", paths)

    def test_boolean_and_integer_are_distinct(self):
        self.assertTrue(G.diff_docs({"ok": True}, {"ok": 1}))

    def test_extra_and_missing_measurement_fields_are_reported(self):
        stored = self._base()
        new = copy.deepcopy(stored)
        del new["traffic"]["airtime_ms"]
        new["traffic"]["extra"] = 1
        paths = [row[0] for row in G.diff_docs(stored, new)]
        self.assertIn("traffic.airtime_ms", paths)
        self.assertIn("traffic.extra", paths)

    def test_legacy_check_accepts_recorded_flags_and_rejects_measurement_drift(self):
        manifest = G.load_json(G.MANIFEST)
        for seed in manifest["seeds"]:
            with tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / manifest["arm"] / f"{manifest['cell']}__s{seed:02d}.json"
                path.parent.mkdir(parents=True)
                doc = G.load_legacy_doc(seed, manifest)
                doc.setdefault("opts", {}).update({
                    "busy_union": "legacy", "capture_lock": "legacy",
                    "position_dedup_order": "legacy", "interval_units": "legacy",
                    "prune_overlap": "legacy", "retry_defer_queued": "legacy",
                    "dupe_reack": "legacy", "payload_free_texts": "legacy",
                    "availability_key": "fixed",
                })
                path.write_text(json.dumps(doc))
                self.assertEqual(G.check_legacy_seed(seed, folder), 0)
                doc["traffic"]["airtime_ms"] += 1.0
                path.write_text(json.dumps(doc))
                self.assertEqual(G.check_legacy_seed(seed, folder), 1)

    def test_check_seed_finds_one_produced_document_and_compares(self):
        manifest = G.load_json(G.MANIFEST)
        for seed in manifest["seeds"]:
            with tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / manifest["arm"] / f"{manifest['cell']}__s{seed:02d}.json"
                path.parent.mkdir(parents=True)
                path.write_text((G.ROOT / manifest["runs"][str(seed)]["path"]).read_text())
                self.assertEqual(G.check_seed(seed, folder), 0)
                data = json.loads(path.read_text())
                data["seed"] = 99
                path.write_text(json.dumps(data))
                self.assertEqual(G.check_seed(seed, folder), 1)


if __name__ == "__main__":
    unittest.main()
