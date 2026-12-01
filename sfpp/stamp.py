"""The code stamp a campaign records, so mixed trees cannot be pooled.

A run's stamp is its commit and a sha256 over every `sfpp/*.py` plus the built `sfpp/oracle`.
The runner writes one into the campaign manifest before any cell starts; each cell recomputes
it at the start and at the end and records both. A cell whose two stamps differ, or whose stamp
differs from the manifest, is invalid and the campaign stops. `scorecard paired` refuses to pool
results with different stamps.

Nothing here decides a simulation outcome. It only names the code that produced one.
"""

import argparse
import hashlib
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent


def git_state(root=ROOT):
    """The commit and whether the tree is dirty. A tree with no git is unknown and dirty."""
    try:
        commit = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        status = subprocess.run(
            ["git", "-C", str(root), "status", "--porcelain"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        return commit, bool(status.strip())
    except (OSError, subprocess.CalledProcessError):
        return "unknown", True


def content_sha(root=ROOT):
    """sha256 over every sfpp/*.py and the built sfpp/oracle, in sorted name order."""
    root = Path(root)
    sfpp = root / "sfpp"
    digest = hashlib.sha256()
    files = sorted(sfpp.glob("*.py"))
    oracle = sfpp / "oracle"
    if oracle.is_file():
        files.append(oracle)
    for path in files:
        digest.update(path.name.encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def compute(root=ROOT):
    """The stamp a run records: commit, content hash, dirty flag, UTC time and one printable string.

    `at_utc` says when the stamp was taken; comparisons use `stamp`, which leaves the time out.
    """
    commit, dirty = git_state(root)
    content = content_sha(root)
    return {
        "commit": commit,
        "content_sha256": content,
        "dirty": dirty,
        "at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "stamp": f"{commit}:{content}",
    }


def manifest_mismatch(path, stamp):
    """The manifest's stamp when it disagrees with `stamp`, else None."""
    try:
        with open(path, encoding="utf-8") as handle:
            expected = json.load(handle)
    except (OSError, ValueError) as exc:
        return {"manifest": str(path), "error": str(exc)}
    wanted = expected.get("stamp")
    if wanted == stamp.get("stamp"):
        return None
    return {"manifest": str(path), "expected": wanted, "got": stamp.get("stamp")}


def write_manifest(path, root=ROOT):
    """Write the current stamp to `path` atomically."""
    stamp = compute(root)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}")
    tmp.write_text(json.dumps(stamp, indent=1) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return stamp


def result_stamp(result):
    """The stamp a result carries, or None for a result that predates the stamp."""
    stamp = result.get("stamp_start") or result.get("stamp")
    if isinstance(stamp, dict):
        return stamp.get("stamp")
    return stamp if isinstance(stamp, str) else None


def result_end_stamp(result):
    stamp = result.get("stamp_end")
    if isinstance(stamp, dict):
        return stamp.get("stamp")
    return stamp if isinstance(stamp, str) else result_stamp(result)


def result_invalid(result):
    """Why a result must not be pooled, or None when its stamps agree and it is valid."""
    if result.get("invalid") is True:
        return result.get("invalid_reason") or "marked invalid"
    if result.get("stamp_ok") is False:
        return "stamp_ok is false"
    start, end = result_stamp(result), result_end_stamp(result)
    if start and end and start != end:
        return "the start and end stamps differ"
    return None


def stamp_mismatches(items):
    """Results whose stamps differ, as (path, stamp) rows, plus any missing beside present."""
    rows = []
    for item in items:
        result = item.get("result", item)
        path = item.get("path", "")
        rows.append((path, result_stamp(result), result_end_stamp(result)))
    present = [row for row in rows if row[1]]
    if len({(row[1], row[2]) for row in present}) <= 1:
        if present and len(present) != len(rows):
            return [(path, stamp) for path, stamp, _end in rows if not stamp]
        return []
    return [(path, stamp) for path, stamp, _end in rows]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", default=str(ROOT))
    parser.add_argument("--write", help="write the campaign manifest here")
    parser.add_argument("--check", help="refuse when the current stamp differs from this manifest")
    args = parser.parse_args(argv)
    stamp = compute(args.root)
    if args.write:
        stamp = write_manifest(args.write, args.root)
    mismatch = manifest_mismatch(args.check, stamp) if args.check else None
    print(json.dumps({"stamp": stamp, "mismatch": mismatch}, indent=1))
    return 1 if mismatch else 0


if __name__ == "__main__":
    raise SystemExit(main())
