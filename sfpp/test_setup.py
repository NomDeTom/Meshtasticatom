"""Tests for the setup switches and the --conf override.

Run from the tree root:  python3 -m unittest sfpp.test_setup -v
"""

import json
import unittest

from . import setup as S
from .campaign import build_parser
from .test_series import fingerprint


def opts(*args):
    args = list(args)
    if "--traffic-profile" not in args:
        args += ["--traffic-profile", "neutral"]
    return build_parser(length_defaults="legacy").parse_args(args)


class OverrideRefusal(unittest.TestCase):
    def test_a_bad_conf_is_one_clean_line(self):
        from .campaign import Campaign

        with self.assertRaises(SystemExit) as caught:
            Campaign(opts("--hours", "0.1", "--nodes", "4", "--conf", "NOT_A_SETTING=1"), 1)
        message = str(caught.exception)
        self.assertIn("unknown Config attribute", message)
        self.assertNotIn("Traceback", message)

    def test_an_unknown_setting_is_refused(self):
        with self.assertRaises(S.OverrideError):
            S.apply_overrides(_conf(), [("NOT_A_SETTING", "1")])

    def test_a_private_attribute_is_refused(self):
        with self.assertRaises(S.OverrideError):
            S.apply_overrides(_conf(), [("_noise_level", "1")])

    def test_a_dict_setting_is_refused_rather_than_guessed(self):
        with self.assertRaises(S.OverrideError):
            S.apply_overrides(_conf(), [("MODEM_PRESETS", "LONG_FAST")])

    def test_a_method_is_refused(self):
        with self.assertRaises(S.OverrideError):
            S.apply_overrides(_conf(), [("frequency", "1")])

    def test_a_name_without_a_value_is_refused(self):
        with self.assertRaises(S.OverrideError):
            S.parse_conf(["CAPTURE_COLLISION_MODEL_ENABLED"])


class Coercion(unittest.TestCase):
    def test_values_take_the_attributes_own_type(self):
        conf = _conf()
        applied = S.apply_overrides(
            conf,
            [
                ("CAPTURE_COLLISION_MODEL_ENABLED", "true"),
                ("COLLISION_CAPTURE_THRESHOLD_DB", "4.5"),
                ("NPREAM", "12"),
                ("PHY_LOSS_MODEL_NAME", "curve-x"),
                ("MODEL_SHADOWING_MEAN", "-2"),
            ],
        )
        self.assertIs(conf.CAPTURE_COLLISION_MODEL_ENABLED, True)
        self.assertEqual(conf.COLLISION_CAPTURE_THRESHOLD_DB, 4.5)
        self.assertEqual(conf.NPREAM, 12)
        self.assertEqual(conf.PHY_LOSS_MODEL_NAME, "curve-x")
        self.assertEqual(conf.MODEL_SHADOWING_MEAN, -2)
        self.assertEqual(applied["NPREAM"], 12)

    def test_a_bad_boolean_and_a_bad_number_are_refused(self):
        for name, value in (
            ("CAPTURE_COLLISION_MODEL_ENABLED", "perhaps"),
            ("NPREAM", "twelve"),
            ("COLLISION_CAPTURE_THRESHOLD_DB", "loud"),
        ):
            with self.assertRaises(S.OverrideError, msg=name):
                S.apply_overrides(_conf(), [(name, value)])

    def test_an_unset_attribute_accepts_none_or_a_number(self):
        conf = _conf()
        S.apply_overrides(conf, [("INTERFERENCE_MEAN_BUSY_MS", "none")])
        self.assertIsNone(conf.INTERFERENCE_MEAN_BUSY_MS)
        S.apply_overrides(conf, [("INTERFERENCE_MEAN_BUSY_MS", "250")])
        self.assertEqual(conf.INTERFERENCE_MEAN_BUSY_MS, 250)

    def test_a_property_setter_still_validates(self):
        with self.assertRaises(S.OverrideError):
            S.apply_overrides(_conf(), [("INTERFERENCE_LEVEL", "1.5")])


