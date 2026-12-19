"""The committed reference world: deterministic bytes, the observed shape, and the campaign default."""

import collections
import hashlib
import json
import statistics
import unittest
from pathlib import Path

from . import campaign as C
from . import reference_world as RW
from . import replay_schedule as RS
from . import traffic as T
from .topology_real import load_topology

ROOT = Path(__file__).resolve().parents[1]


def _diameter(adjacency):
    start = 0
    distance = {start: 0}
    queue = collections.deque([start])
    while queue:
        node = queue.popleft()
        for other in adjacency[node]:
            if other not in distance:
                distance[other] = distance[node] + 1
                queue.append(other)
    return len(distance), max(distance.values())


class ReferenceWorldBytes(unittest.TestCase):
    def test_regenerating_writes_the_committed_bytes(self):
        expected = RW.render()
        self.assertEqual(
            set(expected),
            {
                "sfpp/worlds/reference/ne-reference-topology.json",
                "sfpp/worlds/reference/ne-reference-schedule.csv",
                "sfpp/worlds/reference/ne-reference-schedule.meta.json",
            },
        )
        for relative, data in expected.items():
            self.assertEqual((ROOT / relative).read_bytes(), data, relative)

    def test_generation_is_repeatable_in_process(self):
        self.assertEqual(RW.render(), RW.render())


