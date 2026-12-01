"""The code stamp: content hashing, the campaign manifest, and the mixed-stamp refusal."""

import json
import os
import tempfile
import unittest
from pathlib import Path

from . import stamp as ST


class ContentHash(unittest.TestCase):
    def test_the_hash_covers_every_python_file_and_the_oracle(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sfpp = root / "sfpp"
            sfpp.mkdir()
            (sfpp / "a.py").write_text("one\n")
            first = ST.content_sha(root)
            (sfpp / "b.py").write_text("two\n")
            self.assertNotEqual(first, ST.content_sha(root))
            (sfpp / "oracle").write_bytes(b"binary")
            self.assertNotEqual(ST.content_sha(root), first)

    def test_the_stamp_names_the_commit_and_the_content(self):
        stamp = ST.compute(Path(__file__).resolve().parents[1])
        self.assertIn(":", stamp["stamp"])
        self.assertEqual(len(stamp["content_sha256"]), 64)
        self.assertIsInstance(stamp["dirty"], bool)

    def test_the_stamp_says_when_it_was_taken_without_changing_its_identity(self):
        from datetime import datetime, timezone
        root = Path(__file__).resolve().parents[1]
        before = datetime.now(timezone.utc).replace(microsecond=0)
        first = ST.compute(root)
        taken = datetime.fromisoformat(first["at_utc"])
        self.assertEqual(taken.utcoffset().total_seconds(), 0)
        self.assertGreaterEqual(taken, before)
        self.assertNotIn(first["at_utc"], first["stamp"])
        self.assertEqual(ST.compute(root)["stamp"], first["stamp"])


class Manifest(unittest.TestCase):
    def test_a_manifest_round_trips_and_a_changed_stamp_is_a_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "manifest.json"
            stamp = ST.write_manifest(path, Path(__file__).resolve().parents[1])
            self.assertIsNone(ST.manifest_mismatch(path, stamp))
            other = dict(stamp, stamp="someone-else")
            mismatch = ST.manifest_mismatch(path, other)
            self.assertEqual(mismatch["expected"], stamp["stamp"])
            self.assertEqual(mismatch["got"], "someone-else")

    def test_results_without_a_stamp_are_legacy_and_do_not_block_a_pool(self):
        legacy = [{"path": "a.json", "result": {}}, {"path": "b.json", "result": {}}]
        self.assertEqual(ST.stamp_mismatches(legacy), [])

    def test_mixed_stamps_are_listed(self):
        items = [
            {"path": "a.json", "result": {"stamp_start": {"stamp": "one"}}},
            {"path": "b.json", "result": {"stamp": "two"}},
        ]
        rows = ST.stamp_mismatches(items)
        self.assertEqual(rows, [("a.json", "one"), ("b.json", "two")])


class RunStamp(unittest.TestCase):
    def test_a_run_whose_stamp_moves_is_invalid(self):
        from . import bench

        previous = bench._STAMP_START
        bench._STAMP_START = {
            "commit": "old",
            "content_sha256": "x",
            "dirty": False,
            "stamp": "old:x",
        }
        try:
            result = bench.scenario_t2(
                arm="enum", preset="SHORT_FAST", n=2, seed=1, hours=0.01, behind=1
            )
        finally:
            bench._STAMP_START = previous
        self.assertFalse(result["stamp_ok"])
        self.assertTrue(result["invalid"])
        self.assertEqual(result["stamp_start"]["stamp"], "old:x")
        self.assertNotEqual(result["stamp_end"]["stamp"], "old:x")
        self.assertIn("stamp changed", result["invalid_reason"])


class InvalidResult(unittest.TestCase):
    def test_a_result_marked_invalid_is_refused_by_the_pooler(self):
        from . import scorecard as SC

        items = [
            {"path": "ok.json", "result": {"stamp_start": {"stamp": "one"},
                                            "stamp_end": {"stamp": "one"}}},
            {"path": "bad.json", "result": {"stamp_start": {"stamp": "one"},
                                             "stamp_end": {"stamp": "one"},
                                             "invalid": True}},
        ]
        with self.assertRaises(SystemExit) as caught:
            SC.check_stamps(items)
        self.assertIn("invalid results", str(caught.exception))
        self.assertIn("bad.json", str(caught.exception))

    def test_a_result_whose_stamp_moved_is_invalid_even_if_it_was_not_marked(self):
        result = {"stamp_start": {"stamp": "one"}, "stamp_end": {"stamp": "two"}}
        self.assertEqual(ST.result_invalid(result), "the start and end stamps differ")

    def test_a_campaign_refuses_a_dirty_tree_unless_allowed(self):
        import types
        from unittest import mock

        from . import campaign

        opts = types.SimpleNamespace(allow_dirty=False, allow_python_decoder=True)
        with mock.patch.object(ST, "git_state", return_value=("sha", True)):
            with self.assertRaises(SystemExit) as caught:
                campaign.run_once(opts, 1)
        self.assertIn("refuses a dirty tree", str(caught.exception))


class PairedRefusal(unittest.TestCase):
    def test_paired_refuses_results_with_different_stamps(self):
        from . import scorecard as SC

        def result(stamp):
            return {
                "sim_version": "test",
                "scenario": "T2",
                "preset": "NARROW_SLOW",
                "seed": 1,
                "region": "EU_N_868",
                "arm": "enum",
                "sfpp": {},
                "stamp_start": {"stamp": stamp},
                "stamp_end": {"stamp": stamp},
            }

        with tempfile.TemporaryDirectory() as tmp:
            for name, stamp in (("a.json", "one"), ("b.json", "two")):
                with open(os.path.join(tmp, name), "w", encoding="utf-8") as handle:
                    json.dump(result(stamp), handle)
            with self.assertRaises(SystemExit) as caught:
                SC.paired_groups(tmp)
        message = str(caught.exception)
        self.assertIn("different code stamps", message)
        self.assertIn("one", message)
        self.assertIn("two", message)


if __name__ == "__main__":
    unittest.main()
