"""Compare two run result trees field by field, ignoring only bookkeeping.

Local runs and campaign workflow runs must be identical in every simulated number. This walks the
result JSONs on both sides and reports the first differences; the ignored keys are the ones that
name where and how long a run took, never what it measured.

    python -m sfpp.sim_compare LEFT RIGHT [--limit N] [--json report.json]
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

# Exact names and suffixes that are bookkeeping, not measurement.
IGNORED_KEYS = {
    "wall_seconds",
    "wall_ms",
    "wall_s",
    "wall_time",
    "cpu_s",
    "cpu_seconds",
    "cpu_time",
    "host",
    "hostname",
    "path",
    "paths",
    "snapshot",
    "snapshot_root",
    "output",
    "out",
    "log",
    "log_path",
    "inputs",
    "stamp",
    "stamp_start",
    "stamp_end",
    "transport",
    "transport_commit",
    "commit",
    "short_sha",
    "content_sha256",
    "at_utc",
    "sim_version",
    "cell",
    "world",
    "summary_cache_hits",
    "summary_cache_misses",
    "summary_cache_invalidations",
}
IGNORED_SUFFIXES = ("_path", "_paths", "_file", "_files", "_host", "_hostname", "_at_utc")

# Keys that arrived after the baselines they are compared with, and the value each has when it
# does nothing. Only a key absent on one side and at its own default on the other matches an
# older run; a real value on either side is still a difference.
BOOKKEEPING_DEFAULTS = {
    "drop_class": [],
    "dcr_changed": 0,
    "snr_loss_max": 0.0,
    "snr_loss_width_db": 3.0,
}


def _ignored(key):
    name = str(key).lower()
    return name in IGNORED_KEYS or name.endswith(IGNORED_SUFFIXES)


def _result_json(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and "sim_version" in data else None


def _identity(row):
    """A stable key for one result, so trees with different names can still be paired."""
    cell = str(row.get("cell") or "")
    # The old runner embedded the whole run in `cell`; the field before `sN` is the cell name.
    # The new runner writes the cell alone, sometimes followed by the seed.
    parts = cell.split("__")
    for index, part in enumerate(parts):
        if re.fullmatch(r"s\d+", part) and index:
            cell = parts[index - 1]
            break
    # A campaign report's `baseline` is its report block, not the control flag; only a bool can
    # name a run identity, and a dict here made the identity unhashable.
    baseline = row.get("baseline")
    return (
        row.get("scenario"),
        row.get("arm"),
        row.get("seed"),
        baseline if isinstance(baseline, bool) else None,
        cell,
    )


def _collect(root):
    root = Path(root)
    if root.is_file():
        row = _result_json(root)
        return {root.name: row} if row is not None else {}
    out = {}
    for path in sorted(root.rglob("*.json")):
        row = _result_json(path)
        if row is not None:
            out[path.relative_to(root).as_posix()] = row
    return out


def _diff(left, right, path, differences, limit):
    if len(differences) >= limit:
        return
    if isinstance(left, dict) and isinstance(right, dict):
        for key in sorted(set(left) | set(right)):
            if _ignored(key):
                continue
            if key in BOOKKEEPING_DEFAULTS:
                default = BOOKKEEPING_DEFAULTS[key]
                if key not in left and right.get(key) == default:
                    continue
                if key not in right and left.get(key) == default:
                    continue
            child = f"{path}.{key}" if path else str(key)
            if key not in left:
                differences.append((child, "<absent>", right[key]))
            elif key not in right:
                differences.append((child, left[key], "<absent>"))
            else:
                _diff(left[key], right[key], child, differences, limit)
            if len(differences) >= limit:
                return
        return
    if isinstance(left, list) and isinstance(right, list):
        if len(left) != len(right):
            differences.append((f"{path}.length", len(left), len(right)))
            return
        for index, (a, b) in enumerate(zip(left, right)):
            _diff(a, b, f"{path}[{index}]", differences, limit)
            if len(differences) >= limit:
                return
        return
    if left != right:
        differences.append((path, left, right))


def compare(left_root, right_root, limit=20):
    """Return (differences, pairing notes) for two result files or trees."""
    left = _collect(left_root)
    right = _collect(right_root)
    notes = []
    if not left or not right:
        return [("results", f"{len(left)} result(s)", f"{len(right)} result(s)")], notes
    if Path(left_root).is_file() and Path(right_root).is_file():
        differences = []
        _diff(next(iter(left.values())), next(iter(right.values())), "", differences, limit)
        return differences, notes
    left_by_id = {_identity(row): (name, row) for name, row in left.items()}
    right_by_id = {_identity(row): (name, row) for name, row in right.items()}
    if set(left_by_id) == set(right_by_id):
        pairs = [(left_by_id[key][1], right_by_id[key][1]) for key in sorted(left_by_id)]
        if set(left) != set(right):
            notes.append("paired by run identity; the result file names differ")
    else:
        missing = sorted(set(left_by_id) - set(right_by_id))
        extra = sorted(set(right_by_id) - set(left_by_id))
        return (
            [
                ("runs", f"only left: {missing[:5]}", f"only right: {extra[:5]}")
            ],
            notes,
        )
    differences = []
    for left_row, right_row in pairs:
        _diff(left_row, right_row, "", differences, limit)
        if len(differences) >= limit:
            break
    return differences, notes


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("left")
    parser.add_argument("right")
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--json", help="write the differences to this file")
    args = parser.parse_args(argv)
    differences, notes = compare(args.left, args.right, args.limit)
    for note in notes:
        print(f"note: {note}")
    if not differences:
        print("identical")
        return 0
    for path, left, right in differences:
        print(f"DIFF {path}: left={left!r} right={right!r}")
    print(f"{len(differences)} difference(s), limit {args.limit}")
    if args.json:
        Path(args.json).write_text(
            json.dumps(
                [{"path": p, "left": l, "right": r} for p, l, r in differences],
                indent=2,
                default=str,
            )
            + "\n",
            encoding="utf-8",
        )
    return 1


if __name__ == "__main__":
    sys.exit(main())
