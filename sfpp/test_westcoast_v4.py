"""The v4 world fields and the availability/sensing/observer behaviour."""

import hashlib
import json
import random
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from . import campaign
from . import campaign_runner
from . import collate
from . import mesh as M
from . import reach as REACH
from . import topology_real as TR
from . import traffic as T
from . import world_guard as WG


def _world():
    return {
        "schema": "sfpp-topology-v4",
        "preset": "MEDIUM_FAST",
        "node_count": 2,
        "archive_count": 1,
        "nodes": [
            {"index": 0, "x": 0.0, "y": 0.0, "role": "ROUTER", "archive": True,
             "observer": True, "holdout": False, "height_m": 10.0},
            {"index": 1, "x": 1000.0, "y": 0.0, "role": "CLIENT", "archive": False,
             "observer": True, "holdout": True, "height_m": 1.5},
        ],
        "links": [
            {"a": 0, "b": 1, "snr": 4.0, "avail": 0.75, "avail_kind": "success",
             "avail_source": "table", "snr_source": "measured", "samples": 4},
            {"a": 1, "b": 0, "snr": 3.0, "avail": 0.5, "avail_kind": "listing",
             "avail_source": "listing", "snr_source": "measured", "samples": 4},
        ],
        "sense": [[0, 1, -110.0]],
        "radio_model": {"deterministic": True, "default_noise_dbm": -109.5},
        "observed": {"builder": "raw", "sources": {"anonymised": True},
                     "components": [2]},
    }


