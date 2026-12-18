"""Bug 12: outside row thinning uses stable capture identity; variants stay paired.

The old thinning hash included the replay row index and mutable fields (length,
hop_limit, src/host, flags, position metadata), so a field-only rebuild drew a new
outside sample.  The committed slot1 subset now comes from hashing only the stable
capture identity (source_id, capture_packet_id, t) per outside class, and every
variant built from it keeps the same capture identities (except the deliberate drop
and split-source dials).
"""

import collections
import hashlib
import json
import unittest
from pathlib import Path

from . import replay

REPLAYS = Path(__file__).resolve().parent / "replays"
BASE = "v4-3-pooled-0006-all44.json"
SLOT1 = "v4-3-pooled-0006-all44-slot1.json"
SLOT1_SHA256 = "473774518d1d11c413f6e256af8c9f29027fda671dd2109a9e62de3d4e4323a7"


def load(name):
    return json.loads((REPLAYS / name).read_text())


def is_outside(row):
    return bool(row.get("proxy") or row.get("tail") or row.get("hidden_host"))


def identity(row):
    return (row.get("source_id"), row.get("capture_packet_id"), row.get("t"))


def capture_identity_pair(row):
    return (row.get("capture_packet_id"), row.get("t"))


def thin_select(packets, divisor=8):
    """Mirror build_v43_traffic.thin_outside's stable-identity selection."""
    groups = collections.defaultdict(list)
    for index, row in enumerate(packets):
        cls = "proxy" if row.get("proxy") else "tail" if row.get("tail") else "other"
        if cls == "other":
            groups[cls].append((None, index, row))
            continue
        key = hashlib.blake2b(
            json.dumps(list(identity(row)), separators=(",", ":")).encode(),
            digest_size=8,
        ).hexdigest()
        groups[cls].append((key, index, row))
    kept = []
    for cls in ("proxy", "tail"):
        rows = sorted(groups[cls], key=lambda item: (item[0], item[1]))
        target = int(round(len(rows) / float(divisor)))
        kept.extend((index, row) for _, index, row in rows[:target])
    kept.extend((index, row) for _, index, row in groups["other"])
    kept.sort(key=lambda item: item[0])
    return [row for _, row in kept]


class StableThinning(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.stacked = load(BASE)
        cls.slot1 = load(SLOT1)
        cls.base_ids = [identity(row) for row in cls.slot1["packets"]
                        if is_outside(row)]

    def test_field_only_changes_keep_100_percent_of_identities(self):
        original = thin_select(self.stacked["packets"], divisor=8)
        mutated = []
        for index, row in enumerate(self.stacked["packets"]):
            row = dict(row)
            if is_outside(row):
                row["length"] = 145 if index % 3 == 0 else 18
                row["hop_limit"] = 7 - (index % 5)
                row["src"] = (int(row["src"]) + 11) % 290
                row["cosine"] = 0.5 + (index % 50) / 100.0
                row["position_change_share"] = 0.25
                row["position_key"] = row.get("source_id")
            mutated.append({key: row[key] for key in reversed(list(row))})
        changed = thin_select(mutated, divisor=8)
        self.assertEqual(
            [identity(row) for row in original if is_outside(row)],
            [identity(row) for row in changed if is_outside(row)],
        )
        self.assertEqual(
            [identity(row) for row in original if is_outside(row)],
            self.base_ids,
        )
        self.assertEqual(len(self.base_ids), len(set(self.base_ids)))

    def test_variants_keep_capture_identities_paired_with_slot1(self):
        for path in sorted(REPLAYS.glob("v4-3-*.json")):
            if path.name in (SLOT1, BASE) or not path.name.endswith("-slot1.json"):
                continue
            doc = load(path.name)
            rows = [row for row in doc["packets"] if is_outside(row)]
            self.assertTrue(rows, path.name)
            for row in rows:
                self.assertIsInstance(row.get("capture_packet_id"), int, path.name)
            got = [identity(row) for row in rows]
            if "outside-unheard-drop" in path.name:
                self.assertLess(len(got), len(self.base_ids), path.name)
                # Removed rows preserve the base order as a subsequence.
                it = iter(self.base_ids)
                self.assertTrue(all(any(item == base for base in it) for item in got),
                                path.name)
            elif "-split" in path.name:
                self.assertEqual(
                    [capture_identity_pair(row) for row in rows],
                    [capture_identity_pair(row) for row in self.slot1["packets"]
                     if is_outside(row)],
                    path.name,
                )
            else:
                self.assertEqual(got, self.base_ids, path.name)

    def test_variants_keep_the_canonical_proxy_tail_origin_class(self):
        class Mesh:
            def node_origin_class(self, node):
                return "in_world"

        def base_class(row):
            return "tail" if row.get("tail") else "proxy"

        slot1 = load(SLOT1)
        base_rows = [row for row in slot1["packets"] if is_outside(row)]
        base_by_pair = {capture_identity_pair(row): base_class(row) for row in base_rows}
        mesh = Mesh()
        for path in sorted(REPLAYS.glob("v4-3-*.json")):
            if path.name in (SLOT1, BASE) or not path.name.endswith("-slot1.json"):
                continue
            doc = load(path.name)
            rows = [row for row in doc["packets"] if is_outside(row)]
            for row in rows:
                pair = capture_identity_pair(row)
                self.assertIsInstance(row.get("capture_packet_id"), int, path.name)
                self.assertEqual(
                    replay.row_origin_class(mesh, row), base_by_pair[pair], path.name)

    def test_slot1_identity_sequence_and_file_hash_are_pinned(self):
        import hashlib as H
        self.assertEqual(
            H.sha256((REPLAYS / SLOT1).read_bytes()).hexdigest(),
            SLOT1_SHA256,
        )
        self.assertEqual(len(self.base_ids), 1330)


if __name__ == "__main__":
    unittest.main()