class Fingerprint(unittest.TestCase):
    def test_different_overrides_hash_differently(self):
        a = S.apply_overrides(_conf(), [("NPREAM", "8")])
        b = S.apply_overrides(_conf(), [("NPREAM", "12")])
        self.assertNotEqual(S.fingerprint(a), S.fingerprint(b))

    def test_unset_is_stable_and_not_the_same_as_set(self):
        empty = S.fingerprint({})
        self.assertEqual(empty, S.fingerprint({}))
        self.assertNotEqual(empty, S.fingerprint({"NPREAM": 8}))

    def test_the_report_carries_the_setup_into_the_run_fingerprint(self):
        from .campaign import run_once

        report = run_once(
            opts(
                "--hours", "1", "--nodes", "10", "--area", "2000", "--seed", "5",
                "--no-charts", "--allow-dirty", "--capture-collision",
            ),
            5,
        )
        self.assertTrue(report["setup"]["overrides"]["CAPTURE_COLLISION_MODEL_ENABLED"])
        changed = json.loads(json.dumps(report))
        changed["setup"]["overrides"]["CAPTURE_COLLISION_MODEL_ENABLED"] = False
        self.assertNotEqual(fingerprint(report), fingerprint(changed))


class Flags(unittest.TestCase):
    def test_a_named_flag_reaches_the_config(self):
        from .campaign import Campaign

        campaign = Campaign(
            opts(
                "--hours", "1", "--nodes", "8", "--area", "1000", "--seed", "2",
                "--no-charts", "--capture-collision", "--capture-threshold-db", "4.5",
            ),
            2,
        )
        try:
            self.assertTrue(campaign.conf.CAPTURE_COLLISION_MODEL_ENABLED)
            self.assertEqual(campaign.conf.COLLISION_CAPTURE_THRESHOLD_DB, 4.5)
            self.assertEqual(
                campaign.conf_fingerprint, S.fingerprint(campaign.conf_overrides)
            )
        finally:
            campaign.close()

    def test_an_unmodelled_vendored_setting_fails_loudly(self):
        from .campaign import Campaign

        with self.assertRaises(SystemExit) as caught:
            Campaign(
                opts(
                    "--hours", "0.1", "--nodes", "8", "--area", "1000", "--seed", "2",
                    "--no-charts", "--allow-dirty", "--interference-level", "0.2",
                ),
                2,
            )
        self.assertIn("not modelled on the sfpp.mesh path", str(caught.exception))

    def test_conf_beats_a_named_flag_for_the_same_attribute(self):
        from .campaign import Campaign

        campaign = Campaign(
            opts(
                "--hours", "1", "--nodes", "8", "--area", "1000", "--seed", "2",
                "--no-charts", "--capture-collision",
                "--conf", "CAPTURE_COLLISION_MODEL_ENABLED=false",
            ),
            2,
        )
        try:
            self.assertFalse(campaign.conf.CAPTURE_COLLISION_MODEL_ENABLED)
        finally:
            campaign.close()

    def test_a_default_run_applies_no_overrides(self):
        self.assertEqual(S.collect(opts("--hours", "1", "--nodes", "8")), [])

    def test_every_sfpp_switch_is_in_the_sfpp_help_group(self):
        from .campaign import build_parser

        parser = build_parser(length_defaults="legacy")
        group = next(g for g in parser._action_groups if g.title == "SF++ protocol")
        shown = {o for action in group._group_actions for o in action.option_strings}
        self.assertEqual(
            [option for option in S.SFPP_OPTIONS if option not in shown],
            [],
            "SF++ switches that --help does not group",
        )

    def test_the_decoder_is_a_choice_between_the_two_real_decoders(self):
        self.assertIsNone(opts("--hours", "1").decoder)
        self.assertEqual(opts("--decoder", "python").decoder, "python")
        self.assertEqual(opts("--decoder", "native").decoder, "native")
        with self.assertRaises(SystemExit):
            opts("--decoder", "other")


def _conf():
    from lib.config import Config

    return Config()
