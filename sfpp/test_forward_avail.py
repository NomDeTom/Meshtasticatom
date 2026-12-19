"""Directional forward-link availability dial (in-world shortfall proposal 3).

Synthesised-forward topology rows take a factor 0..1 of their reverse pair's value in the
selected availability field. The factor defaults to None, which leaves the legacy topology
values unchanged and byte-identical. The factor steps are 0, 0.25, 0.5, 0.75 and 1.
"""

import json
import tempfile
import unittest
from pathlib import Path

from . import campaign
from . import topology_real as TR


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
             "avail_source": "table", "avail_base": 0.8, "avail_base_kind": "table",
             "snr_source": "measured", "samples": 4},
            {"a": 1, "b": 0, "snr": 3.0, "avail": 0.25, "avail_kind": "listing",
             "avail_source": "synthesised-forward", "avail_base": 0.4,
             "avail_base_kind": "synthesised-forward",
             "snr_source": "measured", "samples": 4},
        ],
        "sense": [[0, 1, -110.0]],
        "radio_model": {"deterministic": True, "default_noise_dbm": -109.5},
        "observed": {"builder": "raw", "sources": {"anonymised": True},
                     "components": [2]},
    }


def _scenario(world=None):
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "w.json"
        path.write_text(json.dumps(world or _world()), encoding="utf-8")
        return TR.load_topology(path)


class ForwardAvailDial(unittest.TestCase):
    def test_default_is_unchanged_and_byte_identical(self):
        scenario = _scenario()
        base, _ = campaign._availability_field_pair(scenario, "avail_base")
        self.assertIs(base, scenario.link_availability_base)
        self.assertEqual(base[(1, 0)], 0.4)
        presence, _ = campaign._availability_field_pair(scenario, "avail")
        self.assertIs(presence, scenario.link_availability)
        self.assertEqual(presence[(1, 0)], 0.25)
        parser = campaign.build_parser(length_defaults="legacy")
        self.assertIsNone(parser.parse_args([]).forward_avail_factor)

    def test_steps_scale_synthesised_forward_rows_from_reverse_avail_base(self):
        scenario = _scenario()
        for factor in (0.0, 0.25, 0.5, 0.75, 1.0):
            values, sources = campaign._availability_field_pair(
                scenario, "avail_base", forward_factor=factor)
            self.assertAlmostEqual(values[(1, 0)], factor * 0.8, places=12)
            self.assertEqual(values[(0, 1)], 0.8)
            self.assertEqual(sources, scenario.link_availability_source)
        # The dial does not mutate the loaded scenario for later calls.
        plain, _ = campaign._availability_field_pair(scenario, "avail_base")
        self.assertEqual(plain[(1, 0)], 0.4)

    def test_forward_row_in_presence_field_uses_reverse_presence_value(self):
        scenario = _scenario()
        for factor in (0.0, 0.25, 0.5, 0.75, 1.0):
            values, _ = campaign._availability_field_pair(
                scenario, "avail", forward_factor=factor)
            self.assertAlmostEqual(values[(1, 0)], factor * 0.75, places=12)
            self.assertEqual(values[(0, 1)], 0.75)

    def test_out_of_range_factor_and_missing_reverse_are_refused(self):
        parser = campaign.build_parser(length_defaults="legacy")
        opts = parser.parse_args(["--forward-avail-factor", "1.25"])
        with self.assertRaisesRegex(ValueError, "forward-avail-factor"):
            campaign.validate_availability_options(opts)
        scenario = _scenario()
        with self.assertRaisesRegex(ValueError, "between 0 and 1"):
            campaign._availability_field_pair(
                scenario, "avail_base", forward_factor=-0.1)
        world = _world()
        world["links"][0]["avail_base"] = None
        del world["links"][0]["avail_base"]
        # Missing reverse base is refused only when the forward dial actually needs it.
        scenario = _scenario(world)
        # First link lacks avail_base, so _availability_field_pair already refuses the field.
        with self.assertRaisesRegex(ValueError, "avail_base"):
            campaign._availability_field_pair(
                scenario, "avail_base", forward_factor=0.5)

    def test_help_and_steps_say_one_is_the_reverse_value_not_identity(self):
        parser = campaign.build_parser(length_defaults="legacy")
        action = next(a for a in parser._actions
                      if a.dest == "forward_avail_factor")
        text = (action.help or "").lower()
        self.assertIn("reverse", text)
        self.assertIn("not the legacy identity", text)
        self.assertIn("unset", text)
        root = Path(__file__).resolve().parent
        topo = root / "worlds/290_westcoast-v4-3-relays/topology.json"
        if not topo.is_file():
            self.skipTest("v4-3 topology not present")
        scenario = TR.load_topology(topo)
        synth = [pair for pair, kind in scenario.link_availability_source.items()
                 if kind == "synthesised-forward"]
        one, _ = campaign._availability_field_pair(
            scenario, "avail", forward_factor=1.0)
        changed = [pair for pair in synth
                   if one[pair] != scenario.link_availability[pair]]
        self.assertTrue(changed)
        self.assertTrue(all(one[pair] == scenario.link_availability[(pair[1], pair[0])]
                            for pair in synth))

    def test_cli_parses_the_dial_steps(self):
        parser = campaign.build_parser(length_defaults="legacy")
        self.assertEqual(
            parser.parse_args(["--forward-avail-factor", "0"]).forward_avail_factor, 0.0)
        self.assertEqual(
            parser.parse_args(["--forward-avail-factor", "0.5"]).forward_avail_factor, 0.5)
        self.assertEqual(
            parser.parse_args(["--forward-avail-factor", "1"]).forward_avail_factor, 1.0)

    def test_real_v43_topology_rows_follow_the_dial(self):
        root = Path(__file__).resolve().parent
        topo = root / "worlds/290_westcoast-v4-3-relays/topology.json"
        if not topo.is_file():
            self.skipTest("v4-3 topology not present")
        scenario = TR.load_topology(topo)
        kinds = scenario.link_availability_base_kind
        synth = [pair for pair, kind in kinds.items() if kind == "synthesised-forward"]
        self.assertEqual(len(synth), 653)
        values, _ = campaign._availability_field_pair(
            scenario, "avail_base", forward_factor=0.5)
        changed = [pair for pair in synth
                   if values[pair] != 0.5 * scenario.link_availability_base[
                       (pair[1], pair[0])]]
        self.assertEqual(changed, [])
        zero, _ = campaign._availability_field_pair(
            scenario, "avail_base", forward_factor=0.0)
        self.assertTrue(all(zero[pair] == 0.0 for pair in synth))
        one, _ = campaign._availability_field_pair(
            scenario, "avail_base", forward_factor=1.0)
        self.assertTrue(all(one[pair] == scenario.link_availability_base[(pair[1], pair[0])]
                            for pair in synth))


if __name__ == "__main__":
    unittest.main()
