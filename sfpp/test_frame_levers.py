"""Fixed frame-size levers, length-loss models, replay lengths and the second absence."""

import random
import tempfile
import unittest
from pathlib import Path

from . import bench
from . import campaign as C
from . import mesh as M


class _Object:
    def __init__(self, size):
        self.encrypted_bytes = bytes(range(256))[:size]


def _opts(extra=()):
    return C.build_parser(length_defaults="legacy").parse_args(
        [
            "--protocol",
            "enum",
            "--no-charts",
            "--nodes",
            "3",
            "--hours",
            "0.1",
            "--preset",
            "SHORT_FAST",
            "--traffic-profile",
            "neutral",
        ]
        + list(extra)
    )


class FixedLevers(unittest.TestCase):
    def test_defaults_are_the_shipped_constants(self):
        c = C.Campaign(_opts(), 1)
        try:
            self.assertEqual(c.frame_body_max, C.FRAME_BODY_MAX)
            self.assertIsNone(c.frame_ids_per_listing)
            self.assertIsNone(c.frame_ids_per_request)
            self.assertEqual(c.length_loss_model, "sim")
            self.assertEqual(c.next_text_length(), 60)
            self.assertEqual(c._id_chunks([1, 2, 3]), [[1, 2, 3]])
            self.assertEqual(c.mesh.length_loss_model, "sim")
        finally:
            c.close()

    def test_a_fixed_id_cap_splits_requests(self):
        c = C.Campaign.__new__(C.Campaign)
        c.frame_ids_per_request = 10
        self.assertEqual(
            [len(chunk) for chunk in c._id_chunks(range(25))],
            [10, 10, 5],
        )
        c.frame_ids_per_request = None
        self.assertEqual(c._id_chunks(range(25)), [list(range(25))])

    def test_the_listing_cap_splits_at_the_lever(self):
        c = C.Campaign.__new__(C.Campaign)
        c.frame_ids_per_listing = None
        self.assertEqual(c._listing_chunk_size(), 40)
        c.frame_ids_per_listing = 20
        self.assertEqual(c._listing_chunk_size(), 20)
        c.frame_ids_per_listing = 10
        self.assertEqual(c._listing_chunk_size(), 10)

    def test_a_sixty_byte_body_splits_only_below_sixty_four(self):
        c = C.Campaign.__new__(C.Campaign)
        obj = _Object(60)
        self.assertEqual(len(c._split_object(obj, 168)), 1)
        self.assertEqual(len(c._split_object(obj, 128)), 1)
        self.assertEqual(len(c._split_object(obj, 96)), 1)
        self.assertEqual(len(c._split_object(obj, 64)), 2)


class LossModels(unittest.TestCase):
    def _mesh(self, model):
        conf = M.make_config(preset="NARROW_SLOW", region="EU_N_868")
        mesh = M.build(conf, 3, 1000.0, random.Random(1), min_dist=10.0)
        mesh.length_loss_model = model
        mesh.steep_loss_tau_s = 2.0
        mesh.steep_loss_exponent = 1.0
        return mesh

    def test_none_has_no_length_dependence(self):
        mesh = self._mesh("none")
        cr = mesh.conf.current_preset["cr"]
        short = mesh._length_loss_success(-125.0, 20, cr)
        long = mesh._length_loss_success(-125.0, 233, cr)
        self.assertAlmostEqual(short, long)

    def test_sim_and_steep_fall_with_length(self):
        for model in ("sim", "steep"):
            mesh = self._mesh(model)
            cr = mesh.conf.current_preset["cr"]
            short = mesh._length_loss_success(-125.0, 20, cr)
            long = mesh._length_loss_success(-125.0, 233, cr)
            self.assertGreaterEqual(short, long, model)

    def test_steep_falls_further_than_sim_at_long_airtime(self):
        sim = self._mesh("sim")
        steep = self._mesh("steep")
        cr = sim.conf.current_preset["cr"]
        self.assertLess(
            steep._length_loss_success(-125.0, 233, cr),
            sim._length_loss_success(-125.0, 233, cr),
        )

    def test_a_missing_attribute_keeps_the_shipped_curve(self):
        conf = M.make_config(preset="SHORT_FAST", region="US")
        mesh = M.build(conf, 3, 1000.0, random.Random(1), min_dist=10.0)
        cr = mesh.conf.current_preset["cr"]
        import lib.radio_loss as radio_loss

        self.assertAlmostEqual(
            mesh._length_loss_success(-120.0, 93, cr),
            radio_loss.payload_success_probability(conf, -120.0, cr, 93),
        )


class ReplayLengths(unittest.TestCase):
    def _csv(self, directory):
        path = Path(directory) / "lengths.csv"
        path.write_text(
            "t_s,src_index,dst_index,payload_len\n"
            "0,0,-1,23\n1,0,-1,44\n2,0,-1,102\n3,0,-1,251\n",
            encoding="utf-8",
        )
        return str(path)

    def test_the_stream_is_deterministic_per_seed_and_inside_the_corpus(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self._csv(directory)
            first = C.Campaign(_opts(["--text-lengths-csv", path]), 7)
            second = C.Campaign(_opts(["--text-lengths-csv", path]), 7)
            other = C.Campaign(_opts(["--text-lengths-csv", path]), 8)
            try:
                drawn = [first.next_text_length() for _ in range(20)]
                self.assertEqual(drawn, [second.next_text_length() for _ in range(20)])
                self.assertTrue(set(drawn) <= {23, 44, 102, 251})
                self.assertNotEqual(drawn, [other.next_text_length() for _ in range(20)])
            finally:
                first.close()
                second.close()
                other.close()


class SecondAbsence(unittest.TestCase):
    def test_the_second_absence_is_scheduled_and_measured(self):
        result = bench.scenario_t2(
            arm="enum",
            preset="SHORT_FAST",
            n=2,
            seed=2,
            hours=2.0,
            behind=1,
            preload_buckets=0,
            return_after_h=0.01,
            second_absence_after_h=0.03,
            second_absence_hours=0.01,
            second_n=2,
        )
        self.assertIsNotNone(result["second_returned_s"])
        self.assertEqual(result["second_n"], 2)
        self.assertIn("catchup2_s", result)
        self.assertIsNotNone(result["catchup_worst_s"])


if __name__ == "__main__":
    unittest.main()
