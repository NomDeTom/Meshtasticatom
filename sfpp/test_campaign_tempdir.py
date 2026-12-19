"""A Campaign's scratch directory is removed on close and when the object is collected."""

import gc
import glob
import os
import tempfile
import unittest

from . import replay as replay_mod
from .campaign import Campaign, build_parser, run_once


def _opts():
    return build_parser(length_defaults="legacy").parse_args(
        ["--nodes", "4", "--servers", "1", "--hours", "0.1", "--no-charts",
         "--traffic-profile", "neutral", "--protocol", "none", "--allow-dirty"]
    )


class ReplayObserverSet(unittest.TestCase):
    def test_a_replay_intersects_the_observer_set_after_it_exists(self):
        """The mask is applied after the scenario's observers are set, not before."""
        import json
        import tempfile
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as handle:
            json.dump({"window": [0.0, 3600.0], "packets": [], "mask": {"0": [], "2": []}}, handle)
            path = handle.name
        try:
            opts = build_parser(length_defaults="legacy").parse_args(
                ["--nodes", "4", "--servers", "1", "--hours", "0.1", "--no-charts",
                 "--traffic-profile", "neutral", "--protocol", "none", "--allow-dirty",
                 "--replay", path]
            )
            campaign = Campaign(opts, 1)
            self.assertTrue(campaign._target_observers <= {0, 2})
            # The replay schedule replaces the generator's own: no synthetic traffic rides along.
            self.assertIs(campaign.generator.schedule.__func__, replay_mod.schedule)
            campaign.close()
        finally:
            os.unlink(path)


class ReplayInjection(unittest.TestCase):
    def test_profile_and_source_fit_keep_the_generator_and_add_the_outside_rows(self):
        import json
        import os
        import tempfile
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as handle:
            json.dump({
                "window": [0.0, 3600.0],
                "packets": [
                    {"t": 10.0, "src": 0, "portnum": 1, "length": 60, "proxy": False},
                    {"t": 20.0, "src": 1, "portnum": 1, "length": 60, "proxy": True},
                    {"t": 30.0, "src": 2, "portnum": 1, "length": 60, "tail": True},
                ],
                "mask": {"0": []},
            }, handle)
            replay_path = handle.name
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as handle:
            json.dump({
                "window": [0.0, 3600.0],
                "packets": [{"src": 0, "hop_limit": 3, "proxy": False, "tail": False}],
            }, handle)
            fit_path = handle.name
        try:
            opts = build_parser(length_defaults="legacy").parse_args(
                ["--nodes", "4", "--servers", "1", "--hours", "0.1", "--no-charts",
                 "--protocol", "none", "--allow-dirty", "--replay", replay_path,
                 "--traffic-profile", "broadcast-only", "--source-fit", fit_path]
            )
            campaign = Campaign(opts, 1)
            self.assertTrue(campaign.replay_injection)
            self.assertIsNot(campaign.generator.schedule.__func__, replay_mod.schedule)
            campaign.close()
        finally:
            os.unlink(replay_path)
            os.unlink(fit_path)


class CampaignScratchDir(unittest.TestCase):
    def test_close_removes_the_scratch_dir(self):
        campaign = Campaign(_opts(), 1)
        path = campaign.db_dir
        self.assertTrue(os.path.isdir(path))
        campaign.close()
        self.assertFalse(os.path.exists(path))

    def test_dropping_a_campaign_removes_the_scratch_dir_without_close(self):
        # Many tests build a Campaign just to inspect the mesh and never close it. That must not
        # leave a /tmp/sfpp-campaign-* directory behind once the object is collected.
        campaign = Campaign(_opts(), 1)
        path = campaign.db_dir
        self.assertTrue(os.path.isdir(path))
        del campaign
        gc.collect()
        self.assertFalse(os.path.exists(path))

    def test_a_run_leaves_no_scratch_dir(self):
        before = set(glob.glob(os.path.join(tempfile.gettempdir(), "sfpp-campaign-*")))
        run_once(_opts(), seed=1)
        after = set(glob.glob(os.path.join(tempfile.gettempdir(), "sfpp-campaign-*")))
        self.assertEqual(after - before, set())


if __name__ == "__main__":
    unittest.main()
