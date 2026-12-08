"""Smoke tests for the bench scenarios; the scheduler runs the real campaigns."""

import glob
import json
import os
import tempfile
import unittest
from pathlib import Path

from . import bench

ROOT = Path(__file__).resolve().parents[1]


class M13Percentiles(unittest.TestCase):
    def test_p50_and_p90_follow_the_target_set(self):
        self.assertEqual(bench._m13_percentiles([1.0]), (1.0, 1.0))
        self.assertEqual(bench._m13_percentiles(list(range(1, 11))), (5.0, 9.0))
        self.assertNotEqual(
            bench._m13_percentiles([1.0, 2.0, 3.0]),
            bench._m13_percentiles([10.0, 20.0, 30.0]),
        )


class AdvertRotation(unittest.TestCase):
    def test_8f_differs_from_round_robin_on_a_populated_store(self):
        common = dict(
            arm="enum", preset="SHORT_FAST", n=1, seed=2, hours=2,
            behind=1, preload_buckets=2,
        )
        base = bench.scenario_t2(extra=["--advert-rotation", "round-robin"], **common)
        newest = bench.scenario_t2(extra=["--advert-rotation", "8f"], **common)
        self.assertNotEqual(base["m13_by_node"], newest["m13_by_node"])

    def test_sketch_with_an_empty_local_bucket_uses_its_sketch(self):
        symmetrical = bench.scenario_t2(
            arm="enum",
            preset="SHORT_FAST",
            n=1,
            seed=2,
            hours=1,
            behind=1,
            extra=["--no-enum-advert-sketch"],
        )
        sketch = bench.scenario_t2(
            arm="sketch", preset="SHORT_FAST", n=1, seed=2, hours=1, behind=1
        )
        self.assertNotEqual(sketch["sr_bytes"], symmetrical["sr_bytes"])

    def test_the_enum_sketch_confirms_without_an_enum_request(self):
        result = bench.scenario_t2(
            arm="enum", preset="SHORT_FAST", n=1, seed=2, hours=1, behind=1
        )
        self.assertEqual(result["sfpp"]["enum_requests"], 0)
        self.assertGreater(result["sfpp"]["item_requests"], 0)


class ChainCadence(unittest.TestCase):
    def test_chain_announce_uses_a_fixed_interval(self):
        c = bench._campaign("chain", "SHORT_FAST", 1.0, 1, 300)
        try:
            server = next(iter(c.servers.values()))
            server.interval_ms = 300_000.0
            c.mesh.now = 0.0
            c._chain_tick(server)
            times = [event[0] for event in c.mesh._queue]
            self.assertIn(300_000.0, times)
        finally:
            c.close()


class ScratchCleanup(unittest.TestCase):
    def test_a_scenario_run_leaves_no_scratch_directory(self):
        pattern = os.path.join(tempfile.gettempdir(), "sfpp-campaign-*")
        before = set(glob.glob(pattern))
        bench.scenario_t2(arm="enum", preset="SHORT_FAST", n=1, seed=3, hours=0.1)
        self.assertEqual(set(glob.glob(pattern)) - before, set())


class CodedBytes(unittest.TestCase):
    def test_the_coded_arm_counts_the_frames_it_sends(self):
        result = bench.scenario_t2(
            arm="coded", preset="SHORT_FAST", n=5, seed=3, hours=1.0
        )
        self.assertGreater(result["sfpp"]["coded_bytes"], 0)
        self.assertGreaterEqual(result["sr_bytes"], result["sfpp"]["coded_bytes"])


