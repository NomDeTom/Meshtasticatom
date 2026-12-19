"""Outside entry modes: replay control, first in-world hearer and strict direct hop-0."""

import contextlib
import hashlib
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
MASK = (ROOT / "worlds" / "290_westcoast-v4-3-relays" /
        "290_westcoast-v4-3-relays-mask-all44.json")


def identity(packet):
    return "%s|%s|%s" % (packet.get("source_id"), packet.get("capture_packet_id"),
                         packet.get("t"))


def hash_key(packet, host):
    return "outside-entry-hop0|%s|%s|%s|%s" % (
        packet.get("source_id"), packet.get("capture_packet_id"),
        packet.get("t"), int(host))


def expected_host(packet, hosts):
    return min((int(candidate) for candidate in hosts),
               key=lambda h: (hashlib.sha256(hash_key(packet, h).encode()).digest(), h))


class _Mesh:
    def __init__(self, calls=None, events=None):
        self.calls = calls if calls is not None else []
        self.events = events

    def at(self, when, callback):
        if self.events is not None:
            self.events.append(callback)
        else:
            callback()

    def node_origin_class(self, node):
        return "in_world"

    def originate(self, node, portnum, length, **kwargs):
        self.calls.append({"node": node, "portnum": portnum, "length": length,
                           "hop_limit": kwargs.get("hop_limit"),
                           "proxy": bool(kwargs.get("proxy")),
                           "tail": bool(kwargs.get("tail")),
                           "invisible": bool(kwargs.get("invisible"))})
        return SimpleNamespace(id=len(self.calls))


class _Gen:
    def __init__(self, doc, mesh=None):
        self.replay = doc
        self.mesh = mesh or _Mesh()
        self.warmup_until_ms = 0
        self.warmup_ids = set()
        self.rng = random.Random(7)

    def _count(self, kind, source):
        pass


