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


class MatrixJob(unittest.TestCase):
    def _args(self, arm="request-plus-1", cell="standard", seed="1"):
        return argparse.Namespace(
            spec=str(ROOT / "sfpp" / "campaigns" / "hop-limits.json"),
            cell=[cell], arm=[arm], seed=[seed],
            commit="abc", snapshot_root="/tmp/snap", out="/tmp/out",
        )

    def test_a_matrix_job_runs_only_its_own_arm(self):
        module = _load()
        args = self._args()
        if hasattr(module, "_matrix_spec"):
            spec = module._matrix_spec(args)
        else:  # the pre-fix code: the runner then re-adds the role arms
            spec = module._trim(module._spec(args), args)
        spec = module.CR.normalize(spec)
        self.assertEqual(list(spec["arms"]), ["request-plus-1"])
        jobs = [job for job in module.CR.plan(spec, Path("/tmp/out"), "abc", []) if job["kind"] == "on"]
        self.assertEqual({job["arm"] for job in jobs}, {"request-plus-1"})

    def test_only_the_control_arm_job_writes_the_shared_off(self):
        module = _load()

        def make(args):
            if hasattr(module, "_matrix_spec"):
                return module._matrix_spec(args)
            return module._trim(module._spec(args), args)

        control = module.CR.normalize(make(self._args(arm="fixed")))
        other = module.CR.normalize(make(self._args(arm="request-plus-1")))
        control_off = [j for j in module.CR.plan(control, Path("/tmp/out"), "abc", []) if j["kind"] == "off"]
        other_off = [j for j in module.CR.plan(other, Path("/tmp/out"), "abc", []) if j["kind"] == "off"]
        self.assertEqual(len(control_off), 1)
        self.assertEqual(other_off, [])

    def test_merge_ignores_bookkeeping_but_refuses_a_real_difference(self):
        import json as _json
        module = _load()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            one = root / "artifacts" / "job-0" / "fixed"
            two = root / "artifacts" / "job-1" / "fixed"
            one.mkdir(parents=True)
            two.mkdir(parents=True)
            base = {"sim_version": "1", "scenario": "T2", "arm": "fixed", "seed": 1,
                    "cell": "standard__s01", "wall_seconds": 1.0,
                    "stamp": {"at_utc": "a"}, "scorecard": {"x": 1}}
            (one / "standard__s01.json").write_text(_json.dumps(base))
            shifted = dict(base, wall_seconds=99.0, stamp={"at_utc": "b"})
            (two / "standard__s01.json").write_text(_json.dumps(shifted))
            args = argparse.Namespace(artifacts=str(root / "artifacts"), out=str(root / "out"))
            module.merge(args)
            self.assertTrue((root / "out" / "fixed" / "standard__s01.json").is_file())
            (two / "standard__s01.json").write_text(
                _json.dumps(dict(shifted, scorecard={"x": 2}))
            )
            with self.assertRaises(SystemExit):
                module.merge(args)

    def test_merge_writes_gzipped_job_documents_as_plain_json(self):
        # Jobs upload run documents gzipped; the collate globs plain *.json, so the merge must
        # write each one decompressed under its .json name, and still compare gz against plain.
        import gzip
        import json as _json
        module = _load()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            one = root / "artifacts" / "job-0" / "fixed"
            two = root / "artifacts" / "job-1" / "fixed"
            one.mkdir(parents=True)
            two.mkdir(parents=True)
            base = {"sim_version": "1", "arm": "fixed", "seed": 1, "scorecard": {"x": 1}}
            (one / "standard__s01.json.gz").write_bytes(gzip.compress(_json.dumps(base).encode()))
            (two / "standard__s01.json").write_text(_json.dumps(base))
            args = argparse.Namespace(artifacts=str(root / "artifacts"), out=str(root / "out"))
            module.merge(args)
            target = root / "out" / "fixed" / "standard__s01.json"
            self.assertEqual(_json.loads(target.read_text()), base)
            self.assertFalse((root / "out" / "fixed" / "standard__s01.json.gz").exists())
            (two / "standard__s01.json").write_text(_json.dumps(dict(base, scorecard={"x": 2})))
            with self.assertRaises(SystemExit):
                module.merge(args)


class PlanRoles(unittest.TestCase):
    def test_selecting_arms_keeps_the_role_arms_in_the_matrix(self):
        import io
        from contextlib import redirect_stdout

        module = _load()
        args = argparse.Namespace(
            spec=str(ROOT / "sfpp" / "campaigns" / "hop-limits.json"),
            cell=["standard", "damaged"],
            arm=["fixed", "request-plus-1"],
            seed=["1", "2"],
        )
        out = io.StringIO()
        with redirect_stdout(out):
            module.plan(args)
        rows = __import__("json").loads(out.getvalue().splitlines()[0])
        # The no-SF++ entry stays for its no-absence run; only its plain on run is skipped.
        self.assertEqual(len(rows), 2 * (2 + 1) * 2)
        self.assertEqual({row["arm"] for row in rows}, {"fixed", "request-plus-1", "no-sfpp"})


class MatrixReuse(unittest.TestCase):
    def test_the_nosfpp_entry_keeps_its_no_absence_run(self):
        module = _load()
        args = argparse.Namespace(
            spec=str(ROOT / "sfpp" / "campaigns" / "hop-limits.json"),
            cell=["standard"], arm=["no-sfpp"], seed=["1"],
            commit="abc", snapshot_root="/tmp/snap", out="/tmp/out",
        )
        spec = module._matrix_spec(args)
        spec = module.CR.normalize(spec)
        jobs = module.CR.plan(spec, Path("/tmp/out"), "abc", [])
        self.assertFalse(
            [j for j in jobs if j["kind"] == "on" and j["arm"] == "no-sfpp"]
        )
        self.assertTrue(
            [j for j in jobs if j["kind"] == "noabs" and j["arm"] == "no-sfpp"]
        )
