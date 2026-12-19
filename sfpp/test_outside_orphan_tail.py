"""Orphan tail hop dial: tail rows with no in-world capture hearing get one hop limit."""

import contextlib
import io
import json
import random
import unittest
from pathlib import Path
from types import SimpleNamespace

from . import campaign
from . import replay as R

ROOT = Path(__file__).resolve().parent
REPLAY = ROOT / "replays" / "v4-3-pooled-0006-all44-slot1.json"
FIXTURE = ROOT / "fixtures" / "outside-entry-hop0-v43.json"


def identity(packet):
    return "%s|%s|%s" % (packet.get("source_id"), packet.get("capture_packet_id"),
                         packet.get("t"))


class _Mesh:
    def __init__(self):
        self.calls = []

    def at(self, when, callback):
        callback()

    def node_origin_class(self, node):
        return "in_world"

    def originate(self, node, portnum, length, **kwargs):
        self.calls.append({"node": node, "hop_limit": kwargs.get("hop_limit"),
                           "tail": bool(kwargs.get("tail")),
                           "invisible": bool(kwargs.get("invisible"))})
        return SimpleNamespace(id=len(self.calls))


class _Gen:
    def __init__(self, doc):
        self.replay = doc
        self.mesh = _Mesh()
        self.warmup_until_ms = 0
        self.warmup_ids = set()
        self.rng = random.Random(7)

    def _count(self, kind, source):
        pass


class OrphanTailHop(unittest.TestCase):
    def test_parser_default_is_off_and_rejects_negative(self):
        parser = campaign.build_parser(length_defaults="legacy")
        self.assertIsNone(parser.parse_args([]).outside_orphan_tail_hop)
        for value in (0, 1, 2):
            opts = parser.parse_args(["--outside-orphan-tail-hop", str(value)])
            self.assertEqual(opts.outside_orphan_tail_hop, value)
            campaign.validate_outside_entry_options(opts)
        bad = parser.parse_args(["--outside-orphan-tail-hop", "-1"])
        with self.assertRaises(ValueError):
            campaign.validate_outside_entry_options(bad)
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            parser.parse_args(["--outside-orphan-tail-hop", "x"])

    def test_default_schedule_emits_stored_hops_byte_identical(self):
        doc = {"window": [0.0, 60.0], "packets": [
            {"t": 10.0, "src": 5, "portnum": 3, "length": 26, "hop_limit": 4,
             "proxy": True, "source_id": "aaaa0001", "capture_packet_id": 99},
            {"t": 20.0, "src": 6, "portnum": 3, "length": 26, "hop_limit": 6,
             "tail": True, "source_id": "bbbb0002", "capture_packet_id": 98},
        ]}
        gen = _Gen(doc)
        R.schedule_proxy_tail(gen, 60_000.0, invisible_scale=1.0)
        self.assertEqual(
            [(c["node"], c["hop_limit"], c["invisible"]) for c in gen.mesh.calls],
            [(5, 4, False), (6, 6, False), (5, 4, True), (6, 6, True)])

    def test_apply_changes_only_orphan_tail_rows_and_is_deterministic(self):
        doc = {"window": [0.0, 60.0], "packets": [
            {"t": 1.0, "src": 1, "portnum": 3, "length": 26, "hop_limit": 5},
            {"t": 10.0, "src": 5, "portnum": 3, "length": 26, "hop_limit": 4,
             "proxy": True, "source_id": "aaaa0001", "capture_packet_id": 99,
             "tail": False},
            {"t": 20.0, "src": 6, "portnum": 3, "length": 26, "hop_limit": 6,
             "tail": True, "source_id": "bbbb0002", "capture_packet_id": 98},
            {"t": 30.0, "src": 7, "portnum": 3, "length": 26, "hop_limit": 3,
             "tail": True, "source_id": "cccc0003", "capture_packet_id": 97},
            {"t": 40.0, "src": 8, "portnum": 3, "length": 26, "hop_limit": 5,
             "tail": True, "source_id": "dddd0004", "capture_packet_id": 96},
        ]}
        entry = {"hop0": {"hosts": {
            identity(doc["packets"][1]): [2],
            identity(doc["packets"][2]): [],
            identity(doc["packets"][3]): [4],
        }}}
        out, report = R.apply_orphan_tail_hop(doc, 0, entry)
        again, report2 = R.apply_orphan_tail_hop(doc, 0, entry)
        self.assertEqual(out, again)
        self.assertEqual(report, report2)
        self.assertEqual([p["hop_limit"] for p in out["packets"]], [5, 4, 0, 3, 5])
        self.assertEqual(report["rows_selected"], 1)
        self.assertEqual(report["rows_changed"], 1)
        self.assertEqual(report["outside_orphan_tail_hop"], 0)
        gen = _Gen(out)
        R.schedule_proxy_tail(gen, 60_000.0, invisible_scale=1.0)
        self.assertEqual(
            [(c["node"], c["hop_limit"], c["invisible"]) for c in gen.mesh.calls],
            [(5, 4, False), (6, 0, False), (7, 3, False), (8, 5, False),
             (5, 4, True), (6, 0, True), (7, 3, True), (8, 5, True)])

    def test_slot1_fixture_selects_the_70_orphan_tail_rows(self):
        fixture = json.loads(FIXTURE.read_text())
        doc = json.loads(REPLAY.read_text())
        out, report = R.apply_orphan_tail_hop(doc, 0, fixture)
        self.assertEqual(report["rows_selected"], 70)
        self.assertEqual(report["rows_changed"], 66)
        changed = 0
        for old, new in zip(doc["packets"], out["packets"]):
            if old == new:
                continue
            changed += 1
            self.assertTrue(old.get("tail"))
            self.assertTrue(fixture["hop0"]["hosts"][identity(old)] == [])
            self.assertEqual(new["hop_limit"], 0)
            self.assertEqual({k: v for k, v in old.items() if k != "hop_limit"},
                             {k: v for k, v in new.items() if k != "hop_limit"})
        self.assertEqual(changed, 66)

    def test_campaign_spec_has_off_and_three_orphan_hop_arms_per_lead(self):
        base = json.loads((ROOT / "campaigns" / "v43m-load-base.json").read_text())
        spec = json.loads(
            (ROOT / "campaigns" / "v43m-outside-orphan-tail.json").read_text())
        self.assertEqual(spec["name"], "v43m-outside-orphan-tail")
        self.assertEqual(spec["base"], base["base"])
        self.assertEqual(spec["cells"], base["cells"])
        self.assertEqual(spec["seeds"], base["seeds"])
        self.assertEqual(len(spec["arms"]), 12)
        parser = campaign.build_parser(length_defaults="legacy")
        for lead, flags in base["arms"].items():
            self.assertEqual(spec["arms"][lead], flags)
            for value in (0, 1, 2):
                arm = "%s-o%d" % (lead, value)
                self.assertEqual(spec["arms"][arm],
                                 flags + ["--outside-orphan-tail-hop", str(value)])
                for cell in spec["cells"]:
                    opts = parser.parse_args(spec["base"] + spec["cells"][cell]
                                             + spec["arms"][arm])
                    self.assertEqual(opts.outside_orphan_tail_hop, value)
                    campaign.validate_outside_entry_options(opts)


if __name__ == "__main__":
    unittest.main()
