"""The v4 campaign specs parse and name existing topology files."""
import json
import random
import unittest
from pathlib import Path

from . import campaign
from . import mesh as M

ROOT = Path(__file__).resolve().parent
SPECS = ("westcoast-v4-fit.json", "westcoast-v4-bracket.json",
         "westcoast-v4-checks.json", "westcoast-v4-sense.json",
         "westcoast-v4-7xx.json")


def _help(parser, option):
    for action in parser._actions:
        if option in action.option_strings:
            return action.help or ""
    raise AssertionError(option)


class LinkBaseFlags(unittest.TestCase):
    """The link-base flags parse from a spec and the class scale repeats."""

    def test_uniform_scale_and_constant_parse(self):
        parser = campaign.build_parser()
        opts = parser.parse_args([
            "--availability-uniform-sources", "--availability-k", "1",
            "--availability-scale", "2", "--availability-constant", "0.3"])
        self.assertTrue(opts.availability_uniform_sources)
        self.assertEqual(opts.availability_scale, 2.0)
        self.assertEqual(opts.availability_constant, 0.3)

    def test_repeated_class_scales_parse(self):
        opts = campaign.build_parser().parse_args([
            "--availability-k", "1",
            "--availability-class-scale", "table=2",
            "--availability-class-scale", "listing=0.5"])
        self.assertEqual(campaign._availability_class_scale(opts),
                         {"table": 2.0, "listing": 0.5})

    def test_a_malformed_class_scale_is_refused(self):
        for value in ("table", "table=x", "=2"):
            opts = campaign.build_parser().parse_args([
                "--availability-k", "1", "--availability-class-scale", value])
            with self.assertRaisesRegex(ValueError, "class-scale"):
                campaign._availability_class_scale(opts)

    def test_the_availability_field_parses_and_defaults_to_avail(self):
        parser = campaign.build_parser()
        self.assertEqual(parser.parse_args([]).availability_field, "avail")
        self.assertEqual(
            parser.parse_args(["--availability-field", "avail_base"]).availability_field,
            "avail_base")
        with self.assertRaises(SystemExit):
            parser.parse_args(["--availability-field", "avail_v2"])


class TwoExponentSpec(unittest.TestCase):
    """The scored arms state H and J, so a K 0 arm still takes no draw on a table link."""

    def _arms(self):
        spec = json.loads((ROOT / "campaigns" / "two-exponent-k.json").read_text())
        parser = campaign.build_parser()
        return {
            name: parser.parse_args(spec["base"] + flags)
            for name, flags in spec["arms"].items()
        }

    def test_every_arm_states_h_and_j_for_its_own_hop(self):
        for name, opts in self._arms().items():
            expected_h = 0.0 if opts.availability_k_first_hop == 0 else 1.0
            expected_j = 0.0 if opts.availability_k_after_first_hop == 0 else 1.0
            self.assertEqual(opts.availability_h_first_hop, expected_h, name)
            self.assertEqual(opts.availability_j_after_first_hop, expected_j, name)

    def test_the_k0_arm_reproduces_its_scored_no_draw_result(self):
        opts = self._arms()["two-exp-fh0-later0-s100"]
        conf = M.make_config(preset="MEDIUM_FAST", region="US")
        mesh = M.build(
            conf, 2, 2000.0, random.Random(1), min_dist=10.0,
            fixed_links={(0, 1): 20.0, (1, 0): 20.0},
            link_availability={(0, 1): 0.0},
            link_availability_source={(0, 1): "table"},
            availability_k_first_hop=opts.availability_k_first_hop,
            availability_k_after_first_hop=opts.availability_k_after_first_hop,
            availability_h_first_hop=opts.availability_h_first_hop,
            availability_j_after_first_hop=opts.availability_j_after_first_hop)
        self.assertEqual(mesh._availability_probability(0, 1, 0), 1.0)
        self.assertEqual(mesh._availability_probability(0, 1, 1), 1.0)

    def test_a_half_later_k_keeps_its_table_link_raw(self):
        opts = self._arms()["two-exp-fh0-later0.5-s100"]
        conf = M.make_config(preset="MEDIUM_FAST", region="US")
        mesh = M.build(
            conf, 2, 2000.0, random.Random(1), min_dist=10.0,
            fixed_links={(0, 1): 20.0, (1, 0): 20.0},
            link_availability={(0, 1): 0.25},
            link_availability_source={(0, 1): "table"},
            availability_k_first_hop=opts.availability_k_first_hop,
            availability_k_after_first_hop=opts.availability_k_after_first_hop,
            availability_h_first_hop=opts.availability_h_first_hop,
            availability_j_after_first_hop=opts.availability_j_after_first_hop)
        self.assertEqual(mesh._availability_probability(0, 1, 0), 1.0)
        self.assertAlmostEqual(
            mesh._availability_probability(0, 1, 1), 0.25, places=6)