class T2CatchUp(unittest.TestCase):
    def test_chain_recovers_one_text_after_the_follower_returns(self):
        result = bench.scenario_t2(
            arm="chain", preset="SHORT_FAST", n=1, seed=3, hours=0.5
        )
        self.assertEqual(result["scenario"], "T2")
        self.assertEqual(result["servers"], 3)
        self.assertIsNotNone(result["catchup_s"], "the follower never caught up")

    def test_enum_has_a_detector_and_a_pacer(self):
        result = bench.scenario_t2(
            arm="enum", preset="SHORT_FAST", n=1, seed=3, hours=0.5
        )
        self.assertGreater(result["sfpp"]["adverts"], 0)
        self.assertGreaterEqual(result["sfpp"]["paced_frames"], 0)

    def test_the_audit_is_clean_on_this_bench_mesh(self):
        result = bench.scenario_t6(
            arm="chain", preset="SHORT_FAST", n=1, seed=3
        )
        self.assertEqual(result["scenario"], "T6")
        self.assertEqual(result["audit_mismatches"], 0)

    def test_t16_recovers_via_the_follower_scratch(self):
        """The chain pushes one scratch object per announce, as SFPP-SR's sendFromScratch does."""
        result = bench.scenario_t16(
            arm="chain", preset="SHORT_FAST", k=1, seed=3, hours=0.5
        )
        self.assertIsNotNone(result["authority_catchup_s"])

    def test_arm_b_requests_a_sketch_and_catches_up(self):
        result = bench.scenario_t2(
            arm="detector", preset="SHORT_FAST", n=1, seed=3, hours=0.5
        )
        self.assertIsNotNone(result["catchup_s"])
        self.assertGreater(result["sfpp"]["sketch_requests"], 0)

    def test_arm_e_coded_repair_catches_a_follower_up(self):
        result = bench.scenario_t2(
            arm="coded", preset="SHORT_FAST", n=5, seed=3, hours=1.0
        )
        self.assertIsNotNone(result["catchup_s"])
        self.assertGreater(result["sfpp"]["coded_frames"], 0)

    def test_t7_runs_the_churn_and_audits_at_rest(self):
        result = bench.scenario_t7(
            arm="chain", preset="SHORT_FAST", seed=3, hours=0.2
        )
        self.assertEqual(result["scenario"], "T7")
        self.assertEqual(result["audit_mismatches"], 0)


class RealTopologyReplay(unittest.TestCase):
    def _fixture(self, root):
        archives = (0, 1)
        nodes = [
            {
                "index": index,
                "x": index * 40.0,
                "y": (index % 2) * 30.0,
                "role": "REPEATER",
                "archive": index in archives,
            }
            for index in range(6)
        ]
        links = [
            {"a": a, "b": b, "snr": 18.0, "measured": False}
            for a in range(len(nodes))
            for b in range(len(nodes))
            if a != b
        ]
        topology = root / "topology.json"
        topology.write_text(
            json.dumps(
                {"schema": "sfpp-topology-v2", "nodes": nodes, "links": links},
                indent=1,
            )
        )
        schedule = root / "replay.csv"
        rows = [
            (10.0, 2, -1, 40),
            (20.0, 3, -1, 50),
            (30.0, 4, -1, 60),
            (40.0, 5, -1, 70),
            (50.0, 2, -1, 80),
            (60.0, 3, -1, 90),
        ]
        schedule.write_text(
            "t_s,src_index,dst_index,payload_len\n"
            + "\n".join(
                f"{t_s},{src},{dst},{length}" for t_s, src, dst, length in rows
            )
            + "\n"
        )
        return topology, schedule

    def test_topology_and_replay_drive_one_t2_cell(self):
        with tempfile.TemporaryDirectory() as tmp:
            topology, schedule = self._fixture(Path(tmp))
            result = bench.scenario_t2(
                arm="enum",
                preset="NARROW_SLOW",
                seed=1,
                hours=0.02,
                topology_file=str(topology),
                replay_texts=str(schedule),
                extra=["--traffic-profile", "broadcast-only", "--congestion-scaling",
                       "--hop-assign", "centrality"],
                away_archive=0,
                away_h="0.005,0.012",
                region="EU_N_868",
            )
        self.assertEqual(result["scenario"], "T2")
        self.assertEqual(result["region"], "EU_N_868")
        self.assertEqual(result["nodes"], 6)
        self.assertEqual(result["servers"], 2)
        self.assertEqual(result["replay"]["rows"], 6)
        self.assertEqual(result["replay"]["texts"], 6)
        self.assertEqual(result["replay"]["mapped_nodes"], 4)
        self.assertEqual(result["replay"]["world_nodes"], 6)
        self.assertEqual(result["replay"]["component_nodes"], 6)
        self.assertEqual(result["replay"]["mapped_outside_component"], 0)
        self.assertEqual(result["replay"]["away_archive"], 0)
        self.assertEqual(result["replay"]["away_h"], [0.005, 0.012])
        self.assertIsNotNone(result["catchup_s"])
        # A bench row must carry the latency distribution its metrics read; the report built it but
        # _result did not copy it, so every campaign's latency metric came out None.
        self.assertIn("delivery_latency_ms", result)
        self.assertIsNotNone(result["delivery_latency_ms"])
        self.assertEqual(len(result["archive_channels"]), 2)
        self.assertEqual(
            set(result["replay"]["live_text_by_archive"]), {"0", "1"}
        )
        away = result["archive_channels"]["0"]["live_texts"]
        self.assertLess(away, result["replay"]["texts"])
        for row in result["archive_channels"].values():
            self.assertIn("channel_util_percent", row)
            self.assertIn("live_text_share", row)

    def test_a_baseline_control_can_take_the_same_archive_away(self):
        with tempfile.TemporaryDirectory() as tmp:
            topology, schedule = self._fixture(Path(tmp))
            result = bench.scenario_t2(
                arm="enum",
                preset="NARROW_SLOW",
                seed=1,
                hours=0.02,
                topology_file=str(topology),
                replay_texts=str(schedule),
                away_archive=0,
                away_h="0.005,0.012",
                region="EU_N_868",
                extra=["--traffic-profile", "broadcast-only", "--congestion-scaling",
                       "--hop-assign", "centrality", "--baseline", "--servers", "2"],
            )
        self.assertEqual(result["servers"], 0)
        self.assertEqual(result["replay"]["away_archive"], 0)
        self.assertEqual(result["replay"]["away_h"], [0.005, 0.012])

    def test_away_options_are_t2_only(self):
        with self.assertRaises(SystemExit):
            bench.main(
                ["--scenario", "T7", "--replay-texts", "x.csv", "--allow-dirty"]
            )


