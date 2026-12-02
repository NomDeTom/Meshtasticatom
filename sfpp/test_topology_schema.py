"""The topology loader refuses a schema it does not know, and every committed world names one."""

import json
import tempfile
import unittest
from pathlib import Path

from . import topology_real as T


def _write(root, name, payload):
    path = Path(root) / name
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


class Schema(unittest.TestCase):
    def test_a_v3_world_still_loads(self):
        payload = {
            "schema": "sfpp-topology-v3",
            "nodes": [{"index": 0, "x": 0.0, "y": 0.0}],
            "links": [],
        }
        with tempfile.TemporaryDirectory() as tmp:
            scenario = T.load_topology(_write(tmp, "v3.json", payload))
        self.assertEqual(scenario.node_count, 1)

    def test_a_v4_world_loads(self):
        payload = {
            "schema": "sfpp-topology-v4",
            "nodes": [{"index": 0, "x": 0.0, "y": 0.0}],
            "links": [],
        }
        with tempfile.TemporaryDirectory() as tmp:
            scenario = T.load_topology(_write(tmp, "v4.json", payload))
        self.assertEqual(scenario.node_count, 1)

    def test_an_unknown_schema_is_refused(self):
        payload = {
            "schema": "sfpp-topology-v999",
            "nodes": [{"index": 0, "x": 0.0, "y": 0.0}],
            "links": [],
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = _write(tmp, "v999.json", payload)
            with self.assertRaises(ValueError) as caught:
                T.load_topology(path)
        self.assertIn("unknown schema", str(caught.exception))

    def test_a_file_without_a_schema_is_refused(self):
        payload = {"nodes": [{"index": 0, "x": 0.0, "y": 0.0}], "links": []}
        with tempfile.TemporaryDirectory() as tmp:
            path = _write(tmp, "bare.json", payload)
            with self.assertRaises(ValueError) as caught:
                T.load_topology(path)
        self.assertIn("no schema", str(caught.exception))

    def test_every_committed_world_has_a_schema(self):
        root = Path(__file__).resolve().parent / "worlds"
        worlds = []
        for path in root.rglob("*.json"):
            payload = json.loads(path.read_text(encoding="utf-8"))
            if "nodes" in payload and "links" in payload:
                worlds.append((path, payload))
        self.assertTrue(worlds)
        for path, payload in worlds:
            self.assertIn("schema", payload, str(path))
            self.assertIn(payload["schema"], T.TOPOLOGY_SCHEMAS, str(path))


if __name__ == "__main__":
    unittest.main()
