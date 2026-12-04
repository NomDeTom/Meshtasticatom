"""A Campaign's scratch directory is removed on close and when the object is collected."""

import gc
import glob
import os
import tempfile
import unittest

from .campaign import Campaign, build_parser, run_once


def _opts():
    return build_parser().parse_args(
        ["--nodes", "4", "--servers", "1", "--hours", "0.1", "--no-charts", "--protocol", "none", "--allow-dirty"]
    )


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