class DamagedBaseline(unittest.TestCase):
    """A warm start with different holes in each archive, so they have to repair each other."""

    def build(self, drop=0.5, seed=7, arm="enum"):
        extra = ["--preload-drop", str(drop)] if drop else None
        c = bench._campaign(arm, "SHORT_FAST", 2, seed, 60, extra=extra)
        self.addCleanup(c.close)
        bench._preload(c, 1)
        return c

    def test_half_of_each_archives_warm_start_is_dropped_and_the_sets_differ(self):
        c = self.build(0.5)
        self.assertEqual(c.preload_dropped, {i: 16 for i in sorted(c.servers)})
        held = {i: set(server.held) for i, server in c.servers.items()}
        for server in c.servers.values():
            self.assertEqual(len(server.held), 16)
            self.assertEqual(len(server.insert_order), 16)
            self.assertEqual(len(server.bucket), 16)
        self.assertEqual(len({frozenset(row) for row in held.values()}), len(held))
        self.assertGreater(len(set().union(*held.values())), 16)

    def test_off_leaves_the_shared_preload_whole_and_draws_nothing(self):
        c = self.build(0.0)
        self.assertEqual(c.preload_dropped, {})
        for server in c.servers.values():
            self.assertEqual(len(server.held), 32)
        self.assertEqual(getattr(c.opts, "preload_drop", 0.0), 0.0)

    def test_every_dropped_object_is_held_by_another_reachable_archive(self):
        c = self.build(0.5)
        initial = c.preload_initial_held
        reach = {a: set(c.mesh.hops_from([a])) for a in c.servers}
        for a, server in c.servers.items():
            dropped = c.preload_hashes - initial[a]
            self.assertEqual(len(dropped), c.preload_dropped[a])
            self.assertEqual(initial[a], set(server.held))
            for message_hash in dropped:
                keepers = [
                    b
                    for b in c.servers
                    if b != a
                    and b in reach[a]
                    and message_hash in initial[b]
                ]
                self.assertTrue(keepers, (a, message_hash))

    def test_an_archive_with_no_reachable_peer_drops_nothing(self):
        nodes = [
            {
                "index": index,
                "x": float(index) * 1000.0,
                "y": 0.0,
                "role": "REPEATER",
                "archive": index in (0, 3),
            }
            for index in range(6)
        ]
        links = []
        for a, b in ((0, 1), (1, 2), (3, 4), (4, 5)):
            for src, dst in ((a, b), (b, a)):
                links.append({"a": src, "b": dst, "snr": 20.0})
        with tempfile.TemporaryDirectory() as tmp:
            topology = Path(tmp) / "two-components.json"
            topology.write_text(
                json.dumps(
                    {"schema": "sfpp-topology-v2", "nodes": nodes, "links": links}
                )
            )
            c = bench._campaign(
                "enum", "SHORT_FAST", 2, 7, 60,
                extra=["--preload-drop", "0.5"],
                topology_file=str(topology),
            )
        self.addCleanup(c.close)
        bench._preload(c, 1)
        self.assertEqual(sorted(c.servers), [0, 3])
        for index in c.servers:
            self.assertEqual(c.preload_dropped[index], 0)
            self.assertEqual(
                c.preload_repairable[index], c.preload_initial_held[index]
            )
            self.assertEqual(len(c.preload_initial_held[index]), 32)

    def test_a_damaged_start_carries_its_history_repair_block(self):
        result = bench.scenario_t2(
            arm="enum", preset="SHORT_FAST", n=3, seed=7, hours=2, behind=1,
            preload_buckets=1, extra=["--preload-drop", "0.5"],
        )
        block = result["scorecard"]["history_repair"]
        self.assertEqual(block["objects"], 32)
        self.assertTrue(block["archives"])
        for row in block["archives"].values():
            self.assertLessEqual(row["held_end"], row["repairable"])
            self.assertEqual(row["repairable"] - row["initial_held"], row["dropped"])
            self.assertEqual(row["series"][0]["held"], row["initial_held"])
            self.assertEqual(row["series"][-1]["t_s"], 7_200.0)

    def test_the_drop_is_seeded_and_recorded_in_a_result(self):
        a = self.build(0.5, seed=7)
        b = self.build(0.5, seed=7)
        d = self.build(0.5, seed=8)
        self.assertEqual(
            {i: set(s.held) for i, s in a.servers.items()},
            {i: set(s.held) for i, s in b.servers.items()},
        )
        self.assertNotEqual(
            {i: set(s.held) for i, s in a.servers.items()},
            {i: set(s.held) for i, s in d.servers.items()},
        )
        result = bench.scenario_t2(
            arm="enum", preset="SHORT_FAST", n=3, seed=7, hours=2, behind=1,
            preload_buckets=1, extra=["--preload-drop", "0.5"],
        )
        self.assertEqual(result["preload_drop"], 0.5)
        archives = sorted(int(i) for i in result["roles"]["archives"])
        self.assertEqual(result["preload_dropped"], {str(i): 16 for i in archives})

    def test_the_chain_arm_refuses_a_damaged_start(self):
        with self.assertRaises(SystemExit):
            self.build(0.5, arm="chain")


