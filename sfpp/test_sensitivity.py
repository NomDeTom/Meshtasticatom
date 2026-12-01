"""The switch-sensitivity summary: a moved metric is named, an unmoved arm is INERT."""

import json
import tempfile
import unittest
from pathlib import Path

from . import sensitivity as S


def _row(airtime, collision=3, cell="mesh"):
    return {
        "sim_version": "test",
        "cell": cell,
        "baseline": False,
        "scorecard": {"airtime": {"per_node": {"sfpp_s": [1.0]}}},
        "traffic": {
            "lost_to_collision": collision,
            "rebroadcasts": 10,
            "airtime_by_kind": {"text": airtime},
        },
    }


class Summary(unittest.TestCase):
    def _out(self, tmp):
        out = Path(tmp)
        for arm, row in (
            ("baseline", _row(10.0)),
            ("capture", _row(10.0, collision=9)),
            ("inert", _row(10.0)),
        ):
            directory = out / arm
            directory.mkdir()
            (directory / "mesh__s01.json").write_text(json.dumps(row), encoding="utf-8")
        return out

    def test_a_changed_metric_is_named_and_an_unchanged_arm_is_inert(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = self._out(tmp)
            report = S.compare(S.results(out))
        self.assertTrue(report["inert"]["mesh"]["inert"])
        self.assertFalse(report["capture"]["mesh"]["inert"])
        self.assertEqual(
            report["capture"]["mesh"]["moved"]["collisions"]["to"], 9.0
        )

    def test_it_writes_the_two_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = self._out(tmp)
            report = S.compare(S.results(out))
            S.write(out, report)
            self.assertTrue((out / "sensitivity.json").is_file())
            self.assertIn("INERT", (out / "sensitivity.md").read_text())


if __name__ == "__main__":
    unittest.main()