class AvailabilityHelp(unittest.TestCase):
    def test_the_later_hop_help_matches_what_an_unset_hop_does(self):
        parser = campaign.build_parser()
        self.assertIn("ungated", _help(parser, "--availability-k-after-first-hop"))
        self.assertIn("K", _help(parser, "--availability-h-first-hop"))
        self.assertIn("K", _help(parser, "--availability-j-after-first-hop"))

    def test_a_parser_rejects_the_conflicting_flags(self):
        parser = campaign.build_parser()
        opts = parser.parse_args(["--availability-k", "1.0",
                                  "--availability-k-first-hop", "0.5"])
        with self.assertRaisesRegex(ValueError, "per-hop"):
            campaign.validate_availability_options(opts)
        opts = parser.parse_args([])
        campaign.validate_availability_options(opts)

    def test_the_parser_rejects_a_negative_exponent(self):
        parser = campaign.build_parser()
        opts = parser.parse_args(["--availability-h-first-hop", "-0.5"])
        with self.assertRaisesRegex(ValueError, "non-negative"):
            campaign.validate_availability_options(opts)

    def test_the_snr_penalty_model_needs_jitter_from_the_parser(self):
        parser = campaign.build_parser()
        opts = parser.parse_args(["--availability-model", "snr-penalty"])
        with self.assertRaisesRegex(ValueError, "snr-jitter"):
            campaign.validate_availability_options(opts)
        opts = parser.parse_args(["--availability-model", "snr-penalty",
                                  "--snr-jitter"])
        campaign.validate_availability_options(opts)
        opts = parser.parse_args(["--availability-model", "snr-penalty", "--snr-jitter",
                                  "--snr-jitter-default-sd", "0"])
        with self.assertRaisesRegex(ValueError, "snr-jitter-default-sd"):
            campaign.validate_availability_options(opts)


class Specs(unittest.TestCase):
    def test_the_fit_spec_has_the_position_and_cell_flags(self):
        fit = json.loads((ROOT / "campaigns" / "westcoast-v4-fit.json").read_text())
        base = fit["base"]
        for flag in ("--no-position-floor", "--no-position-relay-dedup",
                     "--topology-inclusion"):
            self.assertIn(flag, base)
        for cell in ("k-1", "k-2", "k-3", "k-4", "sense-off-k2", "sense-2x-k2"):
            self.assertIn(cell, fit["cells"])

    def test_each_v4_spec_parses(self):
        parser = campaign.build_parser()
        for name in SPECS:
            spec = json.loads((ROOT / "campaigns" / name).read_text(encoding="utf-8"))
            for cell_args in spec["cells"].values():
                parsed = parser.parse_args(spec["base"] + cell_args)
                self.assertEqual(parsed.hours, 6.0)
                self.assertEqual(parsed.warmup_hours, 1.0)
                self.assertEqual(parsed.preset, "MEDIUM_FAST")
                self.assertTrue((ROOT.parent / parsed.topology_file).is_file(),
                                parsed.topology_file)


class SimValiditySpec(unittest.TestCase):
    def test_v5_and_relay_control_arms_parse(self):
        name = "westcoast-sim-validity.json"
        spec = json.loads((ROOT / "campaigns" / name).read_text(encoding="utf-8"))
        self.assertEqual(set(spec["arms"]), {"v5-k05", "relayrole-k05"})
        self.assertEqual(spec["seeds"], [7, 11, 13])
        parser = campaign.build_parser()
        for cell_args in spec["arms"].values():
            parsed = parser.parse_args(spec["base"] + cell_args)
            self.assertTrue((ROOT.parent / parsed.topology_file).is_file(),
                            parsed.topology_file)


if __name__ == "__main__":
    unittest.main()
