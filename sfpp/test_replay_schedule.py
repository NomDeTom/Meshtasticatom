"""Tests for the deterministic eastcoast-mesh-to-uk-mesh-region text match and replay schedule.

Fixtures are synthetic: made-up keys, ids and positions, a tiny siphon database. The real corpus
is never read here, and the assertions are about ordering, folding and counts, not geography.
"""

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from . import replay_schedule as R


HOUR_MS = 3_600_000
BASE_MS = 1_700_000_000_000


def _fixture(root):
    keys = [R.hashlib.sha256(f"public-{i}".encode()).hexdigest() for i in range(12)]
    observers = keys[:2]
    last_hops = keys[2:5]
    extra = keys[5:8]
    outside = keys[8]
    zero = keys[9]

    links = {
        "observers": [
            {"public_key": observers[0], "lat": 54.6, "lon": -1.5},
            {"public_key": observers[1], "lat": 54.7, "lon": -1.6},
        ],
        "lastHopNodes": [
            {"public_key": last_hops[0], "lat": 54.8, "lon": -1.7},
            {"public_key": last_hops[1], "lat": 54.9, "lon": -1.8},
            {"public_key": last_hops[2], "lat": 55.0, "lon": -1.9},
        ],
        "links": [],
    }
    corescope = {
        "nodes": [
            {"public_key": observers[0].upper(), "lat": 54.6, "lon": -1.5,
             "role": "repeater", "relay_count_24h": 500, "advert_count": 9},
            {"public_key": last_hops[0], "lat": 54.8, "lon": -1.7,
             "role": "repeater", "relay_count_24h": 80, "advert_count": 4},
            {"public_key": extra[0], "lat": 54.4, "lon": -1.2,
             "role": "repeater", "relay_count_24h": 200, "advert_count": 10},
            {"public_key": extra[1], "lat": 54.5, "lon": -1.3,
             "role": "companion", "relay_count_24h": 50, "advert_count": 99},
            {"public_key": extra[2], "lat": 54.3, "lon": -1.1,
             "role": "room", "relay_count_24h": 50, "advert_count": 1},
            {"public_key": outside, "lat": 60.0, "lon": -1.0,
             "role": "repeater", "relay_count_24h": 999, "advert_count": 999},
            {"public_key": zero, "lat": 0, "lon": 0,
             "role": "repeater", "relay_count_24h": 999, "advert_count": 999},
        ],
    }
    (root / "links.json").write_text(json.dumps(links))
    (root / "corescope.json").write_text(json.dumps(corescope))

    senders = [f"sender-{i}" for i in range(10)]
    recipient_non_sender = "never-sends"
    broadcast = "broadcast-node"

    events = []
    for i, sender in enumerate(senders[:5]):
        for j in range(3):
            events.append((BASE_MS + 25 * HOUR_MS + j * 1000, sender, broadcast, 40 + i))
    for i, sender in enumerate(senders[5:8]):
        events.append((BASE_MS + 26 * HOUR_MS + i * 1000, sender, broadcast, 50 + i))
    events.append((BASE_MS + 25 * HOUR_MS + 500, senders[0], recipient_non_sender, 61))
    events.append((BASE_MS + 26 * HOUR_MS + 500, senders[1], recipient_non_sender, 62))
    early = [(BASE_MS + HOUR_MS + i * 1000, senders[8], broadcast, 70 + i) for i in range(2)]
    events.extend(early)

    database = root / "siphon.db"
    connection = sqlite3.connect(str(database))
    connection.executescript(
        """
        CREATE TABLE MeshtasticNode (id TEXT PRIMARY KEY, node_num INTEGER, hex_id TEXT);
        CREATE TABLE LoraPacket (id TEXT PRIMARY KEY, recorded_at INTEGER, payload_bytes BLOB);
        CREATE TABLE MeshtasticPacket (
            id TEXT PRIMARY KEY, original_id TEXT, from_node_id TEXT,
            to_node_id TEXT, type TEXT
        );
        """
    )
    connection.executemany(
        "INSERT INTO MeshtasticNode VALUES (?,?,?)",
        [(broadcast, 4294967295, "!ffffffff"), (recipient_non_sender, 1, "!00000001")]
        + [(sender, i + 2, f"!{i + 2:08x}") for i, sender in enumerate(senders)],
    )
    for index, (at_ms, sender, recipient, length) in enumerate(events):
        connection.execute(
            "INSERT INTO LoraPacket VALUES (?,?,?)",
            (f"lp-{index}", at_ms, b"x" * length),
        )
        connection.execute(
            "INSERT INTO MeshtasticPacket VALUES (?,?,?,?,?)",
            (f"mp-{index}", f"lp-{index}", sender, recipient, "TEXT_MESSAGE_APP"),
        )
    for index, sender in enumerate(senders):
        for extra_index in range(index % 4):
            packet = f"noise-{index}-{extra_index}"
            connection.execute(
                "INSERT INTO LoraPacket VALUES (?,?,?)",
                (packet, BASE_MS + 10 * HOUR_MS, b"y"),
            )
            connection.execute(
                "INSERT INTO MeshtasticPacket VALUES (?,?,?,?,?)",
                (packet, packet, sender, broadcast, "NODEINFO_APP"),
            )
    connection.commit()
    connection.close()

    return {
        "senders": senders,
        "events": events,
        "early": early,
        "recipient_non_sender": recipient_non_sender,
        "broadcast": broadcast,
        "links": root / "links.json",
        "corescope": root / "corescope.json",
        "siphon": database,
        "keys": keys,
    }


