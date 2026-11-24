import contextlib
import io
import json
import os
import tempfile
import unittest

from . import summarise_d1


def _row(seed, baseline):
    return {
        "sim_version": "test",
        "transport_commit": "test",
        "dirty": False,
        "scenario": "T2",
        "preset": "SHORT_FAST",
        "arm": "enum",
        "n": 1,
        "behind": 0,
        "baseline": baseline,
        "roles": {"archives": [seed], "ordinary": [seed + 10]},
        "d19": {
            "coverage_p10": 1.0,
            "never_held_share_mean": 0.0,
            "live_text_p10": 1.0,
            "busiest_node_channel_util_p90": 0.1,
        },
        "sfpp": {},
    }


class Pairing(unittest.TestCase):
    def test_two_seed_on_off_fixture_pairs_by_filename_seed(self):
        with tempfile.TemporaryDirectory() as directory:
            for seed in (1, 2):
                for baseline, suffix in ((False, ""), (True, "-off")):
                    name = f"T2__enum__SHORT_FAST__s{seed:02d}__n1{suffix}.json"
                    with open(os.path.join(directory, name), "w", encoding="utf-8") as handle:
                        json.dump(_row(seed, baseline), handle)
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                summarise_d1.main(["--dir", directory])
            self.assertNotIn("REFUSE", err.getvalue())
            self.assertIn("2 rows", out.getvalue())

            rows = summarise_d1._load(directory)
            self.assertEqual(sorted(r["seed"] for r in rows if not r["baseline"]), [1, 2])


if __name__ == "__main__":
    unittest.main()
