#!/usr/bin/env python3
"""Plan, run or collate one matrix job of the Actions campaign workflow.

The workflow owns the matrix; this keeps the spec trimming and the runner invocation in one
testable place. A job builds or reuses a snapshot, optionally drops the prebuilt oracle into it,
and then calls the normal sfpp.runner so the CPU stall, manifest and output layout are unchanged.
"""

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from sfpp import campaign_runner as CR  # noqa: E402


def _spec(args):
    return CR.normalize(CR.load_spec(args.spec))


def _split(values):
    out = []
    for value in values:
        out.extend(part for part in str(value).replace(",", " ").split() if part)
    return out


def plan(args):
    spec = _spec(args)
    cells = _split(args.cell) or list(spec["cells"])
    arms = _split(args.arm) or list(spec["arms"])
    seeds = [int(s) for s in _split(args.seed)] or list(spec["seeds"])
    for name, known, what in (
        ("cell", spec["cells"], cells),
        ("arm", spec["arms"], arms),
    ):
        unknown = [item for item in what if item not in known]
        if unknown:
            raise SystemExit(f"unknown {name}(s): {', '.join(unknown)}")
    jobs = [
        {"index": i, "cell": cell, "arm": arm, "seed": seed}
        for i, (cell, arm, seed) in enumerate(
            (c, a, s) for c in cells for a in arms for s in seeds
        )
    ]
    if len(jobs) > 256:
        raise SystemExit(f"{len(jobs)} jobs exceeds the 256 a matrix may hold")
    print(json.dumps(jobs))
    print(f"count={len(jobs)}")


def _trim(spec, args):
    spec = dict(spec)
    if args.cell:
        spec["cells"] = {args.cell: spec["cells"][args.cell]}
    if args.arm:
        spec["arms"] = {args.arm: spec["arms"][args.arm]}
    if args.seed:
        spec["seeds"] = [args.seed]
    spec["commit"] = args.commit
    spec["snapshot_root"] = args.snapshot_root
    spec["output"] = args.out
    return spec


def _snapshot(spec, oracle):
    repo = ROOT
    snap, _full = CR.snapshot_repo(
        repo, spec["commit"], spec["snapshot_root"], spec.get("allow_dirty", False)
    )
    if oracle:
        target = Path(snap) / "sfpp" / "oracle"
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(oracle, target)
        target.chmod(0o755)
    return snap


def run(args):
    spec = _trim(_spec(args), args)
    _snapshot(spec, args.oracle)
    spec_path = Path(args.out).parent / "job-spec.json"
    spec_path.parent.mkdir(parents=True, exist_ok=True)
    spec_path.write_text(json.dumps(spec, indent=2) + "\n", encoding="utf-8")
    cmd = [
        args.python, "-m", "sfpp.runner", str(spec_path),
        "--repo", str(ROOT), "--out", args.out, "--no-systemd", "--no-view",
    ]
    subprocess.run(cmd, check=True)


def collate(args):
    spec = _trim(_spec(args), args)
    spec["view"] = True
    _snapshot(spec, args.oracle)
    spec_path = Path(args.out).parent / "campaign-spec.json"
    spec_path.parent.mkdir(parents=True, exist_ok=True)
    spec_path.write_text(json.dumps(spec, indent=2) + "\n", encoding="utf-8")
    cmd = [
        args.python, "-m", "sfpp.runner", str(spec_path),
        "--repo", str(ROOT), "--out", args.out, "--no-systemd",
    ]
    subprocess.run(cmd, check=True)
    summary = json.load(open(Path(args.out) / "summary.json"))
    failures = summary.get("failures") or []
    print(f"campaign {summary.get('campaign')}: decision={summary.get('decision')} "
          f"failures={len(failures)}")


def main(argv=None):
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="mode", required=True)
    for name in ("plan", "run", "collate"):
        p = sub.add_parser(name)
        p.add_argument("--spec", required=True)
        p.add_argument("--commit", default="HEAD")
        p.add_argument("--cell", action="append", default=[])
        p.add_argument("--arm", action="append", default=[])
        p.add_argument("--seed", action="append", default=[])
        p.add_argument("--out", required=(name != "plan"))
        p.add_argument("--snapshot-root", default=None)
        p.add_argument("--oracle", default=None)
        p.add_argument("--python", default=sys.executable)
    args = ap.parse_args(argv)
    {"plan": plan, "run": run, "collate": collate}[args.mode](args)


if __name__ == "__main__":
    main()