class ReplaySchedule(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.fx = _fixture(self.root)
        self.inputs = R.build_inputs(
            self.fx["links"], self.fx["corescope"], self.fx["siphon"]
        )

    def tearDown(self):
        self._tmp.cleanup()

    def test_node_order_is_the_sorted_public_key_order(self):
        nodes = self.inputs["nodes"]
        self.assertEqual(len(nodes), 8)
        self.assertEqual([node["key"] for node in nodes], sorted(node["key"] for node in nodes))
        self.assertEqual(sum(1 for node in nodes if node["observer"]), 2)

    def test_out_of_box_and_zero_positions_are_dropped(self):
        keys = {node["key"] for node in self.inputs["nodes"]}
        self.assertNotIn(self.fx["keys"][8], keys)
        self.assertNotIn(self.fx["keys"][9], keys)

    def test_ranking_is_observers_then_activity(self):
        ranking = self.inputs["ranked_ne"]
        nodes = self.inputs["nodes"]
        self.assertEqual(sorted(ranking), list(range(len(nodes))))
        observers = [index for index, node in enumerate(nodes) if node["observer"]]
        self.assertEqual(set(ranking[: len(observers)]), set(observers))
        rest = ranking[len(observers):]
        activity = [
            (-nodes[index]["relay_count_24h"], -nodes[index]["advert_count"])
            for index in rest
        ]
        self.assertEqual(activity, sorted(activity))

    def test_mapping_is_identical_on_two_runs(self):
        again = R.build_inputs(
            self.fx["links"], self.fx["corescope"], self.fx["siphon"]
        )
        self.assertEqual(self.inputs["mapping"], again["mapping"])
        first = R.make_report(self.inputs)
        second = R.make_report(again)
        self.assertEqual(first["mapping_sha256"], second["mapping_sha256"])
        self.assertEqual(first["window_sha256"], second["window_sha256"])

    def test_senders_past_n_fold_deterministically(self):
        ne_count = self.inputs["ne_count"]
        senders = self.inputs["senders"]
        mapping = self.inputs["mapping"]
        self.assertGreater(len(senders), ne_count)
        past = [(rank, node_id) for rank, node_id in enumerate(senders) if rank >= ne_count]
        self.assertTrue(past)
        for rank, node_id in past:
            expected = R.fold_index(node_id, ne_count)
            self.assertEqual(mapping[node_id], expected)
            self.assertEqual(
                R.build_mapping(senders, ne_count)[node_id],
                expected,
            )

    def test_slice_row_count_equals_the_slice_text_count(self):
        report = R.make_report(self.inputs)
        self.assertEqual(report["slice_texts"], len(report["window_rows"]))
        self.assertEqual(sum(report["slice_per_hour"]), report["slice_texts"])
        self.assertEqual(
            report["slice_texts"],
            sum(1 for at_ms, _, _, _ in self.fx["events"]
                if self.inputs["start_ms"] <= at_ms <= self.inputs["end_ms"]),
        )

    def test_broadcast_and_unmapped_recipients(self):
        report = R.make_report(self.inputs)
        destinations = [row["dst_index"] for row in report["window_rows"]]
        self.assertIn(R.BROADCAST_DST, destinations)
        expected = R.fold_index(self.fx["recipient_non_sender"], self.inputs["ne_count"])
        self.assertIn(expected, destinations)

    def test_written_schedule_carries_no_ids(self):
        report = R.make_report(self.inputs)
        path = self.root / "window.csv"
        R.write_schedule(report["window_rows"], path)
        text = path.read_text()
        for node_id in [self.fx["broadcast"], self.fx["recipient_non_sender"]] + self.fx["senders"]:
            self.assertNotIn(node_id, text)
        self.assertEqual(len(text.splitlines()), report["slice_texts"] + 1)
        loaded = R.read_schedule(path)
        self.assertEqual(len(loaded), report["slice_texts"])
        self.assertEqual(
            [row["src_index"] for row in loaded],
            [row["src_index"] for row in report["window_rows"]],
        )

    def test_the_busiest_window_is_the_dense_burst(self):
        report = R.make_report(self.inputs)
        self.assertGreaterEqual(report["slice_texts"], len(self.fx["early"]) + 1)
        early_in_window = [
            at_ms for at_ms, _, _, _ in self.fx["early"]
            if self.inputs["start_ms"] <= at_ms <= self.inputs["end_ms"]
        ]
        self.assertEqual(early_in_window, [])


class UniqueReplay(unittest.TestCase):
    """A reception is not a text: the same packet heard again through a relay is a second row."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.fx = _fixture(self.root)
        connection = sqlite3.connect(str(self.fx["siphon"]))
        connection.execute("ALTER TABLE MeshtasticPacket ADD COLUMN mesh_packet_id INTEGER")
        texts = connection.execute(
            "SELECT id FROM MeshtasticPacket WHERE type = 'TEXT_MESSAGE_APP' ORDER BY id"
        ).fetchall()
        for index, (packet,) in enumerate(texts):
            connection.execute(
                "UPDATE MeshtasticPacket SET mesh_packet_id = ? WHERE id = ?", (5000 + index, packet)
            )
        # Hear the first two texts again 2.5 s later, through another relay.
        self.repeats = 2
        for index in range(self.repeats):
            at_ms, sender, recipient, length = self.fx["events"][index]
            connection.execute(
                "INSERT INTO LoraPacket VALUES (?,?,?)",
                (f"rep-{index}", at_ms + 2500, b"x" * length),
            )
            connection.execute(
                "INSERT INTO MeshtasticPacket VALUES (?,?,?,?,?,?)",
                (f"mrep-{index}", f"rep-{index}", sender, recipient, "TEXT_MESSAGE_APP", 5000 + index),
            )
        connection.commit()
        connection.close()

    def tearDown(self):
        self._tmp.cleanup()

    def test_the_default_keeps_every_reception(self):
        rows = R.load_text_rows(self.fx["siphon"])
        self.assertEqual(len(rows), len(self.fx["events"]) + self.repeats)
        self.assertTrue(all(row.packet_id is None for row in rows))

    def test_first_receptions_drop_only_the_repeats(self):
        rows = R.load_text_rows(self.fx["siphon"], with_packet_ids=True)
        kept = R.first_receptions(rows)
        self.assertEqual(len(kept), len(self.fx["events"]))
        self.assertEqual(
            sorted(row.at_ms for row in kept), sorted(event[0] for event in self.fx["events"])
        )

    def test_the_same_senders_map_to_the_same_nodes_and_the_busiest_day_has_fewer_texts(self):
        args = (self.fx["links"], self.fx["corescope"], self.fx["siphon"])
        standard = R.build_inputs(*args)
        unique = R.build_inputs(*args, unique=True)
        self.assertEqual(standard["mapping"], unique["mapping"])
        self.assertEqual(len(standard["rows"]), len(self.fx["events"]) + self.repeats)
        self.assertEqual(len(unique["rows"]), len(self.fx["events"]))
        # Both repeats fall in the busiest window.
        self.assertEqual(standard["best_count"] - unique["best_count"], self.repeats)

    def test_a_named_window_reads_one_day_without_its_repeats(self):
        args = (self.fx["links"], self.fx["corescope"], self.fx["siphon"])
        standard = R.build_inputs(*args)
        window = (standard["start_ms"], standard["end_ms"])
        same_day = R.build_inputs(*args, unique=True, window=window)
        self.assertEqual((same_day["start_ms"], same_day["end_ms"]), window)
        self.assertEqual(standard["best_count"] - same_day["best_count"], self.repeats)

    def test_the_command_writes_its_own_files_and_leaves_the_standard_ones_alone(self):
        out = self.root / "derived"
        R.main(
            [
                "--links", str(self.fx["links"]),
                "--corescope", str(self.fx["corescope"]),
                "--siphon", str(self.fx["siphon"]),
                "--out-dir", str(out),
                "--unique",
            ]
        )
        names = sorted(path.name for path in out.iterdir())
        self.assertEqual(names, ["eastcoast-mesh-replay-busiest24h-unique.csv", "eastcoast-mesh-replay-full-unique.csv"])


class ComponentMapping(unittest.TestCase):
    """With a topology file, senders land on the component the world actually connects."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.fx = _fixture(self.root)
        self.topology = self.root / "topology.json"

    def tearDown(self):
        self._tmp.cleanup()

    def write_topology(self, node_count, component, components=None):
        self.topology.write_text(
            json.dumps(
                {
                    "node_count": node_count,
                    "nodes": [{"index": i} for i in range(node_count)],
                    "observed": {
                        "components": components or [len(component), node_count - len(component)],
                        "largest_component_nodes": component,
                    },
                }
            )
        )
        return self.topology

    def inputs(self):
        return R.build_inputs(
            self.fx["links"],
            self.fx["corescope"],
            self.fx["siphon"],
            topology_file=self.topology,
        )

    def test_every_mapped_sender_and_recipient_is_in_the_component(self):
        component = [0, 1, 2, 3, 4, 5, 7]
        self.write_topology(10, component)
        inputs = self.inputs()
        self.assertEqual(inputs["component"], component)
        self.assertEqual(len(inputs["mapping"]), len(inputs["senders"]))
        self.assertTrue(set(inputs["mapping"].values()) <= set(component))
        report = R.make_report(inputs)
        for row in report["window_rows"]:
            self.assertIn(row["src_index"], component)
            if row["dst_index"] >= 0:
                self.assertIn(row["dst_index"], component)

    def test_the_component_size_is_in_the_report(self):
        self.write_topology(10, [0, 1, 2, 3, 4, 5, 7], components=[7, 3])
        report = R.make_report(self.inputs())
        self.assertEqual(report["world_nodes"], 10)
        self.assertEqual(report["component_size"], 7)
        self.assertEqual(report["components"], [7, 3])
        self.assertEqual(report["component_nodes"], [0, 1, 2, 3, 4, 5, 7])

    def test_a_two_component_world_sends_nothing_to_the_island(self):
        island = {8, 9}
        self.write_topology(10, [0, 1, 2, 3, 4, 5, 7], components=[7, 3])
        report = R.make_report(self.inputs())
        for row in report["full_rows"]:
            self.assertNotIn(row["src_index"], island)
            self.assertNotIn(row["dst_index"], island)

    def test_the_component_mapping_is_deterministic_and_loses_no_text(self):
        self.write_topology(10, [0, 1, 2, 3, 4, 5, 7])
        first = R.make_report(self.inputs())
        second = R.make_report(self.inputs())
        self.assertEqual(first["mapping_sha256"], second["mapping_sha256"])
        self.assertEqual(first["window_sha256"], second["window_sha256"])
        self.assertEqual(first["slice_texts"], len(first["window_rows"]))
        self.assertEqual(first["slice_texts"], second["slice_texts"])
        self.assertEqual(
            sorted(row["t_s"] for row in first["window_rows"]),
            sorted(row["t_s"] for row in second["window_rows"]),
        )

    def test_without_a_topology_the_mapping_still_covers_every_node(self):
        inputs = R.build_inputs(self.fx["links"], self.fx["corescope"], self.fx["siphon"])
        self.assertIsNone(inputs["component"])
        self.assertTrue(all(0 <= value < inputs["ne_count"] for value in inputs["mapping"].values()))


class ScheduleWorldCheck(unittest.TestCase):
    """A v3 world needs a schedule built for it; indices alone cannot reveal a stale v2 one."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.v3 = self.write_topology("v3.json", "sfpp-topology-v3")
        self.v2 = self.write_topology("v2.json", "sfpp-topology-v2")
        self.schedule = self.root / "eastcoast-mesh-replay-busiest24h-unique.csv"
        R.write_schedule(
            [
                {
                    "t_s": 0.5,
                    "at_ms": BASE_MS,
                    "src_index": 1,
                    "dst_index": -1,
                    "payload_len": 40,
                }
            ],
            self.schedule,
        )

    def tearDown(self):
        self._tmp.cleanup()

    def write_topology(self, name, schema):
        path = self.root / name
        path.write_text(
            json.dumps(
                {
                    "schema": schema,
                    "node_count": 10,
                    "nodes": [{"index": i} for i in range(10)],
                    "observed": {
                        "components": [10],
                        "largest_component_nodes": list(range(10)),
                    },
                }
            )
        )
        return path

    def test_a_v3_world_refuses_a_schedule_without_metadata(self):
        with self.assertRaises(ValueError) as caught:
            R.check_schedule_world(self.schedule, self.v3)
        self.assertIn("no world metadata", str(caught.exception))
        self.assertIn(str(self.v3), str(caught.exception))

    def test_a_matching_sidecar_lets_the_schedule_run(self):
        rows = R.read_schedule(self.schedule)
        R.write_schedule_metadata(rows, self.schedule, self.v3)
        R.check_schedule_world(self.schedule, self.v3)

    def test_a_sidecar_for_another_world_is_refused(self):
        rows = R.read_schedule(self.schedule)
        R.write_schedule_metadata(rows, self.schedule, self.v3)
        with self.assertRaises(ValueError) as caught:
            R.check_schedule_world(self.schedule, self.v2)
        self.assertIn("not", str(caught.exception))

    def test_a_v2_world_without_metadata_still_runs(self):
        R.check_schedule_world(self.schedule, self.v2)

    def test_the_sidecar_records_the_topology_identity_and_world_shape(self):
        rows = R.read_schedule(self.schedule)
        payload = R.write_schedule_metadata(rows, self.schedule, self.v3)
        self.assertEqual(payload["schema"], "sfpp-replay-schedule-v1")
        self.assertEqual(payload["topology"]["path"], str(self.v3))
        self.assertEqual(payload["world"]["schema"], "sfpp-topology-v3")
        self.assertEqual(payload["world"]["node_count"], 10)
        self.assertEqual(payload["world"]["component_size"], 10)
        self.assertEqual(payload["rows"], 1)
        self.assertEqual(payload["schedule_sha256"], R.schedule_digest(rows))


if __name__ == "__main__":
    unittest.main()


class ObservedLengths(unittest.TestCase):
    def test_subtract_radio_header(self):
        with tempfile.TemporaryDirectory() as root:
            fx = _fixture(Path(root))
            legacy = R.load_text_rows(fx["siphon"])
            observed = R.load_text_rows(fx["siphon"], wire_lengths=True)
            self.assertEqual(len(legacy), len(observed))
            for old, new in zip(legacy, observed):
                self.assertEqual(new.payload_len, old.payload_len - 16)
                self.assertEqual(new.length_source, "wire_observed")
