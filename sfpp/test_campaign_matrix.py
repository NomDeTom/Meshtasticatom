"""The Actions campaign collator: a failed job, missing artifact or refused verdict is named."""

import argparse
import importlib.util
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]


def _load():
    path = ROOT / ".github" / "scripts" / "campaign_matrix.py"
    spec = importlib.util.spec_from_file_location("campaign_matrix", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Problems(unittest.TestCase):
    def test_a_failed_job_names_its_cell_and_arm(self):
        summary = {
            "failures": [
                {
                    "job": {"kind": "on", "cell": "busy", "arm": "on", "seed": 3},
                    "status": 2,
                    "reason": "process exited 2",
                }
            ],
            "decision": [],
        }
        problems = _load()._problems(summary)
        self.assertEqual(len(problems), 1)
        self.assertIn("busy", problems[0])
        self.assertIn("on", problems[0])
        self.assertIn("seed 3", problems[0])

    def test_a_refused_verdict_names_the_missing_metric(self):
        summary = {
            "failures": [],
            "decision": [
                {"cell": "busy", "decision": None, "reason": "no verdict: missing on.m13_tau90_s"}
            ],
        }
        problems = _load()._problems(summary)
        self.assertEqual(len(problems), 1)
        self.assertIn("busy", problems[0])
        self.assertIn("m13_tau90_s", problems[0])

    def test_a_complete_campaign_has_no_problems(self):
        summary = {
            "failures": [],
            "decision": [{"cell": "busy", "decision": "on", "reason": None}],
        }
        self.assertEqual(_load()._problems(summary), [])


class Trim(unittest.TestCase):
    def _args(self, **extra):
        args = argparse.Namespace(
            cell=["standard"], arm=["fixed"], seed=["1", "2"],
            commit="abc", snapshot_root="/tmp/snap", out="/tmp/out",
        )
        for key, value in extra.items():
            setattr(args, key, value)
        return args

    def test_a_cell_selector_is_a_list_not_a_dict_key(self):
        module = _load()
        spec = module._spec(argparse.Namespace(spec=str(ROOT / "sfpp" / "campaigns" / "hop-limits.json")))
        trimmed = module._trim(spec, self._args())
        self.assertEqual(list(trimmed["cells"]), ["standard"])
        self.assertEqual(list(trimmed["arms"]), ["fixed"])
        self.assertEqual(trimmed["seeds"], [1, 2])

    def test_several_cells_are_all_kept(self):
        module = _load()
        spec = module._spec(argparse.Namespace(spec=str(ROOT / "sfpp" / "campaigns" / "hop-limits.json")))
        trimmed = module._trim(spec, self._args(cell=["standard", "damaged"], arm=[]))
        self.assertEqual(sorted(trimmed["cells"]), ["damaged", "standard"])
        self.assertEqual(list(trimmed["arms"]), ["fixed", "request-plus-2", "request-plus-1", "no-sfpp"])


class Preflight(unittest.TestCase):
    def test_the_preflight_builds_outside_the_snapshot_and_copies_the_oracle_in(self):
        module = _load()
        built = {}

        def snapshot_repo(repo, commit, root, allow_dirty=False):
            path = Path(root)
            (path / "sfpp").mkdir(parents=True, exist_ok=True)
            return path, commit

        def build_decoder(tree, python, allow_python=False):
            built["tree"] = Path(tree)
            (Path(tree) / "sfpp" / "oracle").write_text("binary")
            (Path(tree) / "sfpp" / "oracle.source").write_text("stamp")
            return True

        def preflight(spec, snap, python, use_systemd=True, hours=0.1):
            built["snap"] = Path(snap)
            self.assertTrue((Path(snap) / "sfpp" / "oracle").is_file())
            self.assertEqual((Path(snap) / "sfpp" / "oracle.source").read_text(), "stamp")
            return []

        real = module.CR
        stub = SimpleNamespace(
            normalize=real.normalize,
            load_spec=real.load_spec,
            snapshot_repo=snapshot_repo,
            build_decoder=build_decoder,
            preflight=preflight,
        )
        args = argparse.Namespace(
            spec=str(ROOT / "sfpp" / "campaigns" / "hop-limits.json"),
            commit="abc1234",
            snapshot_root=None,
            python="python3",
        )
        with tempfile.TemporaryDirectory() as tmp:
            args.snapshot_root = tmp
            with mock.patch.object(module, "CR", stub):
                module.preflight(args)
        self.assertNotEqual(built["tree"], built["snap"])
