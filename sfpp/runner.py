"""Helpers for `run-d1-arms.sh`: cell claims, result validation and duplicate detection."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import shutil
import sys
import time
from pathlib import Path

OWNER = "owner"

META = {
    "cell",
    "sim_version",
    "transport_commit",
    "dirty",
    "wall_seconds",
    "sr_airtime_ms",
}

CONFIG = {
    "scenario",
    "arm",
    "preset",
    "seed",
    "region",
    "nodes",
    "servers",
    "calibration",
    "n",
    "behind",
    "behind_nodes",
    "authority",
    "writer",
    "returned_s",
    "provide_transport",
    "bucket_mode",
    "bucket_slots",
    "advert_rotation",
    "chain_scratch",
    "chain_link_bytes",
    "extra_loss",
    "reorder_ms",
    "clock_skew_ms",
    "object_time",
    "retention_hours",
    "pull_retry",
    "window_summary",
    "listen_only_archives",
    "range_arm",
    "range_capacity",
    "passive_bystander",
    "advert_arm",
    "advert_window_capacity",
    "item_dedupe",
    "passive_share",
    "holdoff_adverts",
    "window_hours",
    "sketch_capacity",
    "change_adverts",
    "enum_advert_sketch",
    "preload_buckets",
    "busy_adverts",
    "absent_busiest",
    "coordination",
    "baseline",
    "roles",
    "hours",
}

EXCHANGES = (
    "objects_moved",
    "enum_requests",
    "item_requests",
    "provides",
    "frames_sent",
    "coded_frames",
    "sketch_requests",
    "chain_round_trips",
    "scratch_sent",
)


def _claim_lock(lock):
    root = Path(lock).parent
    root.mkdir(parents=True, exist_ok=True)
    handle = open(root.parent / f"{root.name}.lock", "a+", encoding="utf-8")
    fcntl.flock(handle, fcntl.LOCK_EX)
    return handle


def _owner_alive(lock):
    try:
        token = (Path(lock) / OWNER).read_text(encoding="utf-8").strip()
    except OSError:
        return False
    if not token.isdigit():
        return False
    try:
        os.kill(int(token), 0)
    except OSError:
        return False
    return True


def claim(lock, out, token, timeout_s, now=None):
    """Take `lock` under one serialising flock; steal it only when old and its owner is gone."""
    lock = Path(lock)
    out = Path(out)
    handle = _claim_lock(lock)
    try:
        if out.is_file() and out.stat().st_size > 0:
            return False
        if lock.is_dir():
            age = (time.time() if now is None else now) - lock.stat().st_mtime
            if age <= float(timeout_s) or _owner_alive(lock):
                return False
            shutil.rmtree(lock, ignore_errors=True)
        try:
            lock.mkdir()
        except OSError:
            return False
        (lock / OWNER).write_text(f"{token}\n", encoding="utf-8")
        return True
    finally:
        fcntl.flock(handle, fcntl.LOCK_UN)
        handle.close()


def release(lock, token):
    """Remove a claim only when this token owns it."""
    lock = Path(lock)
    handle = _claim_lock(lock)
    try:
        owner = lock / OWNER
        try:
            current = owner.read_text(encoding="utf-8").strip()
        except OSError:
            return
        if current != str(token):
            return
        try:
            owner.unlink()
        except OSError:
            pass
        try:
            lock.rmdir()
        except OSError:
            pass
    finally:
        fcntl.flock(handle, fcntl.LOCK_UN)
        handle.close()


def load_result(path):
    try:
        with open(path, encoding="utf-8") as handle:
            row = json.load(handle)
    except (OSError, ValueError):
        return None
    return row if isinstance(row, dict) else None


def result_is_valid(path):
    row = load_result(path)
    if row is None:
        return False, "not JSON"
    if not row.get("scenario"):
        return False, "no scenario"
    if not row.get("sim_version"):
        return False, "no sim_version"
    return True, ""


def _active(row):
    sfpp = row.get("sfpp") or {}
    if any(int(sfpp.get(key) or 0) > 0 for key in EXCHANGES):
        return True
    if row.get("catchup_s") is not None or row.get("authority_catchup_s") is not None:
        return True
    return int(row.get("m14_moved") or 0) > 0


def _signature(row):
    outcome = {key: value for key, value in row.items() if key not in META | CONFIG}
    # `at_utc` says when the run stamped itself, not what it measured; two identical cells must
    # still share an outcome signature.
    for key in ("stamp", "stamp_start", "stamp_end"):
        if isinstance(outcome.get(key), dict):
            outcome[key] = {k: v for k, v in outcome[key].items() if k != "at_utc"}
    return json.dumps(outcome, sort_keys=True)


def duplicate_outcomes(directory, min_hours=1.0):
    """Groups of differently named on-cells of one arm with the same outcome and enough runtime."""
    groups = {}
    for path in sorted(Path(directory).glob("*.json")):
        row = load_result(path)
        if row is None or row.get("baseline"):
            continue
        hours = row.get("hours")
        if hours is None or float(hours) < float(min_hours):
            continue
        if not _active(row):
            continue
        cell = row.get("cell") or path.stem
        key = (
            row.get("scenario"),
            row.get("arm"),
            row.get("preset"),
            row.get("seed"),
            _signature(row),
        )
        groups.setdefault(key, []).append((str(cell), path.name))
    out = []
    for members in groups.values():
        names = {cell for cell, _ in members}
        if len(names) < 2:
            continue
        out.append(members)
    return out


def duplicate_files(directory):
    """More than one result file carrying the same cell name and baseline flag."""
    groups = {}
    for path in sorted(Path(directory).glob("*.json")):
        row = load_result(path)
        if row is None:
            continue
        cell = row.get("cell") or path.stem
        groups.setdefault((cell, bool(row.get("baseline"))), []).append(path.name)
    return [files for files in groups.values() if len(files) > 1]


def invalid_results(directory):
    out = []
    for path in sorted(Path(directory).glob("*.json")):
        if load_result(path) is None:
            out.append(path.name)
    return out


def _cmd_claim(args):
    return 0 if claim(args.lock, args.out, args.token, args.timeout) else 1


def _cmd_valid(args):
    ok, reason = result_is_valid(args.path)
    if not ok:
        print(reason)
        return 1
    return 0


def _cmd_release(args):
    release(args.lock, args.token)
    return 0


def _cmd_verify(args):
    failed = 0
    for name in invalid_results(args.dir):
        print(f"INVALID {name}")
        failed += 1
    for files in duplicate_files(args.dir):
        print(f"DUPLICATE FILE {sorted(files)}")
        failed += 1
    for members in duplicate_outcomes(args.dir, args.min_hours):
        print(f"DUPLICATE OUTCOME {sorted(name for name, _ in members)}")
        failed += 1
    return 1 if failed else 0


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    # A spec path, or no argument at all, runs a campaign. The named subcommands below are the
    # claim/verify helpers the shell campaigns call, and keep working unchanged.
    if not argv or (argv[0] not in {"claim", "release", "valid", "verify"}
                    and not argv[0].startswith("-")):
        from .campaign_runner import run_main

        return run_main(argv)
    if argv[0] in ("run", "campaign"):
        from .campaign_runner import run_main

        return run_main(argv[1:])

    parser = argparse.ArgumentParser(prog="sfpp.runner")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("claim")
    p.add_argument("--lock", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--token", required=True)
    p.add_argument("--timeout", type=float, required=True)
    p.set_defaults(func=_cmd_claim)

    p = sub.add_parser("release")
    p.add_argument("--lock", required=True)
    p.add_argument("--token", required=True)
    p.set_defaults(func=_cmd_release)

    p = sub.add_parser("valid")
    p.add_argument("--path", required=True)
    p.set_defaults(func=_cmd_valid)

    p = sub.add_parser("verify")
    p.add_argument("--dir", required=True)
    p.add_argument("--min-hours", type=float, default=1.0)
    p.set_defaults(func=_cmd_verify)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
