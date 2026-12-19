"""Seed-salted availability draws: same seed reproducible, different seeds differ."""

import random
import unittest

from . import campaign as C
from . import mesh as M


def _mesh(seed, key="seed"):
    conf = M.make_config(preset="MEDIUM_FAST", region="US")
    return M.build(
        conf, 3, 3000.0, random.Random(1), min_dist=10.0,
        fixed_links={(0, 1): 20.0, (1, 0): 20.0},
        link_availability={(0, 1): 0.3, (1, 0): 0.3},
        availability_key=key, availability_seed=seed,
    )


class AvailabilityKey(unittest.TestCase):
    def test_same_seed_is_reproducible(self):
        a = _mesh(7)._availability_draw(0, 1, 2)
        b = _mesh(7)._availability_draw(0, 1, 2)
        self.assertEqual(a, b)
        self.assertEqual(a, M._availability_uniform(0, 1, 2, seed=7))

    def test_different_seeds_differ(self):
        a = _mesh(7)._availability_draw(0, 1, 2)
        b = _mesh(11)._availability_draw(0, 1, 2)
        self.assertNotEqual(a, b)
        self.assertAlmostEqual(a, 0.9547274209506974)
        self.assertAlmostEqual(b, 0.989184485486361)

    def test_default_fixed_key_is_unchanged(self):
        mesh = _mesh(11, key="fixed")
        self.assertAlmostEqual(mesh._availability_draw(0, 1, 2), 0.32835380427244554)
        self.assertAlmostEqual(M._availability_uniform(0, 1, 2), 0.32835380427244554)

    def test_cli_flag_defaults_to_fixed_and_accepts_seed(self):
        parser = C.build_parser(length_defaults="legacy")
        self.assertEqual(parser.parse_args([]).availability_key, "fixed")
        opts = parser.parse_args(["--availability-key", "seed"])
        self.assertEqual(opts.availability_key, "seed")


if __name__ == "__main__":
    unittest.main()
