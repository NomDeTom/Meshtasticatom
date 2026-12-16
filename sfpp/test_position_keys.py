"""Per-source position identity and change share on replay rows, legacy host-keyed fallback."""

import json
import random
import unittest
from pathlib import Path
from types import SimpleNamespace

from . import mesh as M
from . import replay as R

HERE = Path(__file__).resolve().parent


class _Out:
    proxy = False
    tail = False
    synthetic = False
    invisible = False
    origin_class = "in_world"
    source_ref = None
    replay_row = None


class _EmitMesh:
    def __init__(self):
        self.kwargs = None

    def node_origin_class(self, node):
        return "in_world"

    def originate(self, node, portnum, length, **kwargs):
        self.kwargs = dict(node=node, portnum=portnum, length=length, **kwargs)
        return _Out()


class _EmitGenerator:
    warmup_until_ms = 0
    warmup_ids = set()

    def __init__(self):
        self.mesh = _EmitMesh()
        self.counted = []

    def _count(self, kind, node):
        self.counted.append((kind, node))


def _mesh(host_share=0.0):
    conf = M.make_config(preset="MEDIUM_FAST", region="US")
    mesh = M.build(
        conf,
        3,
        3000.0,
        random.Random(1),
        min_dist=10.0,
        fixed_links={(0, 1): 20.0, (1, 0): 20.0},
        firmware_position_relay_dedup=True,
    )
    mesh.nodes[0].position_change_share = host_share
    return mesh


def _position_from_host(mesh, **kwargs):
    return mesh.originate(0, 3, 20, kind="position", **kwargs)


class ReplayRowFields(unittest.TestCase):
    def test_position_identity_and_share_reach_originate(self):
        gen = _EmitGenerator()
        R.emit(gen, {
            "t": 1.0, "src": 5, "portnum": 3, "length": 26, "proxy": True,
            "hop_limit": 2, "source_id": "abcd1234",
            "position_key": "abcd1234", "position_change_share": 0.25,
        })
        self.assertEqual(gen.mesh.kwargs["position_key"], "abcd1234")
        self.assertEqual(gen.mesh.kwargs["position_change_share"], 0.25)

    def test_a_legacy_row_passes_neither_field(self):
        gen = _EmitGenerator()
        R.emit(gen, {"t": 1.0, "src": 5, "portnum": 3, "length": 26,
                     "proxy": True, "hop_limit": 2})
        self.assertNotIn("position_key", gen.mesh.kwargs)
        self.assertNotIn("position_change_share", gen.mesh.kwargs)


class MeshPositionIdentity(unittest.TestCase):
    def test_packet_and_relay_copy_carry_the_fields(self):
        mesh = _mesh()
        packet = _position_from_host(mesh, position_key="srcA",
                                     position_change_share=0.5)
        self.assertEqual(packet.position_key, "srcA")
        self.assertEqual(packet.position_change_share, 0.5)
        clone = packet.copy()
        self.assertEqual(clone.position_key, "srcA")
        self.assertEqual(clone.position_change_share, 0.5)
        self.assertEqual(clone.position_cell, packet.position_cell)

    def test_two_sources_on_one_host_do_not_share_the_dedup_cache(self):
        mesh = _mesh()
        first_a = _position_from_host(mesh, position_key="A", position_change_share=0.0)
        first_b = _position_from_host(mesh, position_key="B", position_change_share=0.0)
        second_a = _position_from_host(mesh, position_key="A", position_change_share=0.0)
        mesh._receive(1, first_a, -40.0)
        mesh._receive(1, first_b, -40.0)
        self.assertEqual(mesh.stats["position_dedup_drops"], 0)
        mesh._receive(1, second_a, -40.0)
        self.assertEqual(mesh.stats["position_dedup_drops"], 1)
        self.assertEqual({str(k) for k in mesh.nodes[1].tm_position}, {"A", "B"})

    def test_a_source_change_share_passes_changed_cells(self):
        mesh = _mesh()
        first = _position_from_host(mesh, position_key="C", position_change_share=1.0)
        second = _position_from_host(mesh, position_key="C", position_change_share=1.0)
        self.assertNotEqual(first.position_cell, second.position_cell)
        mesh._receive(1, first, -40.0)
        mesh._receive(1, second, -40.0)
        self.assertEqual(mesh.stats["position_dedup_drops"], 0)

    def test_legacy_rows_keep_host_key_and_host_share(self):
        mesh = _mesh(host_share=0.0)
        first = _position_from_host(mesh)
        second = _position_from_host(mesh)
        self.assertIsNone(first.position_key)
        self.assertIsNone(first.position_change_share)
        mesh._receive(1, first, -40.0)
        mesh._receive(1, second, -40.0)
        self.assertEqual(mesh.stats["position_dedup_drops"], 1)
        self.assertEqual([k for k in mesh.nodes[1].tm_position], [0])

        moved = _mesh(host_share=1.0)
        first = _position_from_host(moved)
        second = _position_from_host(moved)
        self.assertNotEqual(first.position_cell, second.position_cell)
        moved._receive(1, first, -40.0)
        moved._receive(1, second, -40.0)
        self.assertEqual(moved.stats["position_dedup_drops"], 0)

    def test_an_out_of_range_share_is_refused(self):
        mesh = _mesh()
        with self.assertRaises(ValueError):
            _position_from_host(mesh, position_key="bad", position_change_share=1.5)


class ReplayFiles(unittest.TestCase):
    NAMES = (
        "v4-3-pooled-0006-all44-slot1.json",
        "v4-3-hidden-hosts-k016-all44-slot1.json",
    )

    def test_outside_rows_carry_a_source_key_and_change_share(self):
        for name in self.NAMES:
            doc = json.loads((HERE / "replays" / name).read_text())
            outside = [row for row in doc["packets"]
                       if row.get("proxy") or row.get("tail")]
            self.assertTrue(outside, name)
            for row in outside:
                key = row.get("position_key")
                self.assertTrue(isinstance(key, str) and key, (name, row))
                self.assertEqual(key, row.get("source_id"), (name, row))
                share = row.get("position_change_share")
                self.assertTrue(isinstance(share, (int, float)), (name, row))
                self.assertGreaterEqual(share, 0.0, (name, row))
                self.assertLessEqual(share, 1.0, (name, row))
            for row in doc["packets"]:
                if not (row.get("proxy") or row.get("tail")):
                    self.assertNotIn("position_key", row, name)
                    self.assertNotIn("position_change_share", row, name)


if __name__ == "__main__":
    unittest.main()