if __name__ == "__main__":
    unittest.main()


class SignaturePolicy(unittest.TestCase):
    def test_a_strict_calibration_records_the_policy(self):
        c = bench._campaign(
            "enum",
            "SHORT_FAST",
            0.1,
            1,
            60,
            extra=[
                "--signature-policy",
                "STRICT",
                "--archive-signature-policy",
                "STRICT",
            ],
        )
        try:
            self.assertEqual(c.signature_policy, "STRICT")
            self.assertEqual(c.archive_signature_policy, "STRICT")
        finally:
            c.close()


class StrictCell(unittest.TestCase):
    def test_an_unsigned_broadcast_is_dropped_by_strict_receivers(self):
        result = bench.scenario_t2(
            arm="enum",
            preset="SHORT_FAST",
            n=1,
            seed=1,
            hours=0.2,
            behind=1,
            topology_file="sfpp/worlds/bench-trio/bench-trio-direct.json",
            extra=[
                "--mvp",
                "--signature-policy", "STRICT",
                "--archive-signature-policy", "STRICT",
                "--signing-policy-map", "0:BALANCED,1:STRICT,2:STRICT",
                "--text-lengths-csv", "sfpp/worlds/bench-trio/texts-200b.csv",
            ],
            return_after_h=0.0042,
        )
        self.assertGreater(
            result["scorecard"]["mesh_counters"]["dropped_unsigned_strict"], 0
        )

    def test_a_strict_cell_exchanges_after_the_nodeinfo_warmup(self):
        result = bench.scenario_t2(
            arm="enum", preset="SHORT_FAST", n=1, seed=1, hours=1.0, behind=1,
            topology_file="sfpp/worlds/bench-trio/bench-trio-direct.json",
            extra=[
                "--mvp",
                "--signature-policy", "STRICT",
                "--archive-signature-policy", "STRICT",
                "--text-lengths-csv", "sfpp/worlds/bench-trio/texts-150b.csv",
                "--broadcast-interval-s", "60",
            ],
            return_after_h=0.0042,
        )
        rows = result["scorecard"]["session_catchup"]
        self.assertTrue(any(row.get("held_by_end") for row in rows))



