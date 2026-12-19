"""The publication check follows the manifest's durations, so a longer replay is accepted when declared."""
import hashlib
import json
import unittest
from pathlib import Path

from sfpp import publication_check as P

DATA = Path(__file__).resolve().parent / "fidelity"

LO = 1_700_000_000
DAY = 86400
OK_MASK = {"1": [[LO - 100, LO + DAY + 100]]}


def doc(hours, lo=LO, **extra):
    return {"window": [lo, lo + hours * 3600], "mask": {}, "packets": [], **extra}


class Durations(unittest.TestCase):
    def test_six_hour_default(self):
        self.assertEqual(P.problems("a.json", doc(6), {}), [])
        self.assertTrue(P.problems("a.json", doc(24), {}))

    def test_declared_longer_replay_passes(self):
        manifest = {"duration_s": 21600, "durations_s": {"long.json": DAY}}
        self.assertEqual(P.problems("long.json", doc(24), manifest), [])
        self.assertTrue(P.problems("other.json", doc(24), manifest))

    def test_a_longer_window_than_declared_is_refused(self):
        self.assertTrue(P.problems("long.json", doc(36), {"durations_s": {"long.json": DAY}}))

    def test_one_manifest_duration_applies_to_every_file(self):
        self.assertEqual(P.problems("x.json", doc(36), {"duration_s": 36 * 3600}), [])


class Contents(unittest.TestCase):
    def test_mask_spans_must_stay_inside_the_window_and_half_window(self):
        manifest = {"duration_s": DAY}
        self.assertEqual(P.problems("m.json", doc(24, mask=OK_MASK), manifest), [])
        late = doc(24, mask={"1": [[LO, LO + DAY + 301]]})
        self.assertTrue(P.problems("m.json", late, manifest))

    def test_packets_must_fall_inside_the_window(self):
        manifest = {"duration_s": DAY}
        self.assertEqual(P.problems("p.json", doc(24, packets=[{"t": LO + DAY - 1}]), manifest), [])
        self.assertTrue(P.problems("p.json", doc(24, packets=[{"t": LO + DAY}]), manifest))

    def test_missing_or_non_finite_window_is_refused(self):
        for bad in ({}, {"window": [1]}, {"window": [LO, float("inf")]}, {"window": "x"}):
            with self.subTest(bad=bad):
                self.assertTrue(P.problems("a.json", bad, {}))


class PublishedFiles(unittest.TestCase):
    def test_every_published_replay_and_mask_passes_against_the_manifest(self):
        manifest = json.loads((DATA / "manifest.json").read_bytes())
        checked = 0
        for name, digest in manifest["files"].items():
            data = (DATA / name).read_bytes()
            self.assertEqual(digest, hashlib.sha256(data).hexdigest())
            doc = json.loads(data)
            if "window" in doc:
                self.assertEqual(P.problems(name, doc, manifest), [], name)
                checked += 1
        self.assertGreaterEqual(checked, 16)


if __name__ == "__main__":
    unittest.main()
