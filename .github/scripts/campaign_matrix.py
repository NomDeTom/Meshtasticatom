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
    # The role arms are matrix entries too: selecting test arms must not drop them, or the
    # collate (which re-adds them) has no results to read.
    roles = spec.get("roles") or {}
    for role in ("no_sfpp", "sfpp"):
        name = roles.get(role)
        if isinstance(name, str) and name in spec["arms"] and name not in arms:
            arms.append(name)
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
    cells = _split(args.cell)
    if cells:
        spec["cells"] = {cell: spec["cells"][cell] for cell in cells}
    arms = _split(args.arm)
    if arms:
        spec["arms"] = {arm: spec["arms"][arm] for arm in arms}
    seeds = _split(args.seed)
    if seeds:
        spec["seeds"] = [int(seed) for seed in seeds]
    spec["commit"] = args.commit
    spec["snapshot_root"] = args.snapshot_root
    spec["output"] = args.out
    return spec


def _matrix_spec(args):
    """The job spec for one matrix entry: only its own (cell, arm, seed).

    The role arms (no-SF++ and the SF++ baseline) are their own matrix entries; leaving `roles`
    in the job spec made the runner re-add them through _add_role_arms, so every job re-ran the
    other arms. `matrix_control` names the one arm allowed to write the shared paired control.
    """
    full = _spec(args)
    spec = _trim(full, args)
    per_arm = any(
        flag in full["arms"][arm]
        for arm in full["arms"]
        for flag in ("--arm", "--protocol")
    )
    spec["matrix_control"] = None if per_arm else next(iter(full["arms"]))
    duplicate = CR.control_duplicate(full)
    if duplicate and duplicate in spec["arms"]:
        # Drop only the plain run whose key matches the shared control; its no-absence run (and
        # any other variant) still runs in this matrix entry.
        spec["skip_on_arms"] = [duplicate]
    spec.pop("roles", None)
    return spec


def _snapshot(spec, oracle):
    repo = ROOT
    snap, _full = CR.snapshot_repo(
        repo, spec["commit"], spec["snapshot_root"], spec.get("allow_dirty", False)
    )
    if oracle:
        oracle = Path(oracle)
        target = Path(snap) / "sfpp" / "oracle"
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(oracle, target)
        target.chmod(0o755)
        stamp = oracle.with_name(oracle.name + ".source")
        if stamp.is_file():
            shutil.copy2(stamp, target.with_name(target.name + ".source"))
    return snap


def _build_oracle(commit, snapshot_root, python):
    """Build the decoder in its own tree, the way the build job does, and return the binary.

    A separate tree means the run snapshot is made exactly as a matrix job makes it: the binary
    and its .source stamp arrive through the oracle copy. A build that left an untracked file in
    the snapshot therefore fails the pre-flight instead of passing it.
    """
    tree, _full = CR.snapshot_repo(ROOT, commit, str(snapshot_root) + "-build")
    CR.build_decoder(tree, python, False)
    return Path(tree) / "sfpp" / "oracle"


def preflight(args):
    spec = _spec(args)
    spec["commit"] = args.commit
    spec["snapshot_root"] = args.snapshot_root or "/tmp/sfpp-preflight-snaps"
    oracle = _build_oracle(args.commit, spec["snapshot_root"], args.python)
    snap = _snapshot(spec, oracle)
    failures = CR.preflight(spec, snap, args.python, use_systemd=False)
    if failures:
        raise SystemExit(1)


def run(args):
    spec = _matrix_spec(args)
    _snapshot(spec, args.oracle)
    spec_path = Path(args.out).parent / "job-spec.json"
    spec_path.parent.mkdir(parents=True, exist_ok=True)
    spec_path.write_text(json.dumps(spec, indent=2) + "\n", encoding="utf-8")
    cmd = [
        args.python, "-m", "sfpp.runner", str(spec_path),
        "--repo", str(ROOT), "--out", args.out, "--no-systemd", "--no-view",
    ]
    subprocess.run(cmd, check=True)



def _bookkeeping_free(value):
    """Drop the fields that only say when and where a run happened, for payload comparison."""
    from sfpp import sim_compare as SC

    if isinstance(value, dict):
        return {
            key: _bookkeeping_free(item)
            for key, item in value.items()
            if not SC._ignored(key)
        }
    if isinstance(value, list):
        return [_bookkeeping_free(item) for item in value]
    return value


