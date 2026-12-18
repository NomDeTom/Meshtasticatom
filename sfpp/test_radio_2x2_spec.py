"""Radio 2x2 spec: the load base with four busy-union/capture-lock cells."""

import json
import unittest
from pathlib import Path

from . import campaign
from . import campaign_runner

ROOT = Path(__file__).resolve().parent
SPEC = ROOT / "campaigns" / "v43m-radio-2x2.json"
LOAD = ROOT / "campaigns" / "v43m-load-base.json"

CONFIGS = {
    "0": ("off", "off"),
    "a": ("exact", "off"),
    "b": ("off", "consistent"),
    "ab": ("exact", "consistent"),
}


class Radio2x2Spec(unittest.TestCase):
    def _spec(self):
        return json.loads(SPEC.read_text())

    def test_spec_is_load_base_with_four_radio_cells(self):
        spec = self._spec()
        base = json.loads(LOAD.read_text())
        self.assertEqual(spec["schema"], "sfpp-campaign-spec-v1")
        self.assertEqual(spec["name"], "v43m-radio-2x2")
        self.assertEqual(spec["tool"], "campaign")
        self.assertEqual(spec["seeds"], base["seeds"])
        self.assertEqual(spec["arms"], base["arms"])
        self.assertEqual(spec["base"], base["base"])
        self.assertNotIn("commit", spec)
        self.assertEqual(len(spec["arms"]) * len(spec["cells"]) * len(spec["seeds"]), 120)

    def test_cells_pair_dedup_strata_with_radio_flags_only(self):
        spec = self._spec()
        base = json.loads(LOAD.read_text())
        parser = campaign.build_parser()
        expected = {}
        for cell, cflags in base["cells"].items():
            prefix = "v43m-dd-r1-" if cell == "v43m-dd-r1" else "v43m-r1-"
            for tag in CONFIGS:
                expected[prefix + tag] = (cell, tag)
        self.assertEqual(set(spec["cells"]), set(expected))
        for cell, (orig, tag) in expected.items():
            cflags = spec["cells"][cell]
            extra = cflags[len(base["cells"][orig]):]
            busy, capture = CONFIGS[tag]
            want = []
            if busy != "off":
                want += ["--busy-union", busy]
            if capture != "off":
                want += ["--capture-lock", capture]
            self.assertEqual(extra, want, cell)
            for arm, aflags in spec["arms"].items():
                opts = parser.parse_args(spec["base"] + cflags + aflags)
                self.assertEqual(opts.busy_union, busy, cell)
                self.assertEqual(opts.capture_lock, capture, cell)
                self.assertEqual(opts.rx_busy_mode, "firmware-split", cell)
                self.assertEqual(opts.rx_crc_share, 1.0, cell)
                self.assertEqual(opts.protocol, "none", cell)
                self.assertEqual(opts.position_relay_dedup, tag is not None and orig.endswith("dd-r1"),
                                 (cell, arm))
                for flag in ("--interval-units", "--availability-key", "--payload-free-texts",
                             "--dupe-reack", "--unseen-traffic-scale", "--unmeasured-links"):
                    self.assertNotIn(flag, spec["base"] + cflags + aflags, (cell, arm, flag))

    def test_matrix_has_120_jobs_and_scoped_cells(self):
        spec = campaign_runner.normalize(self._spec())
        self.assertEqual(len(spec["seeds"]), 5)
        self.assertEqual(len(spec["cells"]), 8)
        self.assertEqual(len(spec["arms"]), 3)


if __name__ == "__main__":
    unittest.main()