class WindowListingModel(unittest.TestCase):
    def test_a_window_listing_hole_asks_for_ids_not_a_range_sketch(self):
        # A whole-window advert that cannot decode leaves a listing hole. The firmware answers a
        # listing request with paged short IDs (SfppExchange.cpp:605-623); it never sends a range
        # sketch, which is what _ledger_send_listing used to start.
        c = bench._campaign(
            "enum", "SHORT_FAST", 0.1, 1, 60,
            extra=["--mvp", "--advert-arm", "W"],
        )
        try:
            servers = sorted(c.servers)
            server = c.servers[servers[0]]
            peer = servers[1]
            c.window_ms = c.window_ms or 24 * 3600_000.0
            c.window_margin_ms = c.window_margin_ms or 300_000.0
            c.ledger_listing_bounds[(server.index, 0)] = (
                0.0,
                c.window_ms - c.window_margin_ms,
            )
            c._ledger_for(server.index)
            sent = []
            c._sr_send = lambda node, kind, payload, length, **kw: (
                sent.append((kind, payload)) or True
            )
            c.ledger_inflight.pop((server.index, 0), None)
            c._ledger_send_listing(server, 0, peer)
        finally:
            c.close()
        self.assertTrue(sent, "the listing hole sent nothing")
        kind, payload = sent[0]
        self.assertEqual(kind, "sr:enum_request")
        self.assertTrue(payload.get("window"))


class BusyWindowAdvertQueue(unittest.TestCase):
    def _campaign(self):
        return bench._campaign(
            "enum", "SHORT_FAST", 0.1, 1, 60,
            extra=["--mvp", "--advert-arm", "W", "--queue-busy-advert"],
        )

    def test_a_repeated_peer_replaces_its_queued_advert(self):
        c = self._campaign()
        try:
            server = c.servers[sorted(c.servers)[0]]
            peer = sorted(c.servers)[1]
            c._queue_busy_window_advert(server, peer, {"src": peer, "mark": "old"})
            c._queue_busy_window_advert(server, peer, {"src": peer, "mark": "new"})
            queue = server.busy_window_adverts
            self.assertEqual(len(queue), 1)
            self.assertEqual(queue[0][1]["mark"], "new")
        finally:
            c.close()

    def test_the_oldest_queued_advert_is_evicted(self):
        c = self._campaign()
        try:
            server = c.servers[sorted(c.servers)[0]]
            for peer in range(100, 109):
                c._queue_busy_window_advert(server, peer, {"src": peer})
            queue = server.busy_window_adverts
            self.assertEqual(len(queue), 8)
            self.assertNotIn(100, [peer for peer, _ in queue])
            self.assertIn(108, [peer for peer, _ in queue])
        finally:
            c.close()

class BusyWindowAdvert(unittest.TestCase):
    def test_a_busy_whole_window_advert_is_queued_when_asked(self):
        c = bench._campaign(
            "enum", "SHORT_FAST", 0.1, 1, 60,
            extra=["--mvp", "--advert-arm", "W", "--queue-busy-advert"],
        )
        try:
            servers = sorted(c.servers)
            server = c.servers[servers[0]]
            peer = servers[1]
            c.window_exchange = "per-node"
            c.ledger_pulls[0] = {
                "observer": server.index,
                "deadline_ms": c.mesh.now + 60_000.0,
            }
            c._recv_whole_window_advert(
                server,
                {"src": peer, "content_class": c.content_class, "whole_window": True},
            )
            self.assertGreaterEqual(c.counters.queue_busy_advert, 1)
        finally:
            c.close()


class DamagedDeterminism(unittest.TestCase):
    def test_two_damaged_runs_are_identical(self):
        import json as _json
        import subprocess
        import sys

        from . import campaign_runner as CR
        from . import sim_compare as SC

        base = _json.loads((ROOT / "sfpp" / "campaigns" / "hop-limits.json").read_text())["base"]
        with tempfile.TemporaryDirectory() as tmp:
            outputs = []
            for index in range(2):
                out = Path(tmp) / f"damaged-{index}.json"
                subprocess.run(
                    [
                        sys.executable, "-m", "sfpp.bench", *base,
                        "--hours", "0.2", "--preload-drop", "0.25", "--seed", "1",
                        "--allow-dirty", "--out", str(out),
                    ],
                    cwd=str(ROOT),
                    env=CR.job_env(),
                    check=True,
                    capture_output=True,
                )
                outputs.append(out)
            differences, _notes = SC.compare(outputs[0], outputs[1])
            self.assertEqual(differences, [])
