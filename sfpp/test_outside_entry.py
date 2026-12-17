"""Outside entry mode: replay control versus deterministic hop-0 hearing hosts."""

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
TOPO = ROOT / "worlds" / "290_westcoast-v4-3-relays" / "topology.json"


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


class OutsideEntryMode(unittest.TestCase):
    def test_parser_default_is_replay_and_accepts_hop0(self):
        parser = campaign.build_parser()
        self.assertEqual(parser.parse_args([]).outside_entry_mode, "replay")
        opts = parser.parse_args(["--outside-entry-mode", "hop0"])
        self.assertEqual(opts.outside_entry_mode, "hop0")
        campaign.validate_outside_entry_options(opts)
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            parser.parse_args(["--outside-entry-mode", "bogus"])

    def test_default_replay_emits_rows_byte_identical_and_draws_nothing(self):
        packets = [
            {"t": 10.0, "src": 0, "portnum": 4, "length": 145, "hop_limit": 7},
            {"t": 20.0, "src": 5, "portnum": 4, "length": 145, "hop_limit": 4,
             "proxy": True, "source_id": "aaaa0001", "capture_packet_id": 99},
            {"t": 30.0, "src": 6, "portnum": 3, "length": 26, "hop_limit": 2,
             "tail": True, "source_id": "bbbb0002", "capture_packet_id": 98},
        ]
        doc = {"window": [0.0, 3600.0], "packets": packets}
        order, seen = [], []

        class Mesh:
            def at(self, when, callback):
                order.append((when, callback))

            def node_origin_class(self, node):
                return "in_world"

            def originate(self, node, portnum, length, **kwargs):
                seen.append((node, portnum, length, kwargs.get("hop_limit"),
                             kwargs.get("proxy"), kwargs.get("tail")))
                return SimpleNamespace(id=len(seen))

        class Gen:
            replay = doc
            warmup_until_ms = 0
            warmup_ids = set()

            def __init__(self):
                self.mesh = Mesh()
                self.rng = random.Random(7)

            def _count(self, kind, source):
                pass

        gen = Gen()
        state = gen.rng.getstate()
        R.schedule_proxy_tail(gen, 3_600_000.0)
        for _when, callback in order:
            callback()
        self.assertEqual(seen, [
            (5, 4, 145, 4, True, False),
            (6, 3, 26, 2, False, True),
        ])
        self.assertEqual(gen.rng.getstate(), state)
        self.assertEqual(R.OUTSIDE_ENTRY_MODES, ("replay", "hop0"))

    def test_hop0_chooses_lowest_digest_host_and_is_order_invariant(self):
        row = {"t": 20.0, "src": 5, "proxy": True, "source_id": "aaaa0001",
               "capture_packet_id": 99, "hop_limit": 4}
        hosts = [7, 2, 11, 4]
        self.assertEqual(R.choose_hop0_host(row, hosts),
                         expected_host(row, hosts))
        self.assertEqual(R.choose_hop0_host(row, list(reversed(hosts))),
                         expected_host(row, hosts))
        self.assertEqual(R.choose_hop0_host(row, hosts),
                         R.choose_hop0_host(row, hosts))
        self.assertIsNone(R.choose_hop0_host(row, []))

    def test_hop0_rewrites_host_and_hop_limit_and_drops_empty_rows(self):
        in_world = {"t": 5.0, "src": 1, "portnum": 3, "length": 26, "hop_limit": 5}
        kept = {"t": 10.0, "src": 5, "portnum": 4, "length": 145, "hop_limit": 4,
                "proxy": True, "source_id": "aaaa0001", "capture_packet_id": 99,
                "position_key": "aaaa0001", "position_change_share": 0.5}
        zero = dict(kept, t=20.0, capture_packet_id=100, tail=True, proxy=False,
                    hop_limit=0)
        dropped = dict(kept, t=30.0, capture_packet_id=101, tail=True, proxy=False)
        missing = dict(kept, t=40.0, capture_packet_id=102, tail=True, proxy=False)
        doc = {"window": [0.0, 3600.0], "mask": {"7": [[0, 1]]},
               "packets": [in_world, kept, zero, dropped, missing]}
        hosts = {identity(kept): [2, 7], identity(zero): [11], identity(dropped): []}
        first, report = R.apply_outside_entry_hop0(doc, hosts)
        second, report2 = R.apply_outside_entry_hop0(doc, hosts)
        self.assertEqual(first, second)
        self.assertEqual(report, report2)
        self.assertEqual(first["packets"][0], in_world)
        self.assertEqual(len(first["packets"]), 3)
        kept_out, zero_out = first["packets"][1], first["packets"][2]
        self.assertEqual(kept_out["src"], expected_host(kept, [2, 7]))
        self.assertEqual(kept_out["hop_limit"], 3)
        self.assertEqual(zero_out["src"], 11)
        self.assertEqual(zero_out["hop_limit"], 0)
        self.assertTrue(kept_out["proxy"])
        self.assertFalse(zero_out["proxy"])
        self.assertTrue(zero_out["tail"])
        self.assertEqual(zero_out["position_key"], "aaaa0001")
        self.assertEqual(zero_out["position_change_share"], 0.5)
        self.assertEqual(kept_out["length"], 145)
        self.assertEqual(report["hop0_rows_dropped"], 2)
        self.assertEqual(report["rows_kept"], 2)
        self.assertEqual(
            [(i["source_id"], i["capture_packet_id"], i["t"])
             for i in report["hop0_rows_dropped_identities"]],
            [("aaaa0001", 101, 30.0), ("aaaa0001", 102, 40.0)],
        )
        self.assertEqual(report["mode"], "hop0")

    def test_invisible_clones_skip_dropped_rows_and_follow_kept_rows(self):
        kept = {"t": 10.0, "src": 5, "portnum": 3, "length": 26, "hop_limit": 4,
                "proxy": True, "source_id": "aaaa0001", "capture_packet_id": 99}
        dropped = dict(kept, t=20.0, capture_packet_id=100, tail=True, proxy=False)
        doc = {"window": [0.0, 100.0], "packets": [kept, dropped]}
        hosts = {identity(kept): [7], identity(dropped): []}
        transformed, report = R.apply_outside_entry_hop0(doc, hosts)
        calls = []

        class Mesh:
            def at(self, when, callback):
                callback()

            def node_origin_class(self, node):
                return "in_world"

            def originate(self, node, portnum, length, **kwargs):
                calls.append({"node": node, "hop_limit": kwargs.get("hop_limit"),
                              "invisible": bool(kwargs.get("invisible"))})
                return SimpleNamespace(id=len(calls))

        class Gen:
            replay = transformed
            warmup_until_ms = 0
            warmup_ids = set()

            def __init__(self):
                self.mesh = Mesh()
                self.rng = random.Random(11)

            def _count(self, kind, source):
                pass

        gen = Gen()
        state = gen.rng.getstate()
        R.schedule_proxy_tail(gen, 100_000.0, invisible_scale=1.0)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0], {"node": 7, "hop_limit": 3, "invisible": False})
        self.assertEqual(calls[1], {"node": 7, "hop_limit": 3, "invisible": True})
        self.assertEqual(gen.rng.getstate(), state)

    def test_frozen_hop0_map_covers_all_slot1_outside_rows(self):
        fixture = json.loads(FIXTURE.read_text())
        doc = json.loads(REPLAY.read_text())
        self.assertEqual(fixture["schema"], "sfpp-outside-entry-hop0-hosts-v1")
        self.assertEqual(fixture["row_count"], 1896)
        self.assertEqual(fixture["rows_with_hosts"], 38)
        self.assertEqual(fixture["rows_without_hosts"], 1858)
        outside = [row for row in doc["packets"] if R._outside_row(row)]
        self.assertEqual(len(outside), 1896)
        self.assertEqual(len(fixture["hosts"]), 1896)
        mask = {int(k) for k in json.loads(MASK.read_text())["mask"]}
        for row in outside:
            hosts = fixture["hosts"][identity(row)]
            self.assertIn(identity(row), fixture["hosts"])
            self.assertTrue(set(hosts) <= mask)
            self.assertEqual(hosts, sorted(set(hosts)))
        transformed, report = R.apply_outside_entry_hop0(doc, fixture["hosts"])
        self.assertEqual(report["hop0_rows_dropped"], 1858)
        self.assertEqual(report["rows_kept"], 38)
        kept_rows = [row for row in transformed["packets"] if R._outside_row(row)]
        original_ids = [identity(row) for row in outside]
        kept_ids = [identity(row) for row in kept_rows]
        self.assertEqual(kept_ids, [i for i in original_ids if fixture["hosts"][i]])
        for row in kept_rows:
            self.assertEqual(row["src"],
                             expected_host(row, fixture["hosts"][identity(row)]))

    def test_campaign_spec_is_load_base_with_replay_and_hop0_arms(self):
        base = json.loads((ROOT / "campaigns" / "v43m-load-base.json").read_text())
        spec = json.loads((ROOT / "campaigns" / "v43m-outside-entry.json").read_text())
        self.assertEqual(spec["schema"], "sfpp-campaign-spec-v1")
        self.assertEqual(spec["name"], "v43m-outside-entry")
        self.assertEqual(spec["seeds"], [7, 11, 13, 17, 19])
        self.assertEqual(spec["base"], base["base"])
        self.assertEqual(spec["cells"], base["cells"])
        self.assertEqual(sorted(spec["cells"]), ["v43m-dd-r1", "v43m-r1"])
        self.assertEqual(len(spec["arms"]), 6)
        parser = campaign.build_parser()
        for lead, flags in base["arms"].items():
            replay_arm = lead + "-replay"
            hop0_arm = lead + "-hop0"
            self.assertEqual(spec["arms"][replay_arm],
                             flags + ["--outside-entry-mode", "replay"])
            self.assertEqual(spec["arms"][hop0_arm],
                             flags + ["--outside-entry-mode", "hop0"])
            for cell in spec["cells"]:
                args = spec["base"] + spec["cells"][cell]
                replay = parser.parse_args(args + spec["arms"][replay_arm])
                hop0 = parser.parse_args(args + spec["arms"][hop0_arm])
                self.assertEqual(replay.outside_entry_mode, "replay")
                self.assertEqual(hop0.outside_entry_mode, "hop0")
                campaign.validate_outside_entry_options(replay)
                campaign.validate_outside_entry_options(hop0)


if __name__ == "__main__":
    unittest.main()
