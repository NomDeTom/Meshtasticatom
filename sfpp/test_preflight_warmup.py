"""The short pre-flight trial must stay a valid run when the spec has a warm-up.

`--hours` includes the warm-up and `campaign.check_run_coverage` refuses a warm-up that fills
the run, so a 0.1 h trial of a spec with `--warmup-hours 6` failed every arm before the matrix ran
(campaign v44m-dedup-long-primed, 2026-12-19). The trial now halves its own warm-up instead.
"""

import unittest

from sfpp import campaign as C
from sfpp import campaign_runner as CR


class PreflightWarmup(unittest.TestCase):
    def test_spec_with_warmup_gets_a_short_warmup(self):
        spec = {"base": ["--warmup-hours", "6"], "cells": {"c": []}, "arms": {"a": []}}
        args = CR.preflight_cell_args(spec, [], 0.1)
        self.assertEqual(args, ["--hours", "0.1", "--warmup-hours", "0.05"])
        C.check_run_coverage(0.1, 0.05)

    def test_arm_level_warmup_counts(self):
        spec = {"base": [], "cells": {"c": ["--x"]}, "arms": {"a": ["--warmup-hours", "1"]}}
        self.assertIn("--warmup-hours", CR.preflight_cell_args(spec, ["--x"], 0.1))

    def test_spec_without_warmup_is_unchanged(self):
        for base in ([], ["--warmup-hours", "0"]):
            spec = {"base": base, "cells": {"c": ["--x"]}, "arms": {"a": []}}
            self.assertEqual(CR.preflight_cell_args(spec, ["--x"], 0.1), ["--x", "--hours", "0.1"])


if __name__ == "__main__":
    unittest.main()