class Loader(unittest.TestCase):
    def test_v4_fields_reach_the_scenario(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "w.json"
            path.write_text(json.dumps(_world()), encoding="utf-8")
            scenario = TR.load_topology(path)
        self.assertEqual(scenario.schema, "sfpp-topology-v4")
        self.assertEqual(scenario.observers, [0, 1])
        self.assertEqual(scenario.holdout, [1])
        self.assertEqual(scenario.link_availability[(0, 1)], 0.75)
        self.assertEqual(scenario.link_availability_source[(0, 1)], "table")
        self.assertEqual(scenario.link_availability_source[(1, 0)], "listing")
        self.assertEqual(scenario.sense, [(0, 1, -110.0)])


class SecondAvailabilityField(unittest.TestCase):
    """A world may carry the three-step value in `avail_base` beside the presence `avail`."""

    def _scenario(self, with_base):
        world = _world()
        if with_base:
            first, second = world["links"]
            first["avail_base"], first["avail_base_kind"] = 0.5, "success"
            second["avail_base"], second["avail_base_kind"] = 0.25, "listing"
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "w.json"
            path.write_text(json.dumps(world), encoding="utf-8")
            return TR.load_topology(path)

    def test_the_second_field_reaches_the_scenario(self):
        scenario = self._scenario(True)
        self.assertEqual(scenario.link_availability_base[(0, 1)], 0.5)
        self.assertEqual(scenario.link_availability_base[(1, 0)], 0.25)
        self.assertEqual(scenario.link_availability_base_kind[(0, 1)], "success")
        self.assertEqual(scenario.link_availability[(0, 1)], 0.75)
        self.assertEqual(scenario.link_availability_source[(0, 1)], "table")

    def test_a_world_without_the_second_field_loads_empty_pairs(self):
        scenario = self._scenario(False)
        self.assertEqual(scenario.link_availability_base, {})
        self.assertEqual(scenario.link_availability_base_kind, {})

    def test_the_base_field_keeps_the_presence_labels(self):
        scenario = self._scenario(True)
        values, sources = campaign._availability_field_pair(scenario, "avail_base")
        self.assertEqual(values[(0, 1)], 0.5)
        self.assertEqual(sources[(0, 1)], "table")
        self.assertEqual(sources[(1, 0)], "listing")

    def test_the_default_field_is_the_presence_pair(self):
        scenario = self._scenario(True)
        values, sources = campaign._availability_field_pair(scenario, "avail")
        self.assertEqual(values[(0, 1)], 0.75)
        self.assertEqual(sources[(0, 1)], "table")
        self.assertEqual(values, scenario.link_availability)

    def test_a_link_missing_the_base_is_an_error(self):
        scenario = self._scenario(True)
        del scenario.link_availability_base[(1, 0)]
        with self.assertRaisesRegex(ValueError, "1 of 2"):
            campaign._availability_field_pair(scenario, "avail_base")

    def test_a_world_without_any_base_is_an_error(self):
        scenario = self._scenario(False)
        with self.assertRaisesRegex(ValueError, "avail_base"):
            campaign._availability_field_pair(scenario, "avail_base")


class Availability(unittest.TestCase):
    def _mesh(self, **kwargs):
        conf = M.make_config(preset="MEDIUM_FAST", region="US")
        return M.build(
            conf, 2, 2000.0, random.Random(1), min_dist=10.0,
            fixed_links={(0, 1): 20.0, (1, 0): 20.0}, **kwargs
        )

    def _deliver(self, mesh):
        received = []
        mesh._receive = lambda rx, packet, rssi: received.append(rx) or "received"
        tx = M.Transmission(M.Packet(1, 0, M.BROADCAST, 40), 0, 0.0, 100.0, M.CLIENT)
        mesh._deliver(tx)
        return received

    def test_zero_presence_drops_the_link_before_the_per_draw(self):
        mesh = self._mesh(link_availability={(0, 1): 0.0}, availability_k=1.0)
        self.assertEqual(self._deliver(mesh), [])
        self.assertEqual(mesh.stats["lost_to_availability"], 1)

    def test_full_presence_is_unchanged(self):
        mesh = self._mesh(link_availability={(0, 1): 1.0}, availability_k=1.0)
        self.assertEqual(self._deliver(mesh), [1])
        self.assertEqual(mesh.stats["lost_to_availability"], 0)

    def _rate(self, mesh, trials=400):
        received = []
        mesh._receive = lambda rx, packet, rssi: received.append(rx) or "received"
        for packet_id in range(1, trials + 1):
            tx = M.Transmission(
                M.Packet(packet_id, 0, M.BROADCAST, 40), 0, 0.0, 100.0, M.CLIENT)
            mesh._deliver(tx)
        return len(received) / trials

    def test_a_table_link_is_not_scaled_by_k(self):
        mesh = self._mesh(
            link_availability={(0, 1): 0.5}, availability_k=2.0,
            link_availability_source={(0, 1): "table"})
        self.assertAlmostEqual(self._rate(mesh), 0.5, delta=0.08)

    def test_a_measured_link_is_scaled_by_k(self):
        mesh = self._mesh(
            link_availability={(0, 1): 0.5}, availability_k=2.0,
            link_availability_source={(0, 1): "listing"})
        self.assertAlmostEqual(self._rate(mesh), 0.25, delta=0.08)

    def test_role_availability_sets_the_exponent_per_receiver(self):
        # A ROUTER sender to a CLIENT receiver over a measured link. The base k makes the
        # presence 0.25; the role map lifts the client's exponent to 1.0, so it decodes at 0.5.
        mesh = self._mesh(
            link_availability={(0, 1): 0.5}, availability_k=2.0,
            link_availability_source={(0, 1): "listing"},
            availability_k_by_role={"CLIENT": 1.0, "ROUTER": 2.0})
        self.assertAlmostEqual(self._rate(mesh), 0.5, delta=0.08)

    def test_off_by_default_and_on_a_v3_world(self):
        mesh = self._mesh(link_availability={}, availability_k=1.0)
        self.assertEqual(self._deliver(mesh), [1])
        self.assertEqual(mesh.stats["lost_to_availability"], 0)
        mesh = self._mesh(link_availability={(0, 1): 0.0})
        self.assertEqual(self._deliver(mesh), [1])
        self.assertEqual(mesh.stats["lost_to_availability"], 0)


class FirstHopOnlyPresence(unittest.TestCase):
    def _mesh(self, **kwargs):
        conf = M.make_config(preset="MEDIUM_FAST", region="US")
        return M.build(
            conf, 2, 2000.0, random.Random(1), min_dist=10.0,
            fixed_links={(0, 1): 20.0, (1, 0): 20.0}, **kwargs
        )

    @staticmethod
    def _relayed(hops_taken):
        packet = M.Packet(9, 0, M.BROADCAST, 40)
        packet.hop_start, packet.hop_limit = hops_taken, 0
        return packet

    def test_the_presence_draw_gates_the_origin_but_not_a_relay(self):
        mesh = self._mesh(link_availability={(0, 1): 0.0}, availability_k=1.0,
                          availability_first_hop_only=True)
        received = []
        mesh._receive = lambda rx, packet, rssi: received.append(rx) or "received"
        mesh._deliver(M.Transmission(M.Packet(1, 0, M.BROADCAST, 40), 0, 0.0, 100.0, M.CLIENT))
        self.assertEqual(received, [])
        mesh._deliver(M.Transmission(self._relayed(1), 0, 100.0, 200.0, M.CLIENT))
        self.assertEqual(received, [1])
        self.assertEqual(mesh.stats["lost_to_availability"], 1)


class AfterFirstHopPresence(unittest.TestCase):
    def _mesh(self, **kwargs):
        conf = M.make_config(preset="MEDIUM_FAST", region="US")
        return M.build(
            conf, 2, 2000.0, random.Random(1), min_dist=10.0,
            fixed_links={(0, 1): 20.0, (1, 0): 20.0}, **kwargs
        )

    @staticmethod
    def _relayed(hops_taken):
        packet = M.Packet(9, 0, M.BROADCAST, 40)
        packet.hop_start, packet.hop_limit = hops_taken, 0
        return packet

    def test_the_presence_draw_gates_a_relay_but_not_the_origin(self):
        mesh = self._mesh(link_availability={(0, 1): 0.0}, availability_k=1.0,
                          availability_after_first_hop=True)
        received = []
        mesh._receive = lambda rx, packet, rssi: received.append(rx) or "received"
        mesh._deliver(M.Transmission(M.Packet(1, 0, M.BROADCAST, 40), 0, 0.0, 100.0, M.CLIENT))
        self.assertEqual(received, [1])
        mesh._deliver(M.Transmission(self._relayed(1), 0, 100.0, 200.0, M.CLIENT))
        self.assertEqual(received, [1])
        self.assertEqual(mesh.stats["lost_to_availability"], 1)


class TwoExponentPresence(unittest.TestCase):
    """A separate exponent for the origin's own transmission and for later hops."""

    def _mesh(self, **kwargs):
        conf = M.make_config(preset="MEDIUM_FAST", region="US")
        return M.build(
            conf, 2, 2000.0, random.Random(1), min_dist=10.0,
            fixed_links={(0, 1): 20.0, (1, 0): 20.0}, **kwargs
        )

    @staticmethod
    def _origin(packet_id=1):
        return M.Transmission(
            M.Packet(packet_id, 0, M.BROADCAST, 40), 0, 0.0, 100.0, M.CLIENT)

    @staticmethod
    def _relayed(packet_id=9):
        packet = M.Packet(packet_id, 0, M.BROADCAST, 40)
        packet.hop_start, packet.hop_limit = 1, 0
        return M.Transmission(packet, 0, 100.0, 200.0, M.CLIENT)

    def _run(self, mesh, packet_id=1, relayed=False):
        received = []
        mesh._receive = lambda rx, packet, rssi: received.append(rx) or "received"
        mesh._deliver(self._relayed(packet_id) if relayed else self._origin(packet_id))
        return received

    def test_first_hop_exponent_gates_the_origin_but_not_a_relay(self):
        mesh = self._mesh(link_availability={(0, 1): 0.0},
                          availability_k_first_hop=1.0)
        self.assertEqual(self._run(mesh), [])
        self.assertEqual(self._run(mesh, relayed=True), [1])
        self.assertEqual(mesh.stats["lost_to_availability"], 1)

    def test_after_first_hop_exponent_gates_a_relay_but_not_the_origin(self):
        mesh = self._mesh(link_availability={(0, 1): 0.0},
                          availability_k_after_first_hop=1.0)
        self.assertEqual(self._run(mesh), [1])
        self.assertEqual(self._run(mesh, relayed=True), [])
        self.assertEqual(mesh.stats["lost_to_availability"], 1)

    def test_both_exponents_use_their_own_hops_and_k0_passes(self):
        mesh = self._mesh(link_availability={(0, 1): 0.0},
                          availability_k_first_hop=0.0,
                          availability_k_after_first_hop=1.0)
        self.assertEqual(self._run(mesh), [1])
        self.assertEqual(self._run(mesh, relayed=True), [])
        self.assertEqual(mesh.stats["lost_to_availability"], 1)
        mesh = self._mesh(link_availability={(0, 1): 0.0},
                          availability_k_first_hop=1.0,
                          availability_k_after_first_hop=0.0)
        self.assertEqual(self._run(mesh), [])
        self.assertEqual(self._run(mesh, relayed=True), [1])
        self.assertEqual(mesh.stats["lost_to_availability"], 1)

    def test_k1_reproduces_the_raw_probability_in_its_own_scope(self):
        mesh = self._mesh(link_availability={(0, 1): 0.5},
                          link_availability_source={(0, 1): "listing"},
                          availability_k_first_hop=1.0)
        mesh._receive = lambda rx, packet, rssi: "received"
        origin = sum(
            1 for packet_id in range(1, 401)
            if self._run(mesh, packet_id=packet_id) == [1])
        self.assertAlmostEqual(origin / 400, 0.5, delta=0.08)

    def test_k0_alone_takes_no_draw_on_a_table_link_again(self):
        # An unset H falls back to the hop's K, so K 0 is still "no presence draw".
        mesh = self._mesh(link_availability={(0, 1): 0.0},
                          link_availability_source={(0, 1): "table"},
                          availability_k_first_hop=0.0)
        self.assertEqual(self._run(mesh), [1])
        self.assertEqual(mesh.stats["lost_to_availability"], 0)

    def test_an_unset_later_exponent_leaves_a_table_relay_ungated(self):
        # The --availability-k-after-first-hop help text promises this.
        mesh = self._mesh(link_availability={(0, 1): 0.0},
                          link_availability_source={(0, 1): "table"},
                          availability_k_first_hop=1.0)
        self.assertEqual(self._run(mesh), [])
        self.assertEqual(self._run(mesh, relayed=True), [1])
        self.assertEqual(mesh.stats["lost_to_availability"], 1)

    def test_k0_later_takes_no_draw_on_a_table_relay(self):
        mesh = self._mesh(link_availability={(0, 1): 0.0},
                          link_availability_source={(0, 1): "table"},
                          availability_k_first_hop=1.0,
                          availability_k_after_first_hop=0.0)
        self.assertEqual(self._run(mesh), [])
        self.assertEqual(self._run(mesh, relayed=True), [1])
        self.assertEqual(mesh.stats["lost_to_availability"], 1)

    def test_h_and_j_zero_take_no_draw_on_a_table_link(self):
        mesh = self._mesh(link_availability={(0, 1): 0.0},
                          link_availability_source={(0, 1): "table"},
                          availability_k_first_hop=0.0,
                          availability_k_after_first_hop=0.0,
                          availability_h_first_hop=0.0,
                          availability_j_after_first_hop=0.0)
        self.assertEqual(self._run(mesh), [1])
        self.assertEqual(self._run(mesh, relayed=True), [1])
        self.assertEqual(mesh.stats["lost_to_availability"], 0)

    def test_an_explicit_h_keeps_a_table_link_raw(self):
        mesh = self._mesh(link_availability={(0, 1): 0.5},
                          link_availability_source={(0, 1): "table"},
                          availability_k_first_hop=2.0,
                          availability_h_first_hop=1.0)
        self.assertAlmostEqual(
            mesh._availability_probability(0, 1, 0), 0.5, places=6)

    def test_an_unset_h_follows_the_per_hop_k_on_a_table_link(self):
        # H = 1 is raw; an unset H is the hop's K, so the table link is gated at K too.
        mesh = self._mesh(link_availability={(0, 1): 0.5},
                          link_availability_source={(0, 1): "table"},
                          availability_k_first_hop=2.0)
        self.assertAlmostEqual(
            mesh._availability_probability(0, 1, 0), 0.25, places=6)

    def test_without_the_new_settings_the_single_exponent_still_applies(self):
        mesh = self._mesh(link_availability={(0, 1): 0.0}, availability_k=1.0)
        self.assertEqual(self._run(mesh), [])
        self.assertEqual(self._run(mesh, relayed=True), [])
        self.assertEqual(mesh.stats["lost_to_availability"], 2)
        mesh = self._mesh(link_availability={(0, 1): 0.0})
        self.assertEqual(self._run(mesh), [1])
        self.assertEqual(self._run(mesh, relayed=True), [1])
        self.assertEqual(mesh.stats["lost_to_availability"], 0)


class RawAvailabilityTable(unittest.TestCase):
    """H and J scale table/table-imputed links; non-table links keep the K exponents."""

    def _mesh(self, **kwargs):
        conf = M.make_config(preset="MEDIUM_FAST", region="US")
        return M.build(
            conf, 2, 2000.0, random.Random(1), min_dist=10.0,
            fixed_links={(0, 1): 20.0, (1, 0): 20.0}, **kwargs
        )

    @staticmethod
    def _origin(packet_id=1):
        return M.Transmission(
            M.Packet(packet_id, 0, M.BROADCAST, 40), 0, 0.0, 100.0, M.CLIENT)

    @staticmethod
    def _relayed(packet_id=9):
        packet = M.Packet(packet_id, 0, M.BROADCAST, 40)
        packet.hop_start, packet.hop_limit = 1, 0
        return M.Transmission(packet, 0, 100.0, 200.0, M.CLIENT)

    def _run(self, mesh, packet_id=1, relayed=False):
        received = []
        mesh._receive = lambda rx, packet, rssi: received.append(rx) or "received"
        mesh._deliver(self._relayed(packet_id) if relayed else self._origin(packet_id))
        return received

    def _rate(self, mesh, trials=400, relayed=False):
        mesh._receive = lambda rx, packet, rssi: "received"
        hits = sum(
            1 for packet_id in range(1, trials + 1)
            if self._run(mesh, packet_id=packet_id, relayed=relayed) == [1])
        return hits / trials

    def test_explicit_h_and_j_keep_a_table_link_raw(self):
        # H = J = 1 is the raw fitted probability; K still scales a measured link.
        table = self._mesh(
            link_availability={(0, 1): 0.5},
            link_availability_source={(0, 1): "table"},
            availability_k_first_hop=2.0, availability_k_after_first_hop=2.0,
            availability_h_first_hop=1.0, availability_j_after_first_hop=1.0)
        self.assertAlmostEqual(self._rate(table), 0.5, delta=0.08)
        self.assertAlmostEqual(self._rate(table, relayed=True), 0.5, delta=0.08)
        listing = self._mesh(
            link_availability={(0, 1): 0.5},
            link_availability_source={(0, 1): "listing"},
            availability_k_first_hop=2.0, availability_k_after_first_hop=2.0,
            availability_h_first_hop=1.0, availability_j_after_first_hop=1.0)
        self.assertAlmostEqual(self._rate(listing), 0.25, delta=0.08)
        self.assertAlmostEqual(self._rate(listing, relayed=True), 0.25, delta=0.08)

    def test_h_and_j_zero_match_the_old_no_draw_scope(self):
        mesh = self._mesh(
            link_availability={(0, 1): 0.0},
            link_availability_source={(0, 1): "table"},
            availability_k_first_hop=0.0, availability_k_after_first_hop=0.0,
            availability_h_first_hop=0.0, availability_j_after_first_hop=0.0)
        self.assertEqual(self._run(mesh), [1])
        self.assertEqual(self._run(mesh, relayed=True), [1])
        self.assertEqual(mesh.stats["lost_to_availability"], 0)

    def test_each_scope_moves_only_its_own_hop(self):
        first_off = self._mesh(
            link_availability={(0, 1): 0.0},
            link_availability_source={(0, 1): "table"},
            availability_k_first_hop=0.0, availability_k_after_first_hop=0.0,
            availability_h_first_hop=0.0, availability_j_after_first_hop=1.0)
        self.assertEqual(self._run(first_off), [1])
        self.assertEqual(self._run(first_off, relayed=True), [])
        later_off = self._mesh(
            link_availability={(0, 1): 0.0},
            link_availability_source={(0, 1): "table"},
            availability_k_first_hop=0.0, availability_k_after_first_hop=0.0,
            availability_h_first_hop=1.0, availability_j_after_first_hop=0.0)
        self.assertEqual(self._run(later_off), [])
        self.assertEqual(self._run(later_off, relayed=True), [1])

    def test_h_and_j_do_not_touch_a_non_table_link(self):
        mesh = self._mesh(
            link_availability={(0, 1): 0.0},
            link_availability_source={(0, 1): "listing"},
            availability_k_first_hop=1.0, availability_k_after_first_hop=1.0,
            availability_h_first_hop=0.0, availability_j_after_first_hop=0.0)
        self.assertEqual(self._run(mesh), [])
        self.assertEqual(self._run(mesh, relayed=True), [])
        self.assertEqual(mesh.stats["lost_to_availability"], 2)

    def test_the_gate_is_continuous_as_h_goes_to_zero(self):
        mesh = self._mesh(
            link_availability={(0, 1): 0.5},
            link_availability_source={(0, 1): "table"},
            availability_k_first_hop=0.0, availability_k_after_first_hop=0.0,
            availability_h_first_hop=0.01, availability_j_after_first_hop=0.01)
        self.assertAlmostEqual(mesh._availability_probability(0, 1, 0), 0.5 ** 0.01, places=6)
        self.assertAlmostEqual(mesh._availability_probability(0, 1, 1), 0.5 ** 0.01, places=6)
        mesh = self._mesh(
            link_availability={(0, 1): 0.5},
            link_availability_source={(0, 1): "table"},
            availability_k_first_hop=0.0, availability_k_after_first_hop=0.0,
            availability_h_first_hop=0.0, availability_j_after_first_hop=0.0)
        self.assertEqual(mesh._availability_probability(0, 1, 0), 1.0)
        self.assertEqual(mesh._availability_probability(0, 1, 1), 1.0)


class UniformSources(unittest.TestCase):
    """Every source is gated at the hop's K, and H and J multiply that K."""

    def _mesh(self, **kwargs):
        conf = M.make_config(preset="MEDIUM_FAST", region="US")
        return M.build(
            conf, 2, 2000.0, random.Random(1), min_dist=10.0,
            fixed_links={(0, 1): 20.0, (1, 0): 20.0}, **kwargs
        )

    def _source(self, source, **kwargs):
        return self._mesh(
            link_availability={(0, 1): 0.25},
            link_availability_source={(0, 1): source}, **kwargs)

    def test_the_flag_is_off_by_default(self):
        mesh = self._source("table", availability_k=2.0)
        self.assertFalse(mesh.availability_uniform_sources)
        self.assertAlmostEqual(mesh._availability_probability(0, 1, 0), 0.25, places=6)
        mesh = self._source("listing", availability_k=2.0)
        self.assertAlmostEqual(mesh._availability_probability(0, 1, 0), 0.0625, places=6)

    def test_uniform_k_gates_the_table_link(self):
        mesh = self._source("table", availability_k=2.0,
                            availability_uniform_sources=True)
        self.assertAlmostEqual(mesh._availability_probability(0, 1, 0), 0.0625, places=6)
        self.assertAlmostEqual(mesh._availability_probability(0, 1, 1), 0.0625, places=6)

    def test_uniform_k_one_is_raw_availability_on_every_source(self):
        for source in ("table", "table-imputed", "listing", "synthesised-forward"):
            mesh = self._source(source, availability_k=1.0,
                                availability_uniform_sources=True)
            self.assertAlmostEqual(mesh._availability_probability(0, 1, 0), 0.25, places=6)
            self.assertAlmostEqual(mesh._availability_probability(0, 1, 1), 0.25, places=6)

    def test_h_and_j_multiply_the_hop_k(self):
        mesh = self._source("listing", availability_k=0.5,
                            availability_uniform_sources=True,
                            availability_h_first_hop=2.0,
                            availability_j_after_first_hop=1.0)
        self.assertAlmostEqual(mesh._availability_probability(0, 1, 0), 0.25, places=6)
        self.assertAlmostEqual(mesh._availability_probability(0, 1, 1), 0.5, places=6)

    def test_no_k_means_the_hop_exponent_is_one(self):
        mesh = self._source("table", availability_uniform_sources=True,
                            availability_h_first_hop=2.0)
        self.assertAlmostEqual(mesh._availability_probability(0, 1, 0), 0.0625, places=6)
        self.assertAlmostEqual(mesh._availability_probability(0, 1, 1), 0.25, places=6)

    def test_uniform_k_zero_takes_no_draw_on_every_source(self):
        for source in ("table", "table-imputed", "listing"):
            mesh = self._source(source, availability_k=0.0,
                                availability_uniform_sources=True)
            self.assertEqual(mesh._availability_probability(0, 1, 0), 1.0)
            self.assertEqual(mesh._availability_probability(0, 1, 1), 1.0)

    def test_channel_b_stays_raw_under_uniform_sources(self):
        mesh = self._source("table", availability_k=2.0,
                            availability_uniform_sources=True)
        self.assertAlmostEqual(
            mesh._availability_probability(0, 1, 0, single_k=1.0), 0.25, places=6)

    def test_without_the_flag_the_exemption_returns(self):
        mesh = self._source("table", availability_k=2.0,
                            availability_uniform_sources=False)
        self.assertAlmostEqual(mesh._availability_probability(0, 1, 0), 0.25, places=6)


class AvailabilityScale(unittest.TestCase):
    """m multiplies the gate probability on every gated link, saturating at 1."""

    def _mesh(self, **kwargs):
        conf = M.make_config(preset="MEDIUM_FAST", region="US")
        return M.build(
            conf, 2, 2000.0, random.Random(1), min_dist=10.0,
            fixed_links={(0, 1): 20.0, (1, 0): 20.0}, **kwargs
        )

    def test_the_default_is_one_and_unchanged(self):
        mesh = self._mesh(link_availability={(0, 1): 0.25}, availability_k=1.0)
        self.assertEqual(mesh.availability_scale, 1.0)
        self.assertAlmostEqual(mesh._availability_probability(0, 1, 0), 0.25, places=6)

    def test_scale_multiplies_and_saturates(self):
        mesh = self._mesh(link_availability={(0, 1): 0.4}, availability_k=1.0,
                          availability_scale=2.0)
        self.assertAlmostEqual(mesh._availability_probability(0, 1, 0), 0.8, places=6)
        mesh = self._mesh(link_availability={(0, 1): 0.4}, availability_k=1.0,
                          availability_scale=3.0)
        self.assertEqual(mesh._availability_probability(0, 1, 0), 1.0)

    def test_scale_composes_with_the_exponent(self):
        mesh = self._mesh(link_availability={(0, 1): 0.25}, availability_k=2.0,
                          availability_scale=2.0)
        self.assertAlmostEqual(mesh._availability_probability(0, 1, 0), 0.125, places=6)

    def test_scale_does_not_touch_channel_b(self):
        mesh = self._mesh(link_availability={(0, 1): 0.4}, availability_k=1.0,
                          availability_scale=2.0)
        self.assertAlmostEqual(
            mesh._availability_probability(0, 1, 0, single_k=1.0), 0.4, places=6)


class AvailabilityConstant(unittest.TestCase):
    """The null model: every link with a value uses p, whatever its own value or source."""

    def _mesh(self, **kwargs):
        conf = M.make_config(preset="MEDIUM_FAST", region="US")
        return M.build(
            conf, 2, 2000.0, random.Random(1), min_dist=10.0,
            fixed_links={(0, 1): 20.0, (1, 0): 20.0}, **kwargs
        )

    def test_constant_replaces_the_per_link_value(self):
        for avail in (0.2, 0.9):
            mesh = self._mesh(link_availability={(0, 1): avail},
                              availability_constant=0.3)
            self.assertAlmostEqual(mesh._availability_probability(0, 1, 0), 0.3, places=6)

    def test_constant_applies_to_every_source(self):
        for source in ("table", "table-imputed", "listing", "synthesised-forward"):
            mesh = self._mesh(
                link_availability={(0, 1): 0.2},
                link_availability_source={(0, 1): source},
                availability_constant=0.3)
            self.assertAlmostEqual(mesh._availability_probability(0, 1, 0), 0.3, places=6)

    def test_constant_needs_an_availability(self):
        mesh = self._mesh(link_availability={}, availability_constant=0.3)
        self.assertIsNone(mesh._availability_probability(0, 1, 0))

    def test_constant_does_not_touch_channel_b(self):
        mesh = self._mesh(link_availability={(0, 1): 0.2},
                          availability_constant=0.3)
        self.assertAlmostEqual(
            mesh._availability_probability(0, 1, 0, single_k=1.0), 0.2, places=6)


class ClassScale(unittest.TestCase):
    """A source label's availability is scaled before the exponent."""

    def _mesh(self, source, **kwargs):
        conf = M.make_config(preset="MEDIUM_FAST", region="US")
        return M.build(
            conf, 2, 2000.0, random.Random(1), min_dist=10.0,
            fixed_links={(0, 1): 20.0, (1, 0): 20.0},
            link_availability={(0, 1): 0.25},
            link_availability_source={(0, 1): source}, **kwargs
        )

    def test_class_scale_touches_only_its_class(self):
        table = self._mesh("table", availability_k=1.0,
                           availability_class_scale={"table": 2.0})
        self.assertAlmostEqual(table._availability_probability(0, 1, 0), 0.5, places=6)
        listing = self._mesh("listing", availability_k=1.0,
                             availability_class_scale={"table": 2.0})
        self.assertAlmostEqual(listing._availability_probability(0, 1, 0), 0.25, places=6)

    def test_class_scale_is_applied_before_the_exponent(self):
        mesh = self._mesh("table", availability_k=2.0,
                          availability_uniform_sources=True,
                          availability_class_scale={"table": 2.0})
        self.assertAlmostEqual(mesh._availability_probability(0, 1, 0), 0.25, places=6)

    def test_class_scale_saturates_at_one(self):
        conf = M.make_config(preset="MEDIUM_FAST", region="US")
        mesh = M.build(
            conf, 2, 2000.0, random.Random(1), min_dist=10.0,
            fixed_links={(0, 1): 20.0, (1, 0): 20.0},
            link_availability={(0, 1): 0.9},
            link_availability_source={(0, 1): "table"},
            availability_k=1.0, availability_class_scale={"table": 2.0})
        self.assertEqual(mesh._availability_probability(0, 1, 0), 1.0)


class DefaultBehaviourRegression(unittest.TestCase):
    """Defaults keep the `d3a4894` draw path; the counts were measured on that commit."""

    def _run(self, source):
        conf = M.make_config(preset="MEDIUM_FAST", region="US")
        mesh = M.build(
            conf, 2, 2000.0, random.Random(1), min_dist=10.0,
            fixed_links={(0, 1): 20.0, (1, 0): 20.0},
            link_availability={(0, 1): 0.5},
            link_availability_source={(0, 1): source},
            availability_k=2.0)
        received = []
        mesh._receive = lambda rx, packet, rssi: received.append(rx) or "received"
        for packet_id in range(1, 401):
            mesh._deliver(M.Transmission(
                M.Packet(packet_id, 0, M.BROADCAST, 40), 0, 0.0, 100.0, M.CLIENT))
        return len(received), mesh.stats["lost_to_availability"]

    def test_defaults_reproduce_the_parent_on_a_fixed_seed(self):
        self.assertEqual(self._run("listing"), (96, 304))
        self.assertEqual(self._run("table"), (207, 193))


class AvailabilityValidation(unittest.TestCase):
    """Combinations that silently did nothing, or drew nonsense, are refused."""

    def _build(self, **kwargs):
        conf = M.make_config(preset="MEDIUM_FAST", region="US")
        return M.build(
            conf, 2, 2000.0, random.Random(1), min_dist=10.0,
            fixed_links={(0, 1): 20.0, (1, 0): 20.0}, **kwargs
        )

    def test_per_hop_k_rejects_the_single_k(self):
        with self.assertRaisesRegex(ValueError, "per-hop"):
            self._build(availability_k=1.0, availability_k_first_hop=1.0)
        with self.assertRaisesRegex(ValueError, "per-hop"):
            self._build(availability_k=1.0, availability_k_after_first_hop=1.0)

    def test_per_hop_k_rejects_the_role_exponents(self):
        with self.assertRaisesRegex(ValueError, "per-hop"):
            self._build(availability_k_by_role={"CLIENT": 0.5},
                        availability_k_first_hop=0.5)

    def test_per_hop_k_rejects_the_two_hop_flags(self):
        with self.assertRaisesRegex(ValueError, "per-hop"):
            self._build(availability_first_hop_only=True,
                        availability_k_first_hop=0.5)
        with self.assertRaisesRegex(ValueError, "per-hop"):
            self._build(availability_after_first_hop=True,
                        availability_k_after_first_hop=0.5)

    def test_negative_exponents_are_rejected(self):
        for kwargs in ({"availability_k": -1.0},
                       {"availability_k_by_role": {"CLIENT": -0.5}},
                       {"availability_k_first_hop": -1.0},
                       {"availability_k_after_first_hop": -1.0},
                       {"availability_h_first_hop": -0.5},
                       {"availability_j_after_first_hop": -0.5}):
            with self.assertRaisesRegex(ValueError, "non-negative"):
                self._build(**kwargs)

    def test_the_accepted_combinations_build(self):
        self.assertIsNotNone(self._build())
        self.assertIsNotNone(self._build(availability_k=0.5))
        self.assertIsNotNone(self._build(availability_k_first_hop=0.5,
                                         availability_k_after_first_hop=1.0))
        self.assertIsNotNone(self._build(availability_k_first_hop=0.0,
                                         availability_k_after_first_hop=0.0,
                                         availability_h_first_hop=0.25,
                                         availability_j_after_first_hop=0.5))
        self.assertIsNotNone(self._build(availability_h_first_hop=1.0))

    def test_snr_penalty_rejects_the_new_flags(self):
        for kwargs in ({"availability_uniform_sources": True},
                       {"availability_scale": 2.0, "availability_k": 1.0},
                       {"availability_constant": 0.3},
                       {"availability_class_scale": {"table": 2.0}}):
            with self.assertRaisesRegex(ValueError, "snr-penalty"):
                self._build(availability_model="snr-penalty", snr_jitter=True, **kwargs)

    def test_scale_without_an_exponent_is_refused(self):
        with self.assertRaisesRegex(ValueError, "exponent"):
            self._build(availability_scale=2.0)
        with self.assertRaisesRegex(ValueError, "exponent"):
            self._build(availability_scale=2.0, availability_uniform_sources=True)

    def test_constant_rejects_the_transform_flags(self):
        for kwargs in ({"availability_k": 1.0},
                       {"availability_k_first_hop": 1.0},
                       {"availability_h_first_hop": 1.0},
                       {"availability_uniform_sources": True},
                       {"availability_scale": 2.0, "availability_k": 1.0},
                       {"availability_class_scale": {"table": 2.0}}):
            with self.assertRaisesRegex(ValueError, "constant"):
                self._build(availability_constant=0.3, **kwargs)

    def test_constant_outside_the_unit_interval_is_refused(self):
        for value in (-0.1, 1.1):
            with self.assertRaisesRegex(ValueError, "constant"):
                self._build(availability_constant=value)

    def test_negative_scale_and_class_scale_are_refused(self):
        with self.assertRaisesRegex(ValueError, "non-negative"):
            self._build(availability_k=1.0, availability_scale=-1.0)
        with self.assertRaisesRegex(ValueError, "non-negative"):
            self._build(availability_k=1.0,
                        availability_class_scale={"table": -0.5})

    def test_the_new_combinations_build(self):
        self.assertIsNotNone(self._build(availability_uniform_sources=True,
                                         availability_k=1.0))
        self.assertIsNotNone(self._build(
            availability_uniform_sources=True,
            availability_k_first_hop=0.5, availability_k_after_first_hop=1.0,
            availability_h_first_hop=2.0, availability_j_after_first_hop=2.0))
        self.assertIsNotNone(self._build(availability_scale=2.0,
                                         availability_k=1.0))
        self.assertIsNotNone(self._build(availability_scale=2.0,
                                         availability_h_first_hop=1.0))
        self.assertIsNotNone(self._build(availability_class_scale={"table": 2.0},
                                         availability_k=1.0))
        self.assertIsNotNone(self._build(availability_constant=0.3))


class ChannelBRawAvailability(unittest.TestCase):
    """Channel B draws at the raw fitted probability whatever the per-hop K says."""

    def _mesh(self, **kwargs):
        conf = M.make_config(preset="MEDIUM_FAST", region="US")
        return M.build(
            conf, 2, 2000.0, random.Random(1), min_dist=10.0,
            fixed_links={(0, 1): 20.0, (1, 0): 20.0}, **kwargs
        )

    def test_the_probability_ignores_the_per_hop_k(self):
        mesh = self._mesh(
            link_availability={(0, 1): 0.5},
            link_availability_source={(0, 1): "table"},
            availability_k_first_hop=0.0, availability_k_after_first_hop=0.0,
            availability_h_first_hop=0.0, availability_j_after_first_hop=0.0)
        self.assertAlmostEqual(
            mesh._availability_probability(0, 1, 0, single_k=1.0), 0.5, places=6)
        self.assertAlmostEqual(
            mesh._availability_probability(0, 1, 1, single_k=1.0), 0.5, places=6)

    def test_a_per_hop_k0_does_not_ungate_channel_b(self):
        mesh = self._mesh(
            link_availability={(0, 1): 0.5},
            link_availability_source={(0, 1): "listing"},
            availability_k_first_hop=0.0, availability_k_after_first_hop=0.0)
        mesh.enable_second_channel("SHORT_FAST", [0])
        mesh.dual_radio.add(1)
        hits = 0
        for packet_id in range(1, 401):
            received = []
            mesh._receive = lambda rx, packet, rssi: received.append(rx) or "received"
            tx = M.Transmission(M.Packet(packet_id, 0, M.BROADCAST, 40), 0, 0.0,
                                100.0, M.CLIENT, channel=1, preset=mesh.b_preset)
            mesh._deliver(tx)
            hits += 1 if received == [1] else 0
        self.assertAlmostEqual(hits / 400, 0.5, delta=0.08)


class TablePresenceMachinery(unittest.TestCase):
    """k = 1 on a table-sourced link must reproduce the target's own per-opportunity rate."""

    @staticmethod
    def _default_decode(snr):
        import math

        from lib.phy import required_snr_db

        conf = M.make_config(preset="MEDIUM_FAST", region="US")
        p50 = required_snr_db(9) + conf.PHY_LOSS_P50_OFFSET_DB_BY_CR[5]
        x = (snr - p50) / conf.PHY_LOSS_SNR_TRANSITION_DB
        p = 1.0 / (1.0 + math.exp(-x))
        return min(conf.PHY_LOSS_MAX_SUCCESS_PROB,
                   max(conf.PHY_LOSS_MIN_SUCCESS_PROB, p))

    def test_a_table_link_delivers_its_target_rate_at_k1(self):
        # Bin centre, the target's own per-opportunity rate. The -14 bin is left out: its links
        # sit below the SF9 sensitivity cliff (-12.5 dB SNR), which no presence draw can lift.
        bins = ((-9.5, 0.0432), (-6.5, 0.1526), (-3.5, 0.2273),
                (-0.5, 0.1882), (2.5, 0.1852), (5.5, 0.2899), (10.75, 0.8797))
        for snr, target in bins:
            conf = M.make_config(preset="MEDIUM_FAST", region="US")
            avail = min(1.0, target / self._default_decode(snr))
            mesh = M.build(
                conf, 2, 2000.0, random.Random(3), min_dist=10.0,
                fixed_links={(0, 1): snr, (1, 0): snr},
                link_availability={(0, 1): avail}, availability_k=1.0,
            )
            mesh._receive = lambda rx, packet, rssi: "received"
            trials = 500
            for packet_id in range(1, trials + 1):
                tx = M.Transmission(
                    M.Packet(packet_id, 0, M.BROADCAST, 40), 0, 0.0, 100.0, M.CLIENT)
                mesh._deliver(tx)
            rate = mesh.stats["receptions"] / trials
            self.assertAlmostEqual(rate, target, delta=0.045, msg=f"snr {snr}")


class BackgroundBusy(unittest.TestCase):
    def test_background_time_is_added_to_the_reported_utilisation(self):
        node = M.Node(0, 0.0, 0.0)
        node.log_airtime(0.0, 6000.0)  # 6 s of the 60 s ring is 10 %
        self.assertAlmostEqual(node.channel_utilization_percent(0.0), 10.0, places=3)
        node.background_busy_percent = 6.3
        self.assertAlmostEqual(node.channel_utilization_percent(0.0), 16.3, places=3)

    def test_zero_background_leaves_the_mesh_unchanged(self):
        conf = M.make_config(preset="MEDIUM_FAST", region="US")
        mesh = M.build(conf, 2, 2000.0, random.Random(4), min_dist=10.0)
        self.assertEqual(mesh.nodes[0].background_busy_percent, 0.0)


class SecondChannel(unittest.TestCase):
    def _mesh(self, snr=20.0):
        conf = M.make_config(preset="MEDIUM_FAST", region="US")
        return M.build(conf, 2, 2000.0, random.Random(5), min_dist=10.0,
                       fixed_links={(0, 1): snr, (1, 0): snr})

    def test_off_by_default(self):
        mesh = self._mesh()
        self.assertIsNone(mesh.b_neighbours)
        self.assertIsNone(mesh.nodes[0].channel_b)

    def test_a_b_frame_charges_b_busy_and_decodes(self):
        mesh = self._mesh()
        mesh.enable_second_channel("SHORT_FAST", [0, 1])
        received = []
        mesh._receive = lambda rx, packet, rssi: received.append(rx) or "received"
        tx = M.Transmission(M.Packet(1, 0, M.BROADCAST, 40), 0, 0.0, 100.0,
                            M.CLIENT, channel=1, preset=mesh.b_preset)
        mesh._deliver(tx)
        self.assertEqual(received, [1])
        self.assertGreater(mesh.nodes[1].channel_b.channel_utilization_percent(100.0), 0.0)
        self.assertEqual(mesh.nodes[1].channel_utilization_percent(100.0), 0.0)

    def test_b_airtime_is_charged_to_b_and_uses_the_b_preset(self):
        mesh = self._mesh()
        mesh.enable_second_channel("SHORT_FAST", [0])
        packet = mesh.originate(0, 1, 40, channel=1, preset=mesh.b_preset)
        self.assertEqual(packet.channel, 1)
        self.assertEqual(mesh.tx_airtime_ms_by_node[0], 0.0)
        mesh.run(mesh.now + 1000.0)
        self.assertGreater(mesh.b_tx_airtime_ms_by_node[0], 0.0)
        self.assertEqual(mesh.tx_airtime_ms_by_node[0], 0.0)
        self.assertEqual(mesh.nodes[0].channel_utilization_percent(mesh.now), 0.0)

    def test_short_turbo_airtime_is_less_than_short_fast(self):
        mesh = self._mesh()
        mesh.enable_second_channel("SHORT_FAST", [0])
        fast = mesh.airtime_ms_b(40)
        mesh.enable_second_channel("SHORT_TURBO", [0])
        turbo = mesh.airtime_ms_b(40)
        self.assertLess(turbo, fast)

    def test_a_queued_a_packet_is_not_sent_while_away(self):
        mesh = self._mesh()
        mesh.enable_second_channel("SHORT_FAST", [0])
        mesh.away_on_a(0, mesh.now + 500.0)
        packet = mesh.originate(0, 1, 40)
        mesh._service_queue(0)
        self.assertEqual(mesh.transmissions, [])
        self.assertTrue(mesh.nodes[0].queue)

    def test_a_weak_link_does_not_exist_on_b(self):
        mesh = self._mesh(snr=-20.0)
        mesh.enable_second_channel("SHORT_FAST", [0])
        self.assertEqual(mesh.b_neighbours[0], [])

    def test_a_designed_back_channel_builds_archive_links(self):
        conf = M.make_config(preset="MEDIUM_FAST", region="US")
        mesh = M.build(conf, 4, 5000.0, random.Random(6), min_dist=10.0,
                       fixed_links={(0, 1): 20.0, (1, 0): 20.0,
                                    (2, 3): 20.0, (3, 2): 20.0})
        mesh.enable_second_channel("SHORT_FAST", [0, 2], back_channel="designed")
        self.assertIsInstance(mesh.b_neighbours[0], list)
        self.assertIn(1, mesh.b_neighbours[0])

    def test_away_client_misses_a_unless_it_has_a_second_radio(self):
        mesh = self._mesh()
        mesh.enable_second_channel("SHORT_FAST", [0])
        received = []
        mesh._receive = lambda rx, packet, rssi: received.append(rx) or "received"
        mesh.away_on_a(1, 200.0)
        tx = M.Transmission(M.Packet(1, 0, M.BROADCAST, 40), 0, 0.0, 100.0, M.CLIENT)
        mesh._deliver(tx)
        self.assertEqual(received, [])
        mesh.dual_radio.add(1)
        mesh._deliver(tx)
        self.assertEqual(received, [1])

    def test_a_dual_radio_client_hears_b_without_a_session(self):
        mesh = self._mesh()
        mesh.enable_second_channel("SHORT_FAST", [0])
        mesh.dual_radio.add(1)
        received = []
        mesh._receive = lambda rx, packet, rssi: received.append(rx) or "received"
        tx = M.Transmission(M.Packet(1, 0, M.BROADCAST, 40), 0, 0.0, 100.0,
                            M.CLIENT, channel=1, preset=mesh.b_preset)
        mesh._deliver(tx)
        self.assertEqual(received, [1])

    def test_return_to_a_bills_only_the_time_spent_away(self):
        mesh = self._mesh()
        mesh.enable_second_channel("SHORT_FAST", [0])
        mesh.away_on_a(1, 10_000.0)
        self.assertAlmostEqual(mesh.away_ms[1], 10_000.0)
        mesh.now = 4_000.0
        mesh.return_to_a(1)
        self.assertAlmostEqual(mesh.away_ms[1], 4_000.0)
        self.assertLessEqual(mesh.away_from_a[1], mesh.now)


class ChannelBClientSessions(unittest.TestCase):
    def _world(self, path):
        nodes = [
            {"index": i, "x": float(i * 1000), "y": 0.0,
             "role": "ROUTER" if i == 0 else "CLIENT",
             "archive": i == 0, "observer": True, "holdout": False,
             "height_m": 10.0 if i == 0 else 1.5}
            for i in range(3)
        ]
        links = [
            {"a": a, "b": b, "snr": 18.0, "measured": False}
            for a in range(3) for b in range(3) if a != b
        ]
        path.write_text(json.dumps(
            {"schema": "sfpp-topology-v2", "nodes": nodes, "links": links}
        ), encoding="utf-8")

    def _campaign(self, path, *flags):
        from . import bench

        return bench._campaign(
            "enum", "SHORT_FAST", 0.02, 1, 60,
            topology_file=str(path),
            extra=[
                "--mvp",
                "--traffic-profile", "neutral",
                "--second-channel-preset", "SHORT_FAST",
                "--back-channel", "designed",
                *flags,
            ],
        )

    def test_a_gap_advert_starts_a_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "w.json"
            self._world(path)
            c = self._campaign(
                path, "--second-channel-client-sessions",
                "--second-channel-session-interval-min", "30",
            )
            try:
                self.assertIn(0, c.mesh.archive_indexes)
                self.assertEqual(c.b_sessions, {})
                c._maybe_gap_session(1, {
                    "whole_window": True, "t0": 0, "t1": 3600,
                    "count": 5, "src": 0,
                })
                self.assertIn(1, c.b_sessions)
                self.assertEqual(c.b_sessions[1]["reason"], "gap")
                self.assertGreater(c.mesh.away_from_a.get(1, 0.0), c.mesh.now)
            finally:
                c.close()

    def test_the_session_ends_on_completion(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "w.json"
            self._world(path)
            c = self._campaign(
                path, "--second-channel-client-sessions",
                "--second-channel-session-interval-min", "30",
            )
            try:
                self.assertTrue(c._begin_b_session(1, reason="timer"))
                state = c.b_sessions[1]
                self.assertGreater(c.mesh.away_from_a[1], c.mesh.now)
                c._recv_b_session_done(
                    1, {"request_id": state["request_id"], "remaining": 0}
                )
                self.assertNotIn(1, c.b_sessions)
                self.assertLessEqual(c.mesh.away_from_a.get(1, 0.0), c.mesh.now)
            finally:
                c.close()

    def test_the_session_ends_on_the_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "w.json"
            self._world(path)
            c = self._campaign(
                path, "--second-channel-client-sessions",
                "--second-channel-session-interval-min", "30",
                "--second-channel-session-cap-s", "20",
            )
            try:
                self.assertTrue(c._begin_b_session(1, reason="timer"))
                state = c.b_sessions[1]
                c.mesh.now = state["until_ms"]
                c._b_session_cap(1, state)
                self.assertNotIn(1, c.b_sessions)
                self.assertLessEqual(c.mesh.away_from_a.get(1, 0.0), c.mesh.now)
            finally:
                c.close()

    def test_the_session_waits_for_the_items_not_the_reply(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "w.json"
            self._world(path)
            c = self._campaign(
                path, "--second-channel-client-sessions",
                "--second-channel-session-interval-min", "30",
            )
            try:
                self.assertTrue(c._begin_b_session(1, reason="timer"))
                state = c.b_sessions[1]
                c._recv_b_session_done(
                    1, {"request_id": state["request_id"], "served": 3,
                        "remaining": 0},
                )
                self.assertIn(1, c.b_sessions)
                state["received"] = 2
                c._b_session_maybe_end(1)
                self.assertIn(1, c.b_sessions)
                state["received"] = 3
                c._b_session_maybe_end(1)
                self.assertNotIn(1, c.b_sessions)
            finally:
                c.close()

    def test_channel_b_is_not_throttled_by_the_a_pacer(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "w.json"
            self._world(path)
            c = self._campaign(
                path, "--second-channel-client-sessions",
                "--second-channel-session-interval-min", "30",
            )
            try:
                server = c.servers[0]
                server.enum_tx_queues[1] = [{
                    "kind": "sr:item_frame", "payload": {}, "length": 100,
                    "dst": 1, "hop_limit": 1, "direct": False, "priority": 0,
                    "lane": "client",
                }]
                server.enum_queue_order = [1]
                server.pacer.reserve(c.mesh.now)
                self.assertGreater(server.pacer.next_ready(c.mesh.now), c.mesh.now)
                emitted = []
                c._emit_sr = lambda *a, **k: emitted.append(a)
                c._drain_serve_frame(server)
                self.assertEqual([row[1] for row in emitted], ["sr:item_frame"])
            finally:
                c.close()

    def _gap_advert(self, c, node=1, archive=0):
        from .sketchindex import BucketSummary

        held = c.generator._make_object(0, c.mesh.new_packet_id(), 60)
        held.rx_time = 1_000
        missing = c.generator._make_object(0, c.mesh.new_packet_id(), 60)
        missing.rx_time = 2_000
        for obj in (held, missing):
            c.generator.objects[obj.message_hash] = obj
        c.heard_text[node].add(held.message_hash)
        summary = BucketSummary(48)
        for obj in (held, missing):
            summary.add(c._sid(obj.message_hash), c._checksum(obj.message_hash))
        c.b_gap_adverts[(node, archive)] = {
            "whole_window": True, "t0": 0, "t1": 3600, "c": 48,
            "count": 2, "sketch": summary,
        }
        return held, missing

    def test_a_gap_pull_asks_only_for_the_missing_ids(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "w.json"
            self._world(path)
            c = self._campaign(
                path, "--second-channel-client-sessions",
                "--second-channel-gap-pull",
                "--second-channel-session-interval-min", "30",
            )
            try:
                held, missing = self._gap_advert(c)
                self.assertEqual(
                    c._client_gap_ids(1, 0), [c._sid(missing.message_hash)]
                )
                captured = []
                c._sr_send = lambda src, kind, payload, length, **kw: captured.append(
                    (kind, payload)
                )
                self.assertTrue(c._begin_b_session(1))
                self.assertEqual(captured[0][0], "sr:item_request")
                self.assertEqual(
                    captured[0][1]["ids"], [c._sid(missing.message_hash)]
                )
                self.assertEqual(c.b_gap_sessions, 1)
            finally:
                c.close()

    def test_without_the_flag_the_session_asks_for_the_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "w.json"
            self._world(path)
            c = self._campaign(
                path, "--second-channel-client-sessions",
                "--second-channel-session-interval-min", "30",
            )
            try:
                self._gap_advert(c)
                self.assertIsNone(c._client_gap_ids(1, 0))
                captured = []
                c._sr_send = lambda src, kind, payload, length, **kw: captured.append(
                    (kind, payload)
                )
                self.assertTrue(c._begin_b_session(1))
                self.assertEqual(captured[0][0], "sr:client_request")
                self.assertEqual(c.b_gap_sessions, 0)
            finally:
                c.close()

    def test_a_not_held_reply_ends_a_gap_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "w.json"
            self._world(path)
            c = self._campaign(
                path, "--second-channel-client-sessions",
                "--second-channel-gap-pull",
                "--second-channel-session-interval-min", "30",
            )
            try:
                held, missing = self._gap_advert(c)
                self.assertTrue(c._begin_b_session(1))
                state = c.b_sessions[1]
                self.assertEqual(state["expected"], 1)
                c._recv_b_session_not_held(
                    1, {"ids": [c._sid(missing.message_hash)]}
                )
                self.assertNotIn(1, c.b_sessions)
            finally:
                c.close()

    def test_off_by_default_leaves_the_a_path_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "w.json"
            self._world(path)
            c = self._campaign(path)
            try:
                self.assertFalse(c.second_channel_client_sessions)
                self.assertEqual(c.b_sessions, {})
                self.assertIsNone(c.mesh.away_missed)
                c._maybe_gap_session(1, {
                    "whole_window": True, "t0": 0, "t1": 3600, "count": 5,
                })
                self.assertEqual(c.b_sessions, {})
            finally:
                c.close()


class ArchiveSelection(unittest.TestCase):
    def _world(self, path):
        nodes = [
            {"index": 0, "x": 0.0, "y": 0.0, "role": "ROUTER", "archive": True,
             "observer": True, "holdout": False, "height_m": 10.0},
            {"index": 1, "x": 1000.0, "y": 0.0, "role": "CLIENT", "archive": False,
             "observer": True, "holdout": False, "height_m": 1.5},
        ] + [
            {"index": i, "x": float(i * 1000), "y": 1000.0, "role": "CLIENT",
             "archive": False, "observer": True, "holdout": False, "height_m": 1.5}
            for i in range(2, 6)
        ]
        links = [{"a": 0, "b": i, "snr": 18.0, "measured": False} for i in range(1, 6)]
        for a in range(2, 6):
            for b in range(a + 1, 6):
                links.append({"a": a, "b": b, "snr": 18.0, "measured": False})
        path.write_text(json.dumps(
            {"schema": "sfpp-topology-v2", "nodes": nodes, "links": links}
        ), encoding="utf-8")

    def _campaign(self, path, *flags):
        from . import bench

        return bench._campaign(
            "enum", "MEDIUM_FAST", 0.02, 1, 3600,
            topology_file=str(path),
            extra=["--mvp", "--traffic-profile", "neutral", *flags],
        )

    def test_archive_order_takes_a_prefix(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "w.json"
            self._world(path)
            c = self._campaign(path, "--archive-order", "0,1", "--servers", "1")
            try:
                self.assertEqual(sorted(c.servers), [0])
            finally:
                c.close()

    def test_fringe_selection_adds_one_per_cluster(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "w.json"
            self._world(path)
            c = self._campaign(
                path, "--archive-selection", "fringe-bottom-fifth"
            )
            try:
                self.assertGreater(len(c.servers), 1)
                self.assertIn(1, c.servers)
            finally:
                c.close()


class SenseOnly(unittest.TestCase):
    def test_a_sense_pair_charges_busy_time_and_never_decodes(self):
        conf = M.make_config(preset="MEDIUM_FAST", region="US")
        mesh = M.build(
            conf, 3, 3000.0, random.Random(2), min_dist=10.0,
            fixed_links={(0, 1): 20.0, (1, 0): 20.0},
            sense=[(0, 2, -115.0), (2, 0, -115.0)],
        )
        self.assertEqual(mesh.neighbours[0], [1])
        self.assertEqual(mesh.sense_audience[0], [2])
        mesh._cad_floor_at = lambda node, start, end: -120.0
        mesh._sensitivity_at = lambda node, start, end: -120.0
        mesh._survives_capture = lambda *args, **kwargs: True
        received = []
        mesh._receive = lambda rx, packet, rssi: received.append(rx) or "received"
        tx = M.Transmission(M.Packet(1, 0, M.BROADCAST, 40), 0, 0.0, 100.0, M.CLIENT)
        mesh._deliver(tx)
        self.assertEqual(received, [1])
        self.assertNotIn(2, received)
        self.assertGreater(mesh.nodes[2].sense_until, 0.0)


class ObserverMetrics(unittest.TestCase):
    def test_metrics_of_carries_the_observer_block(self):
        result = {
            "by_class": {
                "position": {
                    "archive_heard_share": 0.5,
                    "observer_training_heard_share": 0.7,
                    "observer_holdout_heard_share": 0.4,
                    "observer_conditioned_packets": 10,
                    "observer_receivers_per_packet": {"mean": 13.5},
                    "observer_snr": {"median": 1.5},
                    "observer_training_share_dist": {"median": 0.9, "min": 0.7},
                    "observer_direct_success_by_snr": {"-8": {"opportunities": 4,
                                                              "successes": 2}},
                    "observer_direct_success_by_snr_table": {"-8": {"opportunities": 2,
                                                                    "successes": 1}},
                }
            }
        }
        out = campaign_runner.metrics_of(result)
        self.assertEqual(out["observer_heard_share_training"], 0.7)
        self.assertEqual(out["observer_heard_share_holdout"], 0.4)
        self.assertEqual(out["observer_receivers_per_packet"], 13.5)
        self.assertEqual(out["observer_share_p50"], 0.9)
        self.assertEqual(out["observer_share_min"], 0.7)
        self.assertIn("observer_direct_success_by_snr", out)
        self.assertIn("observer_direct_success_by_snr_table", out)

    def test_metrics_of_reports_every_class(self):
        result = {"by_class": {
            "position": {"observer_training_heard_share": 0.8,
                         "observer_conditioned_packets": 10,
                         "observer_receivers_per_packet": {"mean": 12.0},
                         "observer_snr": {"median": 1.0}},
            "telemetry": {"observer_training_heard_share": 0.9,
                          "observer_conditioned_packets": 100,
                          "observer_receivers_per_packet": {"mean": 11.0},
                          "observer_snr": {"median": 0.5}},
        }}
        out = campaign_runner.metrics_of(result)
        self.assertEqual(out["observer_telemetry_heard_share_training"], 0.9)
        self.assertEqual(out["observer_telemetry_receivers_per_packet"], 11.0)
        self.assertEqual(out["observer_position_heard_share_training"], 0.8)

    def test_collate_knows_the_observer_fields(self):
        self.assertIn("observer_heard_share_training", collate.METRICS)
        self.assertIn("observer_direct_success_by_snr", collate.METRICS)
        self.assertIn("observer_direct_success_by_snr_table", collate.METRICS)
        self.assertIn("observer_telemetry_heard_share_training", collate.METRICS)
        self.assertIn("observer_nodeinfo_direct_success_by_snr", collate.METRICS)
        from . import results_view
        self.assertIn("observer_direct_success_by_snr_table", results_view.ALWAYS_METRICS)


class ChannelBSessionMetrics(unittest.TestCase):
    def test_metrics_of_carries_the_client_session_block(self):
        result = {"second_channel": {
            "client_sessions": {
                "count": 12, "per_client_hour": 1.5, "away_missed_packets": 40,
            },
            "client_session_tau90_s": 12.5,
        }}
        out = campaign_runner.metrics_of(result)
        self.assertEqual(out["channel_b_client_sessions"], 12)
        self.assertEqual(out["channel_b_client_sessions_per_client_hour"], 1.5)
        self.assertEqual(out["channel_b_away_missed_packets"], 40)
        self.assertEqual(out["channel_b_client_session_tau90_s"], 12.5)

    def test_collate_and_results_view_know_the_client_session_fields(self):
        from . import results_view

        for name in (
            "channel_b_client_sessions",
            "channel_b_client_sessions_per_client_hour",
            "channel_b_away_missed_packets",
            "channel_b_client_session_tau90_s",
        ):
            self.assertIn(name, collate.METRICS)
            self.assertIn(name, results_view.ALWAYS_METRICS)


class ObserverCensus(unittest.TestCase):
    def _dummy(self):
        return SimpleNamespace(
            warmup_ms=0.0,
            generator=SimpleNamespace(warmup_ids=set(), dm_sent={}),
            heard_by_class={}, observer_by_class={},
            _target_observers={1}, _holdout_observers=set(),
            uptime_mask=None, uptime_window=None,
            bin_ms=0.0, received_bins={}, hop_stats={},
            mesh=SimpleNamespace(now=0.0, hop_limit_for=lambda index: 3,
                                 fixed_links={(0, 1): 5.0}),
            _archive_indexes=lambda: set(),
        )

    def test_a_direct_copy_after_a_relayed_first_is_counted(self):
        dummy = self._dummy()
        node = SimpleNamespace(index=1)
        relayed = M.Packet(1, 0, M.BROADCAST, 40)
        relayed.kind = "position"
        relayed.hop_start, relayed.hop_limit = 1, 0
        direct = M.Packet(1, 0, M.BROADCAST, 40)
        direct.kind = "position"
        direct.hop_start, direct.hop_limit = 0, 0
        campaign.Campaign._note_class_reception(dummy, node, relayed, snr=5.0)
        campaign.Campaign._note_class_reception(dummy, node, direct, snr=5.0)
        entry = dummy.observer_by_class["position"][1]
        self.assertEqual(entry["nodes"], 1)
        self.assertEqual(entry["direct"], {1})

    def test_a_directed_copy_is_counted_for_the_observer_histogram(self):
        dummy = self._dummy()
        node = SimpleNamespace(index=1)
        directed = M.Packet(2, 0, 4, 50, destination=7)
        directed.kind = "nodeinfo_reply"
        campaign.Campaign._note_class_reception(dummy, node, directed, snr=5.0)
        self.assertIn("nodeinfo_reply", dummy.observer_by_class)
        self.assertEqual(dummy.observer_by_class["nodeinfo_reply"][2]["nodes"], 1)

    def test_class_report_histograms_observer_receivers_including_none(self):
        dummy = SimpleNamespace(
            generator=SimpleNamespace(originated={"position": 4}),
            heard_by_class={},
            observer_by_class={"position": {
                1: {"nodes": 2, "observers": {1}, "hops": [], "snr": [],
                    "direct": {1}, "sender": 0, "at_hop": {}, "sim_t": 0.0},
                2: {"nodes": 0, "observers": set(), "hops": [], "snr": [],
                    "direct": set(), "sender": 0, "at_hop": {}, "sim_t": 0.0},
                3: {"nodes": 2, "observers": {1, 2}, "hops": [], "snr": [],
                    "direct": set(), "sender": 0, "at_hop": {}, "sim_t": 0.0}}},
            opts=SimpleNamespace(nodes=10),
            mesh=SimpleNamespace(airtime_by_kind={}, stats={"airtime_ms": 0.0},
                                 fixed_links={}),
            scenario=SimpleNamespace(),
            archived_kinds=set(),
            archive_by_class={},
            _target_observers={1, 2},
            _holdout_observers=set(),
            observer_mask=None,
            _observer_direct_bins=lambda *args, **kwargs: {},
            _dist=campaign.Campaign._dist,
        )
        report = campaign.Campaign._class_report(dummy)
        self.assertEqual(
            report["position"]["observer_receivers_per_packet_histogram"],
            {"0": 1, "2": 2})

    def test_direct_bins_use_the_link_snr_and_any_direct_copy(self):
        observed = {1: {"sender": 0, "direct": {1}}}
        bins = campaign.Campaign._observer_direct_bins(
            observed, {1, 2}, {(0, 1): 5.0, (0, 2): 5.0})
        self.assertEqual(bins["4"]["opportunities"], 2)
        self.assertEqual(bins["4"]["successes"], 1)
        self.assertEqual(bins["4"]["rate"], 0.5)

    def test_direct_bins_can_keep_only_table_sourced_links(self):
        observed = {1: {"sender": 0, "direct": {1}}}
        sources = {(0, 1): "table", (0, 2): "listing"}
        bins = campaign.Campaign._observer_direct_bins(
            observed, {1, 2}, {(0, 1): 5.0, (0, 2): 5.0}, sources,
            only_source="table")
        self.assertEqual(bins["4"]["opportunities"], 1)
        self.assertEqual(bins["4"]["successes"], 1)


class TextHistory(unittest.TestCase):
    def test_bottom_fifth_and_far_group_completeness(self):
        texts = {"a", "b", "c", "d"}
        heard = [
            {"a", "b", "c", "d"},  # 1.0, nearest
            {"a", "b", "c"},       # 0.75
            {"a", "b"},            # 0.5
            {"a"},                 # 0.25
            set(),                 # 0.0, farthest
        ]
        xy = [(0.0, 0.0), (10.0, 0.0), (20.0, 0.0), (30.0, 0.0), (40.0, 0.0)]
        out = campaign.Campaign._text_history_groups(
            heard, texts, xy, [(0.0, 0.0)])
        self.assertEqual(out["nodes"], 5)
        self.assertAlmostEqual(out["p50"], 0.5, places=3)
        self.assertAlmostEqual(out["bottom_fifth_mean"], 0.0, places=3)
        self.assertAlmostEqual(out["far_fifth_mean"], 0.0, places=3)
        out = campaign.Campaign._text_history_groups(
            heard, texts, xy, [(0.0, 0.0)],
            degrees=[4, 3, 2, 1, 0], presence=[0.5] * 5,
            archive_hops=[1, 2, 3, 4, 5], ring=[False, False, False, False, True])
        self.assertAlmostEqual(out["bottom_fifth"]["degree"], 0.0, places=3)
        self.assertAlmostEqual(out["far_fifth"]["archive_hops_p50"], 5.0, places=3)
        self.assertAlmostEqual(out["far_fifth"]["ring_share"], 1.0, places=3)

    def test_metrics_of_carries_the_history_groups(self):
        result = {"text_history": {"nodes": 5, "p50": 0.5,
                                   "bottom_fifth_mean": 0.1,
                                   "far_fifth_mean": 0.2}}
        out = campaign_runner.metrics_of(result)
        self.assertEqual(out["text_history_bottom_fifth"], 0.1)
        self.assertEqual(out["text_history_far_fifth"], 0.2)
        result = {"second_channel": {"node_channel_util_percent": {"median": 1.5,
                                                                   "p90": 2.5},
                                      "tau90_s": 4.5}}
        out = campaign_runner.metrics_of(result)
        self.assertEqual(out["channel_b_util_p50"], 1.5)
        self.assertEqual(out["channel_b_util_p90"], 2.5)
        self.assertEqual(out["channel_b_tau90_s"], 4.5)

    def test_collate_and_results_view_know_the_history_groups(self):
        self.assertIn("text_history_bottom_fifth", collate.METRICS)
        from . import results_view
        self.assertIn("text_history_bottom_fifth", results_view.ALWAYS_METRICS)


class ArchivePlacement(unittest.TestCase):
    def test_greedy_pick_shortens_the_bottom_fifth(self):
        adjacency = {0: [1], 1: [2], 2: [3], 3: [4], 4: []}
        chosen = campaign.Campaign._greedy_pick(
            adjacency, [0, 4], bottom=[3, 4], count=1)
        self.assertEqual(chosen, [4])


class WindowLever(unittest.TestCase):
    def test_the_advert_window_can_be_raised_above_the_firmware_48(self):
        self.assertEqual(campaign.whole_window_capacity("192", 0, 0, 0, maximum=192), 192)
        self.assertEqual(campaign.whole_window_capacity("192", 0, 0, 0), 48)
        self.assertEqual(campaign.whole_window_capacity("96", 0, 0, 0, maximum=96), 96)


class Warmup(unittest.TestCase):
    def test_a_warmup_packet_is_not_counted(self):
        dummy = SimpleNamespace(
            originated={"position": 0},
            originated_by_role={},
            originated_by_sender={},
            bin_ms=0.0,
            warmup_until_ms=1000.0,
            mesh=SimpleNamespace(now=10.0, nodes=[SimpleNamespace(role="CLIENT")]),
            _note_origination=lambda name: None,
        )
        T.Generator._count(dummy, "position", 0)
        self.assertEqual(dummy.originated["position"], 0)
        dummy.mesh.now = 2000.0
        T.Generator._count(dummy, "position", 0)
        self.assertEqual(dummy.originated["position"], 1)


class NameGuard(unittest.TestCase):
    def test_a_hashed_place_token_is_reported(self):
        token = "syntheticplace"
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "w.json"
            path.write_text(json.dumps({"observed": {"builder": "raw"},
                                        "nodes": [{"x": 0.0, "y": 0.0}],
                                        "notes": token}), encoding="utf-8")
            digest = hashlib.sha256(token.encode()).hexdigest()
            problems = WG.problems(tmp, name_digests={digest})
        self.assertTrue(problems)


if __name__ == "__main__":
    unittest.main()


class RoleAvailability(unittest.TestCase):
    def test_client_base_can_be_stepped_apart_from_routers(self):
        from types import SimpleNamespace

        opts = SimpleNamespace(
            availability_k_router=0.0, availability_k_client=0.5,
            availability_k_client_base=1.0, availability_k=None,
        )
        role_k = campaign._availability_k_by_role(opts)
        self.assertEqual(role_k["ROUTER"], 0.0)
        self.assertEqual(role_k["ROUTER_LATE"], 0.0)
        self.assertEqual(role_k["CLIENT_BASE"], 1.0)
        self.assertEqual(role_k["CLIENT"], 0.5)


class ObserverUptime(unittest.TestCase):
    def test_up_at_maps_sim_ms_onto_the_window(self):
        mask = {"5": [[100.0, 200.0]]}
        window = [100.0, 400.0]
        self.assertTrue(REACH.up_at(mask, window, 5, 0))        # epoch 100
        self.assertTrue(REACH.up_at(mask, window, 5, 100_000))  # epoch 200
        self.assertFalse(REACH.up_at(mask, window, 5, 100_001))  # epoch 200.001
        self.assertFalse(REACH.up_at(mask, window, 6, 0))       # not in the mask
        self.assertTrue(REACH.up_at(None, None, 6, 0))          # no mask = every observer


class ReceiverNoise(unittest.TestCase):
    def test_a_raised_receiver_floor_raises_the_threshold(self):
        conf = M.make_config(preset="MEDIUM_FAST", region="US")
        mesh = M.build(
            conf, 2, 2000.0, random.Random(1), min_dist=10.0,
            fixed_links={(0, 1): 20.0, (1, 0): 20.0},
        )
        base = mesh._sensitivity_at(1, 0.0, 100.0)
        mesh.receiver_noise_extra = [0.0, 6.0]
        raised = mesh._sensitivity_at(1, 0.0, 100.0)
        self.assertGreater(raised, base)


class SyntheticPacket(unittest.TestCase):
    """A synthetic emitter is marked on the packet so the run document can separate it."""

    def test_originate_marks_it(self):
        conf = M.make_config(preset="MEDIUM_FAST", region="US")
        mesh = M.build(
            conf, 2, 2000.0, random.Random(1), min_dist=10.0,
            fixed_links={(0, 1): 20.0, (1, 0): 20.0})
        self.assertTrue(mesh.originate(0, 1, 40, synthetic=True).synthetic)
        self.assertFalse(mesh.originate(0, 1, 40).synthetic)
