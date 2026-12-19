#!/usr/bin/env python3
"""Store, re-run and compare the golden v43m-r1 packet m1.25 run documents.

The two stored documents (seeds 7 and 11, at sim-snap-55b9601) are the lead cell with
every dial off. CI re-runs that cell on every push to a branch and compares the result
field by field, ignoring only the fields that name when, where and by which commit the
run was made:

    wall_seconds, transport, stamp, stamp_start, stamp_end, opts.out

Any other difference is a failure. A real golden change is deliberate: a named bug fix
updates the documents in the same merge, with a dated notice and a re-run decision; an
accidental change is reverted.

    python3 sfpp/golden/check_golden.py verify
    python3 sfpp/golden/check_golden.py run --seed 7 --out /tmp/golden/seed-7 \\
        --snapshot-root /tmp/golden-snapshots
    python3 sfpp/golden/check_golden.py check --seed 7 \\
        --produced-root /tmp/golden/seed-7
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
MANIFEST = HERE / "manifest.json"
CAPTURE_MANIFEST = HERE / "capture-manifest.json"

# Only fields that name when, where or by which code commit the run happened.
TOP_IGNORED = ("wall_seconds", "transport", "stamp", "stamp_start", "stamp_end")
LEGACY_FLAGS = (
    "--busy-union", "legacy", "--capture-lock", "legacy",
    "--position-dedup-order", "legacy", "--interval-units", "legacy",
    "--prune-overlap", "legacy", "--retry-defer-queued", "legacy",
    "--dupe-reack", "legacy", "--payload-free-texts", "legacy",
)
# Resolved model flags recorded in opts after the corrected-defaults flip.
RESOLVED_OPTS = (
    "busy_union", "capture_lock", "position_dedup_order", "interval_units",
    "prune_overlap", "retry_defer_queued", "dupe_reack", "payload_free_texts",
    "availability_key",
)


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _ignored(path):
    if len(path) == 1 and path[0] in TOP_IGNORED:
        return True
    return path == ("opts", "out")


def fingerprint(doc):
    """Hash all deterministic fields using the same exclusions as the comparator."""
    def filtered(value, path=()):
        if isinstance(value, dict):
            return {key: filtered(item, path + (key,)) for key, item in value.items()
                    if not _ignored(path + (key,))}
        if isinstance(value, list):
            return [filtered(item, path + (i,)) for i, item in enumerate(value)]
        return value

    data = json.dumps(filtered(doc), sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(data).hexdigest()


def verify_capture_manifest(root=ROOT, manifest_path=CAPTURE_MANIFEST):
    manifest = load_json(manifest_path)
    errors = []
    if manifest.get("schema") != "sfpp-capture-golden-v1":
        errors.append("unexpected capture golden schema")
    for rel, expected in manifest["inputs"].items():
        path = Path(root) / rel
        if not path.is_file() or sha256_file(path) != expected:
            errors.append(f"capture golden input differs: {rel}")
    if set(manifest["runs"]) != {"23", "29"}:
        errors.append("capture golden seeds differ")
    return errors


def _fmt_path(path):
    out = ""
    for part in path:
        if isinstance(part, int):
            out += f"[{part}]"
        else:
            out = f"{out}.{part}" if out else str(part)
    return out or "<root>"


def _short(value):
    text = repr(value)
    return text if len(text) <= 180 else text[:177] + "..."


def diff_docs(left, right, path=(), limit=20, out=None):
    """Every difference left vs right outside the ignored bookkeeping fields."""
    if out is None:
        out = []
    if len(out) >= limit:
        return out
    if isinstance(left, dict) and isinstance(right, dict):
        for key in sorted(set(left) | set(right), key=str):
            child = path + (key,)
            if _ignored(child):
                continue
            if key not in left:
                out.append((_fmt_path(child), "<absent>", _short(right[key])))
            elif key not in right:
                out.append((_fmt_path(child), _short(left[key]), "<absent>"))
            else:
                diff_docs(left[key], right[key], child, limit, out)
            if len(out) >= limit:
                return out
        return out
    if isinstance(left, list) and isinstance(right, list):
        if len(left) != len(right):
            out.append((_fmt_path(path) + ".length", len(left), len(right)))
            return out
        for index, (one, two) in enumerate(zip(left, right)):
            diff_docs(one, two, path + (index,), limit, out)
            if len(out) >= limit:
                return out
        return out
    # bool is an int subclass; keep the JSON types distinct (true must not equal 1).
    if type(left) is not type(right) or left != right:
        out.append((_fmt_path(path), _short(left), _short(right)))
    return out


def verify_manifest(root=ROOT, manifest_path=MANIFEST):
    """Check the stored anchors and files against the manifest. Returns error strings."""
    root = Path(root)
    errors = []
    try:
        manifest = load_json(manifest_path)
    except (OSError, ValueError) as exc:
        return [f"cannot read manifest: {exc}"]
    if manifest.get("schema") != "sfpp-golden-runs-v1":
        errors.append(f"unexpected schema {manifest.get('schema')!r}")
    for key in ("tag", "commit", "spec", "cell", "arm", "seeds", "world", "replay", "runs"):
        if key not in manifest:
            errors.append(f"manifest missing {key}")
    if errors:
        return errors

    def check_file(label, entry, want_sha=True):
        rel = entry.get("path")
        if not rel:
            errors.append(f"{label}: no path")
            return None
        path = root / rel
        if not path.is_file():
            errors.append(f"{label}: missing {rel}")
            return None
        if want_sha:
            got = sha256_file(path)
            if got != entry.get("sha256"):
                errors.append(f"{label}: sha256 {got} != manifest {entry.get('sha256')}")
        if "bytes" in entry and path.stat().st_size != entry["bytes"]:
            errors.append(f"{label}: {path.stat().st_size} bytes != manifest {entry['bytes']}")
        return path

    spec_path = check_file("spec", manifest["spec"])
    world_path = check_file("world", manifest["world"])
    replay_path = check_file("replay", manifest["replay"])
    if spec_path is not None:
        spec = load_json(spec_path)
        if manifest["cell"] not in (spec.get("cells") or {}):
            errors.append(f"spec has no cell {manifest['cell']}")
        if manifest["arm"] not in (spec.get("arms") or {}):
            errors.append(f"spec has no arm {manifest['arm']}")
        if not set(manifest["seeds"]) <= set(spec.get("seeds") or []):
            errors.append("spec lacks a golden seed")

    runs = manifest.get("runs") or {}
    if sorted(int(key) for key in runs) != sorted(manifest["seeds"]):
        errors.append(f"runs keys {sorted(runs)} do not match seeds {manifest['seeds']}")
    for seed in manifest["seeds"]:
        entry = runs.get(str(seed))
        if not entry:
            continue
        path = check_file(f"run seed {seed}", entry)
        if path is None:
            continue
        try:
            doc = load_json(path)
        except ValueError as exc:
            errors.append(f"run seed {seed}: invalid JSON: {exc}")
            continue
        if doc.get("seed") != seed:
            errors.append(f"run seed {seed}: document seed is {doc.get('seed')!r}")
        if doc.get("decoder") != "native":
            errors.append(f"run seed {seed}: decoder is {doc.get('decoder')!r}, not native")
        world = doc.get("world") or {}
        if world.get("path") != manifest["world"]["path"]:
            errors.append(f"run seed {seed}: world path {world.get('path')!r} is not manifest")
        if world.get("sha256") != manifest["world"]["sha256"]:
            errors.append(f"run seed {seed}: world hash {world.get('sha256')!r} is not manifest")
        stamp = doc.get("stamp") or {}
        if manifest["commit"] and stamp.get("commit") not in (None, manifest["commit"]):
            errors.append(
                f"run seed {seed}: stamp commit {stamp.get('commit')!r} is not {manifest['commit']}"
            )
        opts = doc.get("opts") or {}
        if opts.get("replay") and replay_path is not None:
            if Path(opts["replay"]).as_posix() != manifest["replay"]["path"]:
                errors.append(f"run seed {seed}: replay {opts['replay']!r} is not manifest")
    legacy = manifest.get("legacy") or {}
    for seed, entry in (legacy.get("runs") or {}).items():
        path = root / entry.get("path", "")
        if not entry.get("path") or not path.is_file():
            errors.append(f"legacy seed {seed}: missing {entry.get('path')!r}")
            continue
        data = gzip.decompress(path.read_bytes())
        if hashlib.sha256(data).hexdigest() != entry.get("sha256"):
            errors.append(f"legacy seed {seed}: sha256 does not match manifest")
        if len(data) != entry.get("bytes"):
            errors.append(f"legacy seed {seed}: {len(data)} bytes != manifest {entry.get('bytes')}")
    return errors


def run_golden(seed, out, commit=None, oracle=None, snapshot_root=None, python=None,
               legacy=False):
    """Re-run the golden cell's one seed through the campaign matrix runner."""
    manifest = load_json(MANIFEST)
    seed = int(seed)
    if seed not in manifest["seeds"]:
        raise SystemExit(f"seed {seed} is not in {manifest['seeds']}")
    root = ROOT
    python = python or sys.executable
    commit = commit or subprocess.run(
        ["git", "-C", str(root), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    oracle = Path(oracle) if oracle else root / "sfpp" / "oracle"
    if not oracle.is_file():
        subprocess.run(
            [python, "-m", "sfpp.native_sketch", "--build"],
            cwd=str(root),
            check=True,
        )
    out = Path(out)
    snapshot_root = Path(snapshot_root) if snapshot_root else out.parent / "snapshots"
    spec_path = root / manifest["spec"]["path"]
    temp_spec = None
    if legacy:
        spec = load_json(spec_path)
        spec["base"] = list(spec.get("base") or []) + list(LEGACY_FLAGS)
        handle = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
        with handle:
            json.dump(spec, handle)
        temp_spec = spec_path = Path(handle.name)
    try:
        cmd = [
            python,
            str(root / ".github" / "scripts" / "campaign_matrix.py"),
            "run",
            "--spec",
            str(spec_path),
            "--commit",
            commit,
            "--cell",
            manifest["cell"],
            "--arm",
            manifest["arm"],
            "--seed",
            str(seed),
            "--out",
            str(out),
            "--snapshot-root",
            str(snapshot_root),
            "--oracle",
            str(oracle),
            "--python",
            python,
        ]
        subprocess.run(cmd, cwd=str(root), check=True)
    finally:
        if temp_spec is not None:
            temp_spec.unlink(missing_ok=True)
    return out


def find_produced(produced_root, cell, seed):
    root = Path(produced_root)
    name = f"{cell}__s{int(seed):02d}.json"
    if root.is_file():
        return [root]
    matches = sorted(root.rglob(name))
    return matches


def check_seed(seed, produced_root, manifest_path=MANIFEST):
    root = ROOT
    manifest = load_json(manifest_path)
    errors = verify_manifest(root, manifest_path)
    if errors:
        print("golden manifest is invalid:")
        for error in errors:
            print("  " + error)
        return 1
    seed = int(seed)
    if seed not in manifest["seeds"]:
        raise SystemExit(f"seed {seed} is not in {manifest['seeds']}")
    stored_path = root / manifest["runs"][str(seed)]["path"]
    matches = find_produced(produced_root, manifest["cell"], seed)
    if len(matches) != 1:
        print(
            f"seed {seed}: expected one {manifest['cell']}__s{seed:02d}.json under "
            f"{produced_root}, found {len(matches)}: {[str(p) for p in matches]}"
        )
        return 1
    stored = load_json(stored_path)
    produced = load_json(matches[0])
    differences = diff_docs(stored, produced)
    if differences:
        print(f"seed {seed}: {len(differences)} difference(s) from {stored_path.name}:")
        for path, left, right in differences:
            print(f"DIFF {path}: stored={left} new={right}")
        return 1
    print(
        f"seed {seed}: identical to {stored_path.name} after ignoring only "
        f"{', '.join(manifest.get('ignored_fields') or [])}"
    )
    return 0


def load_legacy_doc(seed, manifest):
    entry = (manifest.get("legacy") or {}).get("runs", {}).get(str(int(seed)))
    if not entry:
        raise KeyError(f"no legacy golden for seed {seed}")
    data = gzip.decompress((ROOT / entry["path"]).read_bytes())
    return json.loads(data.decode("utf-8"))


def check_legacy_seed(seed, produced_root, manifest_path=MANIFEST):
    root = ROOT
    manifest = load_json(manifest_path)
    errors = verify_manifest(root, manifest_path)
    if errors:
        print("golden manifest is invalid:")
        for error in errors:
            print("  " + error)
        return 1
    seed = int(seed)
    stored = load_legacy_doc(seed, manifest)
    matches = find_produced(produced_root, manifest["cell"], seed)
    if len(matches) != 1:
        print(f"seed {seed}: expected one {manifest['cell']}__s{seed:02d}.json under "
              f"{produced_root}, found {len(matches)}: {[str(p) for p in matches]}")
        return 1
    produced = load_json(matches[0])
    expected_legacy = {
        "busy_union": "legacy", "capture_lock": "legacy",
        "position_dedup_order": "legacy", "interval_units": "legacy",
        "prune_overlap": "legacy", "retry_defer_queued": "legacy",
        "dupe_reack": "legacy", "payload_free_texts": "legacy",
    }
    opts = produced.get("opts") or {}
    for key, value in expected_legacy.items():
        if opts.get(key) != value:
            print(f"seed {seed}: produced opts.{key}={opts.get(key)!r}, want {value!r}")
            return 1
    for key in RESOLVED_OPTS:
        opts.pop(key, None)
    differences = diff_docs(stored, produced)
    if differences:
        print(f"seed {seed}: {len(differences)} difference(s) from the old legacy golden:")
        for path, left, right in differences:
            print(f"DIFF {path}: stored={left} new={right}")
        return 1
    print(f"seed {seed}: legacy flags reproduce the old golden exactly outside the newly "
          f"recorded resolved opts")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="mode", required=True)

    sub.add_parser("verify", help="check the manifest anchors and stored documents")

    runp = sub.add_parser("run", help="re-run one golden seed")
    runp.add_argument("--seed", type=int, required=True)
    runp.add_argument("--out", required=True)
    runp.add_argument("--commit", default=None)
    runp.add_argument("--oracle", default=None)
    runp.add_argument("--snapshot-root", default=None)
    runp.add_argument("--legacy", action="store_true")

    chk = sub.add_parser("check", help="compare one re-run document with its golden")
    chk.add_argument("--seed", type=int, required=True)
    chk.add_argument("--produced-root", required=True)
    chk.add_argument("--legacy", action="store_true")

    args = parser.parse_args(argv)
    if args.mode == "verify":
        errors = verify_manifest() + verify_capture_manifest()
        if errors:
            print("golden manifest is invalid:")
            for error in errors:
                print("  " + error)
            return 1
        manifest = load_json(MANIFEST)
        print(
            f"golden manifest ok: {manifest['tag']} ({manifest['commit']}), "
            f"{manifest['spec']['path']}, world {manifest['world']['sha256']}, "
            f"seeds {manifest['seeds']}"
        )
        return 0
    if args.mode == "run":
        out = run_golden(
            args.seed,
            args.out,
            commit=args.commit,
            oracle=args.oracle,
            snapshot_root=args.snapshot_root,
            legacy=args.legacy,
        )
        print(f"seed {args.seed}: wrote {out}")
        return 0
    if args.legacy:
        return check_legacy_seed(args.seed, args.produced_root)
    return check_seed(args.seed, args.produced_root)


if __name__ == "__main__":
    raise SystemExit(main())