class OutsideEntryMode(unittest.TestCase):
    def test_parser_default_is_replay_and_accepts_hop0_and_direct(self):
        parser = campaign.build_parser(length_defaults="legacy")
        self.assertEqual(parser.parse_args([]).outside_entry_mode, "replay")
        for mode in ("hop0", "direct"):
            opts = parser.parse_args(["--outside-entry-mode", mode])
            self.assertEqual(opts.outside_entry_mode, mode)
            campaign.validate_outside_entry_options(opts)
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            parser.parse_args(["--outside-entry-mode", "bogus"])

    def test_default_replay_emits_rows_byte_identical_and_draws_nothing(self):
        doc = {"window": [0.0, 3600.0], "packets": [
            {"t": 10.0, "src": 0, "portnum": 4, "length": 145, "hop_limit": 7},
            {"t": 20.0, "src": 5, "portnum": 4, "length": 145, "hop_limit": 4,
             "proxy": True, "source_id": "aaaa0001", "capture_packet_id": 99},
            {"t": 30.0, "src": 6, "portnum": 3, "length": 26, "hop_limit": 2,
             "tail": True, "source_id": "bbbb0002", "capture_packet_id": 98},
        ]}
        events = []
        gen = _Gen(doc, _Mesh(events=events))
        state = gen.rng.getstate()
        R.schedule_proxy_tail(gen, 3_600_000.0)
        for callback in events:
            callback()
        self.assertEqual(
            [(c["node"], c["hop_limit"], c["proxy"], c["tail"]) for c in gen.mesh.calls],
            [(5, 4, True, False), (6, 2, False, True)])
        self.assertEqual(gen.rng.getstate(), state)
        self.assertEqual(R.OUTSIDE_ENTRY_MODES, ("replay", "hop0", "direct"))

    def test_hop0_chooses_lowest_digest_host_and_is_order_invariant(self):
        row = {"t": 20.0, "src": 5, "proxy": True, "source_id": "aaaa0001",
               "capture_packet_id": 99, "hop_limit": 4}
        hosts = [7, 2, 11, 4]
        self.assertEqual(R.choose_hop0_host(row, hosts), expected_host(row, hosts))
        self.assertEqual(R.choose_hop0_host(row, list(reversed(hosts))),
                         expected_host(row, hosts))
        self.assertIsNone(R.choose_hop0_host(row, []))

    def test_hop0_places_at_first_hearer_and_keeps_replay_without_hearing(self):
        in_world = {"t": 5.0, "src": 1, "portnum": 3, "length": 26, "hop_limit": 5}
        placed = {"t": 10.0, "src": 5, "portnum": 4, "length": 145, "hop_limit": 4,
                  "proxy": True, "source_id": "aaaa0001", "capture_packet_id": 99,
                  "position_key": "aaaa0001", "position_change_share": 0.5}
        zero = dict(placed, t=15.0, capture_packet_id=103, hop_limit=0, tail=True,
                    proxy=False)
        replay_row = dict(placed, t=20.0, capture_packet_id=100, tail=True, proxy=False)
        doc = {"window": [0.0, 3600.0], "packets": [in_world, placed, zero, replay_row]}
        entry = {"hop0": {
            "hosts": {identity(placed): [2, 7], identity(zero): [11],
                      identity(replay_row): []},
            "entry_hop_limit": {identity(placed): 5, identity(zero): 0},
        }, "direct": {"hosts": {}}}
        first, report = R.apply_outside_entry(doc, "hop0", entry)
        second, report2 = R.apply_outside_entry(doc, "hop0", entry)
        self.assertEqual(first, second)
        self.assertEqual(report, report2)
        self.assertEqual(first["packets"][0], in_world)
        out_placed, out_zero, out_replay = first["packets"][1:]
        self.assertEqual(out_placed["src"], expected_host(placed, [2, 7]))
        self.assertEqual(out_placed["hop_limit"], 5)
        self.assertEqual(out_zero["src"], 11)
        self.assertEqual(out_zero["hop_limit"], 0)
        self.assertEqual(out_replay, replay_row)
        self.assertEqual(out_placed["position_key"], "aaaa0001")
        self.assertEqual(report["rows_placed"], 2)
        self.assertEqual(report["hop0_rows_replay_entry"], 1)
        self.assertEqual(report["hop0_rows_dropped"], 0)
        self.assertEqual(report["hop0_rows_replay_entry_identities"],
                         [{"source_id": "aaaa0001", "capture_packet_id": 100, "t": 20.0}])

    def test_direct_drops_rows_without_direct_host_and_reduces_hop_limit(self):
        placed = {"t": 10.0, "src": 5, "portnum": 4, "length": 145, "hop_limit": 4,
                  "proxy": True, "source_id": "aaaa0001", "capture_packet_id": 99}
        zero = dict(placed, t=15.0, capture_packet_id=103, hop_limit=0)
        dropped = dict(placed, t=20.0, capture_packet_id=100, tail=True, proxy=False)
        doc = {"window": [0.0, 3600.0], "packets": [placed, zero, dropped]}
        entry = {"hop0": {"hosts": {}}, "direct": {"hosts": {
            identity(placed): [2, 7], identity(zero): [11], identity(dropped): []}}}
        out, report = R.apply_outside_entry(doc, "direct", entry)
        self.assertEqual(len(out["packets"]), 2)
        self.assertEqual(out["packets"][0]["src"], expected_host(placed, [2, 7]))
        self.assertEqual(out["packets"][0]["hop_limit"], 3)
        self.assertEqual(out["packets"][1]["hop_limit"], 0)
        self.assertEqual(report["mode"], "direct")
        self.assertEqual(report["rows_placed"], 2)
        self.assertEqual(report["hop0_rows_replay_entry"], 0)
        self.assertEqual(report["hop0_rows_dropped"], 1)
        self.assertEqual(report["hop0_rows_dropped_identities"],
                         [{"source_id": "aaaa0001", "capture_packet_id": 100, "t": 20.0}])

    def test_frozen_maps_cover_slot1_outside_rows_with_both_modes(self):
        fixture = json.loads(FIXTURE.read_text())
        doc = json.loads(REPLAY.read_text())
        self.assertEqual(fixture["schema"], "sfpp-outside-entry-hosts-v2")
        self.assertEqual(fixture["row_count"], 1330)
        hop0, direct = fixture["hop0"], fixture["direct"]
        self.assertEqual((hop0["rows_placed"], hop0["rows_replay_entry"],
                          hop0["rows_dropped"], hop0["host_count"]),
                         (1147, 183, 0, 50))
        self.assertEqual((direct["rows_placed"], direct["rows_dropped"],
                          direct["host_count"]), (38, 1292, 17))
        outside = [row for row in doc["packets"] if R._outside_row(row)]
        self.assertEqual(len(outside), 1330)
        for table in (hop0, direct):
            self.assertEqual(len(table["hosts"]), 1330)
            for row in outside:
                key = identity(row)
                self.assertIn(key, table["hosts"])
                hosts = table["hosts"][key]
                self.assertEqual(hosts, sorted(set(hosts)))
                self.assertTrue(all(0 <= h < 290 for h in hosts))
        mask = {int(k) for k in json.loads(MASK.read_text())["mask"]}
        for hosts in direct["hosts"].values():
            self.assertTrue(set(hosts) <= mask)
        for row in outside:
            key = identity(row)
            if hop0["hosts"][key]:
                self.assertIsInstance(hop0["entry_hop_limit"][key], int)
        hop_out, hop_report = R.apply_outside_entry(doc, "hop0", fixture)
        self.assertEqual(hop_report["rows_placed"], 1147)
        self.assertEqual(hop_report["hop0_rows_replay_entry"], 183)
        self.assertEqual(hop_report["hop0_rows_dropped"], 0)
        direct_out, direct_report = R.apply_outside_entry(doc, "direct", fixture)
        self.assertEqual(direct_report["rows_placed"], 38)
        self.assertEqual(direct_report["hop0_rows_dropped"], 1292)
        kept_direct = [r for r in direct_out["packets"] if R._outside_row(r)]
        self.assertEqual(len(kept_direct), 38)
        original_ids = [identity(r) for r in outside]
        self.assertEqual([identity(r) for r in kept_direct],
                         [i for i in original_ids if direct["hosts"][i]])
        by_key = {identity(r): r for r in outside}
        for row in hop_out["packets"]:
            if not R._outside_row(row):
                continue
            key = identity(row)
            if hop0["hosts"][key]:
                self.assertEqual(row["src"], expected_host(row, hop0["hosts"][key]))
                self.assertEqual(row["hop_limit"], hop0["entry_hop_limit"][key])
            else:
                self.assertEqual(row, by_key[key])

    def test_invisible_clones_follow_kept_rows_and_skip_direct_drops(self):
        placed = {"t": 10.0, "src": 5, "portnum": 3, "length": 26, "hop_limit": 4,
                  "proxy": True, "source_id": "aaaa0001", "capture_packet_id": 99}
        replay_row = dict(placed, t=20.0, capture_packet_id=100, tail=True,
                          proxy=False, src=6, hop_limit=2)
        entry = {
            "hop0": {"hosts": {identity(placed): [7], identity(replay_row): []},
                     "entry_hop_limit": {identity(placed): 5}},
            "direct": {"hosts": {identity(placed): [7], identity(replay_row): []}},
        }
        doc = {"window": [0.0, 100.0], "packets": [placed, replay_row]}
        hop_doc, _ = R.apply_outside_entry(doc, "hop0", entry)
        events = []
        gen = _Gen(hop_doc, _Mesh(events=events))
        R.schedule_proxy_tail(gen, 100_000.0, invisible_scale=1.0)
        for callback in events:
            callback()
        self.assertEqual(
            [(c["node"], c["hop_limit"], c["invisible"]) for c in gen.mesh.calls],
            [(7, 5, False), (6, 2, False), (7, 5, True), (6, 2, True)])
        direct_doc, report = R.apply_outside_entry(doc, "direct", entry)
        self.assertEqual(report["hop0_rows_dropped"], 1)
        gen = _Gen(direct_doc, _Mesh(events=[]))
        R.schedule_proxy_tail(gen, 100_000.0, invisible_scale=1.0)
        for callback in gen.mesh.events:
            callback()
        self.assertEqual(
            [(c["node"], c["hop_limit"], c["invisible"]) for c in gen.mesh.calls],
            [(7, 3, False), (7, 3, True)])

    def test_campaign_spec_is_load_base_with_three_entry_modes(self):
        base = json.loads((ROOT / "campaigns" / "v43m-load-base.json").read_text())
        spec = json.loads((ROOT / "campaigns" / "v43m-outside-entry.json").read_text())
        self.assertEqual(spec["schema"], "sfpp-campaign-spec-v1")
        self.assertEqual(spec["name"], "v43m-outside-entry")
        self.assertEqual(spec["seeds"], [7, 11, 13, 17, 19])
        self.assertEqual(spec["base"], base["base"])
        self.assertEqual(spec["cells"], base["cells"])
        self.assertEqual(len(spec["arms"]), 9)
        parser = campaign.build_parser(length_defaults="legacy")
        for lead, flags in base["arms"].items():
            for mode in ("replay", "hop0", "direct"):
                arm = lead + "-" + mode
                self.assertEqual(spec["arms"][arm],
                                 flags + ["--outside-entry-mode", mode])
                for cell in spec["cells"]:
                    args = spec["base"] + spec["cells"][cell]
                    opts = parser.parse_args(args + spec["arms"][arm])
                    self.assertEqual(opts.outside_entry_mode, mode)
                    campaign.validate_outside_entry_options(opts)


if __name__ == "__main__":
    unittest.main()