def merge(args):
    """Merge per-artifact directories into one results tree, refusing a real disagreement.

    Each matrix artifact lands in its own directory (no merge-multiple), so a duplicate path is
    only accepted when the payloads agree after bookkeeping is removed. Logs and root metadata
    are output, not results, and are skipped.
    """
    source = Path(args.artifacts)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    seen = {}
    conflicts = []
    for artifact in sorted(path for path in source.iterdir() if path.is_dir()):
        for path in sorted(artifact.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(artifact)
            if (
                len(rel.parts) == 1
                or path.suffix == ".log"
                or path.name == "paired.json"
            ):
                # Root metadata, logs and the per-job paired scorecard are output; the collate
                # rebuilds the paired views and summary from the result JSONs.
                continue
            raw = path.read_bytes()
            payload = raw
            if path.suffix == ".gz":
                import gzip

                try:
                    payload = gzip.decompress(payload)
                except OSError:
                    pass
                else:
                    if path.name.endswith(".json.gz"):
                        # Jobs upload compressed run documents; the collate reads plain JSON.
                        rel = rel.with_name(rel.name[: -len(".gz")])
                        raw = payload
            if path.suffix in (".json", ".gz"):
                try:
                    payload = json.dumps(
                        _bookkeeping_free(json.loads(payload)),
                        sort_keys=True,
                        separators=(",", ":"),
                    ).encode("utf-8")
                except ValueError:
                    pass
            previous = seen.get(rel)
            if previous is None:
                seen[rel] = payload
                target = out / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(raw)
            elif previous != payload:
                conflicts.append(rel.as_posix())
    if conflicts:
        unique = sorted(set(conflicts))
        raise SystemExit(
            f"artifact merge: {len(unique)} path(s) disagree: {', '.join(unique[:10])}"
        )
    print(f"merged {len(seen)} result file(s) from {source}")

def _problems(summary):
    """One line per failed job, missing artifact or refused verdict."""
    problems = []
    for row in summary.get("failures") or []:
        job = row.get("job") or {}
        problems.append(
            f"failed {job.get('kind')} {job.get('cell')} {job.get('arm')} "
            f"seed {job.get('seed')}: {row.get('reason') or row.get('status')}"
        )
    for row in summary.get("decision") or []:
        if row.get("decision") is None:
            problems.append(f"no verdict {row.get('cell')}: {row.get('reason')}")
    return problems


def collate(args):
    spec = _trim(_spec(args), args)
    spec["view"] = True
    _snapshot(spec, args.oracle)
    spec_path = Path(args.out).parent / "campaign-spec.json"
    spec_path.parent.mkdir(parents=True, exist_ok=True)
    spec_path.write_text(json.dumps(spec, indent=2) + "\n", encoding="utf-8")
    cmd = [
        args.python, "-m", "sfpp.runner", str(spec_path),
        "--repo", str(ROOT), "--out", args.out, "--no-systemd", "--no-run",
    ]
    result = subprocess.run(cmd)
    summary_path = Path(args.out) / "summary.json"
    if not summary_path.exists():
        print(f"campaign {spec['name']}: FAILED, no summary was written")
        raise SystemExit(1)
    summary = json.load(open(summary_path))
    problems = _problems(summary)
    if problems:
        for problem in problems:
            print(f"campaign problem: {problem}")
        print(
            f"campaign {spec['name']}: FAILED, {len(problems)} problem(s); "
            "see the lines above"
        )
        raise SystemExit(1)
    if result.returncode:
        print(
            f"campaign {spec['name']}: FAILED, collation exited {result.returncode}"
        )
        raise SystemExit(1)
    print(f"campaign {summary.get('campaign')}: decision={summary.get('decision')} failures=0")


def main(argv=None):
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="mode", required=True)
    for name in ("plan", "preflight", "run", "collate", "merge"):
        p = sub.add_parser(name)
        p.add_argument("--spec", required=(name != "merge"))
        p.add_argument("--commit", default="HEAD")
        p.add_argument("--cell", action="append", default=[])
        p.add_argument("--arm", action="append", default=[])
        p.add_argument("--seed", action="append", default=[])
        p.add_argument("--out", required=(name not in ("plan", "preflight")))
        p.add_argument("--snapshot-root", default=None)
        p.add_argument("--oracle", default=None)
        p.add_argument("--python", default=sys.executable)
        p.add_argument("--artifacts", required=(name == "merge"))
    args = ap.parse_args(argv)
    {
        "plan": plan,
        "preflight": preflight,
        "run": run,
        "collate": collate,
        "merge": merge,
    }[args.mode](args)


if __name__ == "__main__":
    main()