class ReferenceWorldShape(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.payload = json.loads(RW.TOPOLOGY_PATH.read_text(encoding="utf-8"))
        cls.nodes = cls.payload["nodes"]
        cls.links = cls.payload["links"]

    def test_node_and_archive_counts_follow_the_observed_world(self):
        self.assertEqual(self.payload["node_count"], 132)
        self.assertEqual(len(self.nodes), 132)
        self.assertEqual(self.payload["archive_count"], 10)
        self.assertEqual(sum(1 for node in self.nodes if node["archive"]), 10)

    def test_degree_histogram_is_the_observed_one(self):
        adjacency = collections.defaultdict(set)
        for link in self.links:
            adjacency[link["a"]].add(link["b"])
            adjacency[link["b"]].add(link["a"])
        histogram = collections.Counter(len(adjacency[i]) for i in range(len(self.nodes)))
        self.assertEqual(dict(sorted(histogram.items())), RW.DEGREE_HISTOGRAM)

    def test_the_link_table_is_connected_with_the_target_diameter(self):
        adjacency = collections.defaultdict(set)
        for link in self.links:
            adjacency[link["a"]].add(link["b"])
            adjacency[link["b"]].add(link["a"])
        seen, diameter = _diameter(adjacency)
        self.assertEqual(seen, len(self.nodes))
        self.assertEqual(diameter, RW.TARGET_DIAMETER)

    def test_measured_and_recorded_pairs_match_the_observed_split(self):
        self.assertEqual(self.payload["link_counts"]["pairs"], 606)
        self.assertEqual(self.payload["link_counts"]["measured"], 47)
        self.assertEqual(self.payload["link_counts"]["recorded"], 559)
        self.assertEqual(self.payload["link_counts"]["directed"], 1212)

    def test_measured_links_carry_the_observed_snr_population(self):
        measured = [link["snr"] for link in self.links if link["kind"] == "measured"]
        self.assertTrue(measured)
        self.assertGreaterEqual(min(measured), RW.MEASURED_SNR_MIN - 0.01)
        self.assertLessEqual(max(measured), RW.MEASURED_SNR_MAX + 0.01)
        self.assertAlmostEqual(statistics.mean(measured), RW.MEASURED_SNR_MEAN, delta=2.5)
        recorded = [link["snr"] for link in self.links if link["kind"] == "recorded"]
        self.assertEqual(set(recorded), {RW.RECORDED_SNR_DB})

    def test_roles_follow_the_modelled_census(self):
        roles = collections.Counter(node["role"] for node in self.nodes)
        self.assertEqual(roles["REPEATER"], RW.ARCHIVE_COUNT)
        ordinary = len(self.nodes) - RW.ARCHIVE_COUNT
        for role in ("ROUTER", "ROUTER_LATE", "CLIENT_BASE"):
            want = int(round(ordinary * RW.ROLE_MIX[role]))
            self.assertEqual(roles[role], want, role)
        self.assertGreater(roles["CLIENT_MUTE"], 0)
        self.assertGreater(roles["CLIENT"], 0)

    def test_the_topology_loads_as_a_fixed_scenario(self):
        scenario = load_topology(RW.TOPOLOGY_PATH)
        self.assertEqual(scenario.node_count, 132)
        self.assertEqual(len(scenario.archives), 10)
        self.assertTrue(scenario.fixed_geometry)
        self.assertEqual(len(scenario.links), 1212)


class BenchReport(unittest.TestCase):
    def test_a_bench_result_records_the_world_and_whether_sfpp_ran(self):
        from . import bench

        result = bench.scenario_t2(
            arm="enum",
            preset="SHORT_FAST",
            n=1,
            seed=1,
            hours=0.05,
            topology_file=str(RW.TOPOLOGY_PATH),
            extra=["--traffic-profile", "neutral"],
        )
        self.assertEqual(result["world"]["name"], RW.NAME)
        self.assertEqual(
            result["world"]["sha256"],
            hashlib.sha256(RW.TOPOLOGY_PATH.read_bytes()).hexdigest(),
        )
        self.assertTrue(result["sfpp_enabled"])


class ReferenceSchedule(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rows = RS.read_schedule(RW.SCHEDULE_PATH)

    def test_the_schedule_has_the_observed_population(self):
        self.assertEqual(len(self.rows), RW.SCHEDULE_ROWS)
        self.assertEqual(self.rows[-1]["t_s"], max(row["t_s"] for row in self.rows))
        self.assertEqual(
            sum(1 for row in self.rows if row["dst_index"] != RS.BROADCAST_DST), 0
        )
        hourly = collections.Counter(int(row["t_s"] // 3600) for row in self.rows)
        self.assertEqual(
            [hourly.get(hour, 0) for hour in range(24)], list(RW.HOURLY_COUNTS)
        )
        lengths = {row["payload_len"] for row in self.rows}
        self.assertTrue(lengths.issubset(set(RW.PAYLOAD_LENGTHS)))

    def test_every_source_is_a_node_and_no_archive(self):
        archives = set(
            json.loads(RW.TOPOLOGY_PATH.read_text(encoding="utf-8"))["observed"]["archives"]
        )
        for row in self.rows:
            self.assertGreaterEqual(row["src_index"], 0)
            self.assertLess(row["src_index"], RW.NODE_COUNT)
            self.assertNotIn(row["src_index"], archives)

    def test_the_sidecar_names_this_topology(self):
        RS.check_schedule_world(RW.SCHEDULE_PATH, RW.TOPOLOGY_PATH)
        meta = json.loads(RS.schedule_sidecar(RW.SCHEDULE_PATH).read_text(encoding="utf-8"))
        self.assertEqual(meta["topology"]["bytes"], RW.TOPOLOGY_PATH.stat().st_size)
        self.assertEqual(meta["rows"], RW.SCHEDULE_ROWS)


class CampaignDefault(unittest.TestCase):
    def _resolve(self, argv):
        return C.resolve_defaults(C.build_parser(length_defaults="legacy").parse_args(argv))

    def test_a_bare_campaign_uses_the_reference_world_and_no_sfpp(self):
        opts = self._resolve(["--hours", "0.01", "--no-charts"])
        self.assertEqual(Path(opts.topology_file).resolve(), RW.TOPOLOGY_PATH.resolve())
        self.assertEqual(opts.protocol, "none")
        self.assertEqual(opts.traffic_profile, "default")

    def test_an_explicit_world_is_untouched(self):
        opts = self._resolve(
            ["--hours", "0.01", "--no-charts", "--topology", "uniform", "--protocol", "sr"]
        )
        self.assertIsNone(opts.topology_file)
        self.assertEqual(opts.topology, "uniform")
        self.assertEqual(opts.protocol, "sr")

    def test_an_observed_world_is_untouched(self):
        opts = self._resolve(["--topology-file", "/tmp/observed.json"])
        self.assertEqual(opts.topology_file, "/tmp/observed.json")

    def test_mvp_stays_sfpp(self):
        opts = self._resolve(["--hours", "0.01", "--no-charts", "--mvp"])
        self.assertEqual(opts.protocol, "sketch")

    def test_a_direct_campaign_keeps_its_historical_defaults(self):
        opts = C.build_parser(length_defaults="legacy").parse_args(
            ["--hours", "0.01", "--traffic-profile", "neutral"]
        )
        campaign = C.Campaign(opts, 1)
        try:
            self.assertEqual(opts.protocol, "sr")
            self.assertEqual(opts.topology, "uniform")
            self.assertEqual(campaign.world_identity()["name"], "generated:uniform")
        finally:
            campaign.close()


class TrafficRateSwitches(unittest.TestCase):
    def test_intervals_and_text_rate_override_the_mix(self):
        opts = C.build_parser(length_defaults="legacy").parse_args(
            [
                "--topology-file", str(RW.TOPOLOGY_PATH),
                "--text-per-hour", "9",
                "--position-interval-s", "300",
                "--telemetry-interval-s", "600",
                "--nodeinfo-interval-s", "10800",
            ]
        )
        mix = {cls.name: C._traffic_class(opts, cls) for cls in C.MIX}
        self.assertEqual(mix["text"].per_hour, 9.0)
        self.assertEqual(mix["position"].per_hour, 12.0)
        self.assertEqual(mix["telemetry"].per_hour, 6.0)
        self.assertEqual(mix["nodeinfo"].per_hour, 3600.0 / 10800.0)

    def test_no_override_keeps_the_mix_with_the_observed_spread(self):
        # The observed per-role sender spread is the default now, so the three device classes
        # carry their role_spread; text and DM keep their class unchanged.
        opts = C.build_parser(length_defaults="legacy").parse_args([])
        for cls in C.MIX:
            tuned = C._traffic_class(opts, cls)
            if cls.name in T.OBSERVED_ROLE_SPREAD:
                self.assertEqual(dict(tuned.role_spread), T.OBSERVED_ROLE_SPREAD[cls.name])
                self.assertEqual(tuned.per_hour, cls.per_hour)
            else:
                self.assertEqual(tuned, cls)


if __name__ == "__main__":
    unittest.main()
