"""Run a campaign from a JSON or YAML spec.

The spec names a commit, a tool (`bench` or `campaign`), a base argument list, arms, cells and
seeds. The runner takes a `sim-snap-<sha>` snapshot of the commit, builds its decoder, runs every
(on, off, no-absence) job under a memory-capped systemd scope, resumes past finished outputs,
pools the paired differences through `sfpp.scorecard paired`, applies an optional pre-registered
rule, and writes a manifest and a summary. `--dry-run` runs one seed of one cell for every arm and
refuses two arms that produced identical outcomes - an arm that is not wired.

This module is called by `python -m sfpp.runner <spec>`; the claim/verify helpers in `runner.py`
are unchanged and still run the shell campaigns.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import re
import shlex
import socket
import subprocess
import sys
import tempfile
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime, timezone
from pathlib import Path

from . import autochart as AC
from . import reference_world as RW
from . import scorecard as SC
from . import stamp as ST

SCHEMA = "sfpp-campaign-spec-v1"
MANIFEST_SCHEMA = "sfpp-campaign-manifest-v1"
TOOLS = ("bench", "campaign")
DEFAULT_SPEC = Path(__file__).resolve().parent / "campaigns" / "default.json"
SUBCOMMANDS = {"claim", "release", "valid", "verify"}
# A direct Campaign() caller keeps the historical defaults; a runner job is a campaign command.

# What a headline chart draws. Every one is extracted from a run result by `metrics_of`.
HEADLINE = (
    ("delivery_ratio", "Text delivery ratio", None),
    ("reach_per_text", "Reach per text", None),
    ("latency_p50_s", "Delivery latency p50 (s)", None),
    ("latency_p90_s", "Delivery latency p90 (s)", None),
    ("channel_utilisation", "Channel utilisation", None),
    ("busiest_node_util_p90", "Busiest node utilisation p90 (%)", None),
    ("node_util_p50", "Node mean utilisation p50 (%)", None),
    ("node_util_p90", "Node mean utilisation p90 (%)", None),
    ("collisions", "Packets lost to collision", None),
    ("relays", "Relayed packets", None),
    ("airtime_text_s", "Text airtime (s)", None),
    ("airtime_position_s", "Position airtime (s)", None),
    ("airtime_telemetry_s", "Telemetry airtime (s)", None),
)

# Fields a rule may use for "higher is better"; everything else is lower-is-better.
HIGHER_IS_BETTER = {
    "delivery_ratio",
    "reach_per_text",
    "reach_ceiling",
    "m14_texts_reached",
    "m22_p50_nodes_per_text",
    "m23_completeness",
}


class SpecError(ValueError):
    """The spec is not something this runner can execute."""


# ---- spec -----------------------------------------------------------------------------------


def _text(value):
    if isinstance(value, str):
        return value
    raise SpecError(f"want a string, got {type(value).__name__}")


def args_of(value):
    """A base/arm/cell argument list, from a string or a list of strings."""
    if value is None:
        return []
    if isinstance(value, str):
        return shlex.split(value)
    if isinstance(value, (list, tuple)):
        if not all(isinstance(item, (str, int, float)) for item in value):
            raise SpecError(f"argument list holds a non-scalar: {value!r}")
        return [str(item) for item in value]
    raise SpecError(f"arguments must be a string or a list, got {type(value).__name__}")


def _named(value, what):
    """An arms/cells mapping name -> args, or a list of {name, args}."""
    if value is None:
        return {"default": []}
    if isinstance(value, dict):
        out = {}
        for name, args in value.items():
            if not isinstance(name, str) or not name:
                raise SpecError(f"{what} names must be non-empty strings")
            out[name] = args_of(args)
        return out
    if isinstance(value, list):
        out = {}
        for entry in value:
            if not isinstance(entry, dict) or "name" not in entry:
                raise SpecError(f"each {what} entry needs a name")
            out[str(entry["name"])] = args_of(entry.get("args"))
        return out
    raise SpecError(f"{what} must be a mapping or a list")


def expand_seeds(value):
    """Seeds as a list, a '1-10' range, or a comma/space list."""
    if value is None:
        return [1]
    if isinstance(value, int):
        return [value]
    if isinstance(value, (list, tuple)):
        out = []
        for item in value:
            out.extend(expand_seeds(item))
        return out
    text = str(value).strip()
    if not text:
        return [1]
    out = []
    for part in re.split(r"[,\s]+", text):
        if not part:
            continue
        if "-" in part[1:]:
            low, high = part.split("-", 1)
            out.extend(range(int(low), int(high) + 1))
        else:
            out.append(int(part))
    if not out:
        raise SpecError("no seeds")
    return out


def load_spec(path):
    """Parse a JSON or YAML spec file."""
    path = Path(path)
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() in (".yaml", ".yml"):
        try:
            import yaml
        except ImportError as exc:  # pragma: no cover - PyYAML is a requirement here
            raise SpecError(f"cannot read {path}: PyYAML is not installed") from exc
        data = yaml.safe_load(text)
    else:
        try:
            data = json.loads(text)
        except ValueError:
            try:
                import yaml
            except ImportError:
                raise SpecError(f"{path} is neither JSON nor YAML")
            data = yaml.safe_load(text)
    if not isinstance(data, dict):
        raise SpecError(f"{path}: the spec must be a mapping")
    return data


def _role_names(value):
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value]
    return []


def _add_role_arms(spec):
    """Give the no-SF++ and SF++ baselines their own arms when the spec lacks them."""
    roles = spec.get("roles")
    if not isinstance(roles, dict):
        return
    no_sfpp = roles.get("no_sfpp")
    if isinstance(no_sfpp, str) and no_sfpp not in spec["arms"]:
        spec["arms"][no_sfpp] = ["--baseline"]
    sfpp = roles.get("sfpp")
    if isinstance(sfpp, str) and sfpp not in spec["arms"]:
        spec["arms"][sfpp] = []


def validate_roles(spec):
    """A comparison needs three named roles: the no-SF++ control, the SF++ baseline and the tests."""
    if not spec.get("rule"):
        return
    roles = spec.get("roles")
    if not isinstance(roles, dict):
        raise SpecError("a campaign with a rule needs roles: no_sfpp, sfpp and test")
    problems = []
    for role in ("no_sfpp", "sfpp"):
        name = roles.get(role)
        if not isinstance(name, str) or not name:
            problems.append(f"{role} is not named")
        elif name not in spec["arms"]:
            problems.append(f"{role} names {name!r}, which is not an arm")
    tests = _role_names(roles.get("test"))
    if not tests:
        problems.append("test names no arm")
    for name in tests:
        if name not in spec["arms"]:
            problems.append(f"test names {name!r}, which is not an arm")
    if problems:
        raise SpecError("; ".join(problems))


def normalize(spec):
    """Fill defaults and validate one spec into the form the rest of the module uses."""
    if not isinstance(spec, dict):
        raise SpecError("the spec must be a mapping")
    out = dict(spec)
    out.setdefault("schema", SCHEMA)
    out.setdefault("name", "campaign")
    out.setdefault("question", "")
    out.setdefault("tool", "bench")
    out.setdefault("commit", "HEAD")
    out.setdefault("base", [])
    out.setdefault("arms", {"default": []})
    out.setdefault("cells", {"default": []})
    out.setdefault("seeds", [1])
    out.setdefault("parallel", 1)
    out.setdefault("memory_max", "1500M")
    out.setdefault("memory_swap_max", "512M")
    out.setdefault("timeout_s", 7200)
    out.setdefault("output", "sim-campaign-{sha}")
    out.setdefault("paired", False)
    out.setdefault("no_absence", False)
    out.setdefault("charts", out.get("tool") == "campaign")
    out.setdefault("view", True)
    out.setdefault("events", None)
    out.setdefault("rule", None)
    out.setdefault("roles", None)
    out.setdefault("allow_dirty", False)
    out.setdefault("allow_python_decoder", False)
    out.setdefault("stall_cpu_s", 300)
    out.setdefault("world", "reference")
    out.setdefault("snapshot_root", "/home/user/Meshtasticatom-wt")
    out["base"] = args_of(out["base"])
    out["arms"] = _named(out["arms"], "arms")
    out["cells"] = _named(out["cells"], "cells")
    _add_role_arms(out)
    out["seeds"] = expand_seeds(out["seeds"])
    out["parallel"] = max(1, int(out["parallel"]))
    out["timeout_s"] = int(out["timeout_s"])
    if out["tool"] not in TOOLS:
        raise SpecError(f"tool must be one of {TOOLS}, got {out['tool']!r}")
    if out["paired"] and out["tool"] == "campaign":
        raise SpecError(
            "tool 'campaign' has no --roles-from, so it cannot run a paired off control; "
            "set paired: false and keep the no-SF++ arm explicit, or use tool 'bench'"
        )
    if not out["arms"]:
        raise SpecError("the spec has no arms")
    if not out["cells"]:
        raise SpecError("the spec has no cells")
    if not out["seeds"]:
        raise SpecError("the spec has no seeds")
    if out["rule"] is not None and not isinstance(out["rule"], dict):
        raise SpecError("rule must be a mapping")
    return out


def canonical(spec):
    return json.dumps(spec, sort_keys=True, separators=(",", ":")).encode("utf-8")


def spec_hash(spec):
    return hashlib.sha256(canonical(spec)).hexdigest()


def _string_args(args):
    return " ".join(shlex.quote(str(arg)) for arg in args)


# ---- world, snapshot and manifest -----------------------------------------------------------


def world_identity(spec, snapshot=None):
    """Name and hash of the world this spec runs on, and the arguments that select it."""
    world = spec.get("world")
    base = list(spec.get("base") or [])
    # A bench `--scenario T2` is the cell, not a place, so only the campaign tool reads it as a
    # world. `--topology-file` is a world for both.
    world_flags = ("--topology-file",)
    if spec.get("tool") != "bench":
        world_flags = ("--topology-file", "--scenario")
    if any(flag in base for flag in world_flags):
        # The base names its own world; leave it alone and name it from the arguments.
        for index, arg in enumerate(base):
            if arg == "--topology-file" and index + 1 < len(base):
                path = Path(base[index + 1])
                data = path.read_bytes()
                return {
                    "name": RW.NAME if RW.is_reference(path) else f"topology:{path.stem}",
                    "path": str(path),
                    "sha256": hashlib.sha256(data).hexdigest(),
                }, []
            # For a bench spec `--scenario` is the T2/T6 cell, not a place. Only a campaign
            # treats it as the world, so a bench base that also names a topology file must not
            # have the cell win the identity.
            if (
                arg == "--scenario"
                and spec.get("tool") != "bench"
                and index + 1 < len(base)
            ):
                return {"name": f"scenario:{base[index + 1]}", "path": None, "sha256": None}, []
        return {"name": "named in base", "path": None, "sha256": None}, []
    if world in (None, "none", False):
        return {"name": "generated", "path": None, "sha256": None}, []
    if isinstance(world, str) and world == "reference":
        root = Path(snapshot) if snapshot else RW.TOPOLOGY_PATH.parents[3]
        topology = root / "sfpp" / "worlds" / "reference" / "ne-reference-topology.json"
        identity = RW.identity(topology)
        args = ["--topology-file", str(topology)]
        if spec.get("schedule"):
            schedule = topology.with_name("ne-reference-schedule.csv")
            args.extend(["--replay-texts", str(schedule)])
        return identity, args
    if isinstance(world, dict):
        args = []
        identity = {"name": world.get("name") or "custom", "path": None, "sha256": None}
        if world.get("topology_file"):
            path = Path(world["topology_file"])
            data = path.read_bytes()
            identity = {
                "name": world.get("name") or RW.NAME if RW.is_reference(path) else world.get("name") or f"topology:{path.stem}",
                "path": str(path),
                "sha256": hashlib.sha256(data).hexdigest(),
            }
            args.extend(["--topology-file", str(path)])
        if world.get("scenario"):
            identity = {"name": f"scenario:{world['scenario']}", "path": None, "sha256": None}
            args.extend(["--scenario", str(world["scenario"])])
        if world.get("replay_texts"):
            args.extend(["--replay-texts", str(world["replay_texts"])])
        return identity, args
    raise SpecError(f"unknown world {world!r}")


def resolve_commit(repo, commit):
    result = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", commit],
        capture_output=True,
        text=True,
    )
    if result.returncode:
        raise SpecError(result.stderr.strip() or f"cannot resolve {commit!r}")
    return result.stdout.strip()


def repo_dirty(repo):
    result = subprocess.run(
        ["git", "-C", str(repo), "status", "--porcelain"],
        capture_output=True,
        text=True,
    )
    return bool(result.stdout.strip())


def snapshot_repo(repo, commit, snapshot_root, allow_dirty=False):
    """A `sim-snap-<sha>` worktree at `commit`, reused when it already points there."""
    full = resolve_commit(repo, commit)
    if repo_dirty(repo) and not allow_dirty:
        raise SpecError(
            "the runner refuses a dirty tree: commit, use a frozen worktree, or set allow_dirty"
        )
    path = Path(snapshot_root) / f"sim-snap-{full[:7]}"
    if path.exists():
        head = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
        ).stdout.strip()
        if head == full:
            return path, full
        raise SpecError(f"{path} exists at {head[:12]}, not {full[:12]}")
    path.parent.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(
        ["git", "-C", str(repo), "worktree", "add", "--detach", str(path), full],
        capture_output=True,
        text=True,
    )
    if result.returncode:
        raise SpecError(result.stderr.strip() or f"cannot make a snapshot at {full[:12]}")
    return path, full


def build_decoder(snapshot, python, allow_python=False):
    result = subprocess.run(
        [python, "-m", "sfpp.native_sketch", "--build"],
        cwd=str(snapshot),
        capture_output=True,
        text=True,
    )
    if result.returncode and not allow_python:
        raise SpecError(
            "the decoder did not build in the snapshot; set allow_python_decoder to run the "
            "transcription: " + (result.stderr.strip() or result.stdout.strip())
        )
    return result.returncode == 0


def write_manifest(path, spec, commit, world, snapshot):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    # The stamp is the code that will actually run, so it is taken in the snapshot, not in the
    # tree that invoked the runner.
    stamp = ST.compute(root=snapshot) if Path(snapshot).is_dir() else ST.compute()
    payload = {
        "schema": MANIFEST_SCHEMA,
        "campaign": spec["name"],
        "question": spec["question"],
        "commit": commit,
        "short_sha": commit[:7],
        "content_sha256": stamp["content_sha256"],
        "stamp": stamp["stamp"],
        "world": world,
        "spec_sha256": spec_hash(spec),
        "host": socket.gethostname(),
        "python": sys.executable,
        "tool": spec["tool"],
        "snapshot": str(snapshot),
        "parallel": spec["parallel"],
        "memory_max": spec["memory_max"],
        "seeds": spec["seeds"],
        "arms": list(spec["arms"]),
        "cells": list(spec["cells"]),
        "rule": spec.get("rule"),
        "baseline": (spec.get("rule") or {}).get("baseline"),
        "started_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return payload


# ---- jobs -----------------------------------------------------------------------------------


def output_path(spec, out, arm, cell, seed, kind):
    name = f"{cell}__s{seed:02d}"
    if kind == "off":
        return out / "off" / f"{name}__off.json"
    if kind == "noabs":
        return out / arm / f"{name}-noabs.json"
    return out / arm / f"{name}.json"


def _normalised_args(job):
    """The run key's args: sorted, without the output and placement bookkeeping flags."""
    drop = {"--out", "--roles-from", "--allow-dirty", "--decoder"}
    return sorted(str(arg) for arg in job.get("args") or [] if str(arg) not in drop)


def control_duplicate(spec):
    """The no-SF++ arm whose own run has the shared off control's run key, or None.

    Within one campaign the sim stamp, world and seed are shared, so the key reduces to the
    normalised args: the control arm's args plus --baseline against the no-SF++ arm's args.
    """
    roles = spec.get("roles") or {}
    no_sfpp = roles.get("no_sfpp")
    arms = list(spec.get("arms") or {})
    if not spec.get("paired") or not isinstance(no_sfpp, str) or no_sfpp not in arms:
        return None
    control = next(iter(arms))
    if sorted(list(spec["arms"][control]) + ["--baseline"]) == sorted(
        list(spec["arms"][no_sfpp])
    ):
        return no_sfpp
    return None


def plan(spec, out, commit, world_args):
    """Every job the campaign would run, on first and on resume."""
    jobs = []
    arms = list(spec["arms"])
    cells = list(spec["cells"])
    skip_on = set(spec.get("skip_on_arms") or ())
    for cell in cells:
        for seed in spec["seeds"]:
            for arm in arms:
                if arm in skip_on:
                    continue
                jobs.append(
                    {
                        "kind": "on",
                        "cell": cell,
                        "arm": arm,
                        "seed": seed,
                        "path": output_path(spec, out, arm, cell, seed, "on"),
                        "args": list(spec["base"])
                        + spec["cells"][cell]
                        + spec["arms"][arm]
                        + world_args,
                    }
                )
    if spec["paired"]:
        # An arm that changes the protocol (`--arm`) is its own world for scorecard, so it needs
        # its own off control. An arm that only changes a flag on one protocol shares it. In a
        # matrix job the shared control belongs to exactly one job: the arm named by
        # `matrix_control`, so the other arm jobs write no off file at all.
        per_arm = any(
            flag in spec["arms"][arm]
            for arm in arms
            for flag in ("--arm", "--protocol")
        )
        marker = spec.get("matrix_control", "auto")
        for cell in cells:
            for seed in spec["seeds"]:
                if per_arm:
                    control_arms = arms
                elif marker == "auto" or marker is None:
                    control_arms = arms[:1]
                elif marker in arms:
                    control_arms = [marker]
                else:
                    control_arms = []
                for arm in control_arms:
                    name = f"{cell}__s{seed:02d}"
                    off_path = (
                        out / arm / f"{name}__off.json"
                        if per_arm
                        else out / "off" / f"{name}__off.json"
                    )
                    jobs.append(
                        {
                            "kind": "off",
                            "cell": cell,
                            "arm": arm,
                            "seed": seed,
                            "path": off_path,
                            "roles_from": output_path(spec, out, arm, cell, seed, "on"),
                            "args": list(spec["base"])
                            + spec["cells"][cell]
                            + spec["arms"][arm]
                            + world_args
                            + ["--baseline"],
                        }
                    )
                if spec["no_absence"]:
                    for arm in arms:
                        jobs.append(
                            {
                                "kind": "noabs",
                                "cell": cell,
                                "arm": arm,
                                "seed": seed,
                                "path": output_path(spec, out, arm, cell, seed, "noabs"),
                                "args": list(spec["base"])
                                + spec["cells"][cell]
                                + spec["arms"][arm]
                                + world_args
                                + ["--no-absence"],
                            }
                        )
    duplicate = control_duplicate(spec)
    if duplicate:
        controls = {
            (job["cell"], job["seed"]): job
            for job in jobs
            if job["kind"] == "off"
        }
        for job in jobs:
            if job["kind"] != "on" or job["arm"] != duplicate:
                continue
            control = controls.get((job["cell"], job["seed"]))
            if control is None:
                continue
            if _normalised_args(job) == _normalised_args(control):
                job["kind"] = "link"
                job["source"] = control["path"]
    return jobs


def _json(path):
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return None


def output_valid(path, tool):
    row = _json(path)
    if not isinstance(row, dict):
        return False
    if row.get("invalid") is True:
        return False
    if not row.get("sim_version"):
        return False
    if tool == "bench" and not row.get("scenario"):
        return False
    if tool == "campaign" and not row.get("world") and not row.get("mesh"):
        return False
    return True


def pending(spec, jobs):
    """Jobs whose output is absent or invalid. Resume is this function and nothing else."""
    return [
        job
        for job in jobs
        if job.get("kind") != "link" and not output_valid(job["path"], spec["tool"])
    ]


def _store_path(spec):
    value = spec.get("run_store") or os.environ.get("SFPP_RUN_STORE")
    return Path(value) if value else None


def _load_store(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_store(path, store):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(store, indent=1, sort_keys=True) + "\n", encoding="utf-8")


def run_key(manifest, world, job):
    """The run key: sim content stamp, world sha256, normalised args, seed."""
    payload = {
        "sim": manifest.get("content_sha256") or manifest.get("stamp"),
        "world": (world or {}).get("sha256"),
        "args": sorted(str(arg) for arg in job.get("args") or []),
        "seed": job.get("seed"),
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def apply_store(spec, jobs, manifest, world):
    """Turn an on job into a link when the local store already holds its key."""
    path = _store_path(spec)
    if path is None:
        return
    store = _load_store(path)
    for job in jobs:
        if job.get("kind") != "on":
            continue
        source = store.get(run_key(manifest, world, job))
        if source and output_valid(source, spec["tool"]):
            job["kind"] = "link"
            job["source"] = Path(source)
            job["run_key"] = run_key(manifest, world, job)


def record_store(spec, jobs, manifest, world):
    """Record every finished result by its key, for a later campaign or a rerun."""
    path = _store_path(spec)
    if path is None:
        return
    store = _load_store(path)
    for job in jobs:
        # An off job's result depends on the placement it replays (--roles-from), which its args
        # do not carry, so its key cannot stand for it; record on and no-abs results only.
        if job.get("kind") not in ("on", "noabs"):
            continue
        if not output_valid(job["path"], spec["tool"]):
            continue
        store[run_key(manifest, world, job)] = str(job["path"])
    _save_store(path, store)


def materialize_links(spec, jobs):
    """Write each link's target from its source result; a missing source is a failure."""
    failures = []
    for job in jobs:
        if job.get("kind") != "link":
            continue
        target = Path(job["path"])
        source = Path(job["source"])
        if output_valid(target, spec["tool"]):
            continue
        if not output_valid(source, spec["tool"]):
            failures.append(
                {"job": job, "status": 3, "reason": f"link source missing: {source}"}
            )
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        # Copy, never hardlink: the target carries linked_from, and rewriting a shared inode would
        # stamp that field onto the shared off control (or a store entry from an earlier campaign).
        row = _json(source)
        if not isinstance(row, dict):
            target.write_bytes(source.read_bytes())
            continue
        row["linked_from"] = str(source)
        temporary = target.with_name(target.name + ".link-tmp")
        temporary.write_text(json.dumps(row, indent=1) + "\n", encoding="utf-8")
        os.replace(temporary, target)
    return failures


def command_for(spec, snapshot, python, job):
    tool = "sfpp.bench" if spec["tool"] == "bench" else "sfpp.campaign"
    args = [python, "-u", "-m", tool] + job["args"]
    if spec["tool"] == "campaign":
        args += ["--no-charts"]
    args += ["--seed", str(job["seed"]), "--out", str(job["path"])]
    if job["kind"] == "off":
        args += ["--roles-from", str(job["roles_from"])]
    return args


def scoped_command(args, spec, cwd, log):
    """The systemd memory-capped wrapper around one run, or the run itself off systemd."""
    inner = "cd {cwd} && PYTHONHASHSEED=0 exec nice -n 10 timeout -k 30 {timeout} {args}".format(
        cwd=shlex.quote(str(cwd)),
        timeout=int(spec["timeout_s"]),
        args=_string_args(args),
    )
    return [
        "systemd-run",
        "--user",
        "--scope",
        "-q",
        "-p",
        f"MemoryMax={spec['memory_max']}",
        "-p",
        f"MemorySwapMax={spec['memory_swap_max']}",
        "--",
        "bash",
        "-c",
        inner,
    ]


def _process_cpu_s(pid):
    """The child's own CPU seconds, from /proc; None when /proc cannot be read."""
    try:
        text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        fields = text[text.rfind(")") + 2 :].split()
        ticks = os.sysconf("SC_CLK_TCK")
        return (int(fields[11]) + int(fields[12])) / float(ticks)
    except (OSError, ValueError, IndexError):
        return None


def _last_sim_s(path):
    """The last sim_s in the log's progress lines, or None before the first line."""
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - 8192))
            text = handle.read().decode("utf-8", "replace")
    except OSError:
        return None
    for line in reversed(text.splitlines()):
        for part in line.split():
            if part.startswith("sim_s="):
                try:
                    return float(part[6:])
                except ValueError:
                    continue
    return None


def _kill_tree(process):
    try:
        os.killpg(os.getpgid(process.pid), 15)
    except OSError:
        try:
            process.terminate()
        except OSError:
            pass


def job_env():
    """The environment every sim subprocess runs in.

    Python randomises the hash of bytes and strings per process; the SF++ path iterates sets
    and dicts keyed by message hashes (held objects, range members), so two identical damaged
    runs differed. Pin the seed for the child interpreter; it must be in the environment at
    start, not set from inside.
    """
    env = dict(os.environ)
    env["PYTHONHASHSEED"] = "0"
    return env


def run_job(spec, snapshot, python, job, use_systemd=True):
    path = Path(job["path"])
    path.parent.mkdir(parents=True, exist_ok=True)
    log = path.with_suffix(".log")
    args = command_for(spec, snapshot, python, job)
    command = scoped_command(args, spec, snapshot, log) if use_systemd else args
    if job["kind"] == "off" and not Path(job["roles_from"]).exists():
        return {"job": job, "status": 3, "reason": "the on run this control replays is missing"}
    started = time.time()
    stall_cpu_s = float(spec.get("stall_cpu_s") or 0)
    last_sim = None
    last_progress_cpu = 0.0
    reason = None
    status = 0
    with open(log, "w", encoding="utf-8") as handle:
        try:
            process = subprocess.Popen(
                command,
                cwd=None if use_systemd else str(snapshot),
                stdout=handle,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                env=job_env(),
            )
        except OSError as exc:
            handle.write(f"{exc}\n")
            return {"job": job, "status": 127, "seconds": round(time.time() - started, 1)}
        while True:
            code = process.poll()
            if code is not None:
                status = code
                break
            elapsed = time.time() - started
            if elapsed > spec["timeout_s"] + 180:
                _kill_tree(process)
                status = 124
                reason = "TIMEOUT"
                break
            cpu = _process_cpu_s(process.pid)
            sim = _last_sim_s(log)
            if cpu is not None:
                if sim != last_sim:
                    last_sim = sim
                    last_progress_cpu = cpu
                elif stall_cpu_s and cpu - last_progress_cpu > stall_cpu_s:
                    _kill_tree(process)
                    status = 125
                    reason = f"STALLED: no sim progress for {int(stall_cpu_s)} CPU-s"
                    break
            time.sleep(1)
        process.wait()
    if reason:
        with open(log, "a", encoding="utf-8") as handle:
            handle.write(f"{reason}\n")
    return {
        "job": job,
        "status": status,
        "seconds": round(time.time() - started, 1),
        "reason": reason,
    }


def execute(spec, snapshot, python, jobs, use_systemd=True, progress=None):
    """Run the pending jobs, at most `parallel` at once. The first failure stops the campaign."""
    results = []
    pending = list(jobs)
    failed = False
    with ThreadPoolExecutor(max_workers=spec["parallel"]) as pool:
        running = {}
        finished_on = {}
        while (pending or running) and not failed:
            deferred = []
            while pending and len(running) < spec["parallel"] and not failed:
                job = pending.pop(0)
                if job["kind"] == "off":
                    dependency = str(job["roles_from"])
                    if dependency not in finished_on:
                        deferred.append(job)
                        continue
                    if not finished_on[dependency]:
                        outcome = {
                            "job": job,
                            "status": 3,
                            "reason": "the on run this control replays failed",
                        }
                        results.append(outcome)
                        if progress:
                            progress(outcome)
                        failed = True
                        break
                running[pool.submit(run_job, spec, snapshot, python, job, use_systemd)] = job
            pending[0:0] = deferred
            if not running:
                if deferred and not failed:
                    for job in deferred:
                        outcome = {
                            "job": job,
                            "status": 3,
                            "reason": "the on run this control replays is missing",
                        }
                        results.append(outcome)
                        if progress:
                            progress(outcome)
                    failed = True
                break
            done, _ = wait(running, return_when=FIRST_COMPLETED)
            for future in done:
                outcome = future.result()
                job = running.pop(future)
                results.append(outcome)
                if job["kind"] == "on":
                    finished_on[str(job["path"])] = outcome.get("status") == 0
                if progress:
                    progress(outcome)
                if outcome.get("status") != 0:
                    failed = True
            if failed:
                pending.clear()
                print("first failure stops the campaign", flush=True)
    return results


# ---- metrics, rule and summary --------------------------------------------------------------


def _number(value):
    return value if isinstance(value, (int, float)) else None


def metrics_of(result):
    """The named metrics a rule and a chart can read, from a bench result or a campaign report."""
    card = result.get("scorecard") or {}
    traffic = result.get("traffic") or {}
    # A bench result keeps the delivery marker in `baseline`; the report's dict is beside it.
    baseline = result.get("report_baseline")
    if not isinstance(baseline, dict):
        baseline = result.get("baseline") if isinstance(result.get("baseline"), dict) else {}
    d19 = result.get("d19") or {}
    sfpp = result.get("sfpp") or {}
    air = (card.get("airtime") or {}).get("per_node") or {}
    sfpp_s = air.get("sfpp_s")
    sfpp_off = result.get("sfpp_enabled") is False
    # A campaign run carries the SF++ airtime under `sfpp`, not the scorecard's per-node list.
    if sfpp_off:
        airtime = None
    elif sfpp_s:
        airtime = sum(sfpp_s)
    else:
        airtime_ms = sfpp.get("sr_airtime_ms")
        if airtime_ms is None:
            airtime_ms = result.get("sr_airtime_ms")
        airtime = (airtime_ms or 0) / 1000.0
    share = ((card.get("sfpp_share") or {}).get("run") or {}).get("airtime_share")
    if share is None and not sfpp_off:
        share = sfpp.get("sr_airtime_share")
    session = card.get("session_catchup") or []
    taus = [row.get("tau_90_s") for row in session if _number(row.get("tau_90_s")) is not None]
    lag = ((card.get("repair_lag") or {}).get("packet") or {}).get("p90_s")
    bonus = card.get("overhearing_bonus") or {}
    per_text = bonus.get("nodes_per_text") or {}
    counters = result.get("counters") or {}
    history = result.get("text_history") or {}
    second = result.get("second_channel") or {}
    position = ((result.get("by_class") or {}).get("position") or {})
    hearing = position if "archive_heard_share" in position else {}
    receivers = hearing.get("archive_receivers_per_packet") or {}
    snr = hearing.get("archive_snr") or {}
    hop_counts = hearing.get("archive_hop_counts") or {}
    hop_total = sum(hop_counts.values()) if hop_counts else 0
    originated_position = (traffic.get("originated") or {}).get("position")
    floor_suppressed = traffic.get("position_floor_suppressed")
    on_air_sends = (
        originated_position - floor_suppressed
        if originated_position is not None and floor_suppressed is not None
        else None
    )
    if on_air_sends is not None and on_air_sends > 0 and originated_position:
        # The archive share/mean divide by originated attempts, including the stationary-floor
        # suppressions. Divide by the sends that reached the air instead, so the hearing is
        # comparable with the floor-off observed/reference runs.
        scale = originated_position / on_air_sends
        heard_on_air = (hearing.get("archive_heard_share") or 0.0) * scale
        recv_on_air = (receivers.get("mean") or 0.0) * scale
    else:
        heard_on_air = hearing.get("archive_heard_share")
        recv_on_air = receivers.get("mean")

    def counter(name):
        value = sfpp.get(name)
        return counters.get(name) if value is None else value

    by_kind = traffic.get("airtime_by_kind") or {}
    scorecard_kinds = (card.get("airtime") or {}).get("by_kind_s") or {}
    out = {
        "channel_b_util_p50": (second.get("node_channel_util_percent") or {}).get("median"),
        "channel_b_util_p90": (second.get("node_channel_util_percent") or {}).get("p90"),
        "channel_b_tau90_s": second.get("tau90_s"),
        "channel_b_frames": second.get("frames"),
        "channel_b_away_seconds": second.get("away_seconds_total"),
        "channel_b_cache_completeness": (second.get("cache_audience") or {}).get("completeness"),
        "channel_b_client_sessions": (second.get("client_sessions") or {}).get("count"),
        "channel_b_client_sessions_per_client_hour": (
            second.get("client_sessions") or {}).get("per_client_hour"),
        "channel_b_away_missed_packets": (
            second.get("client_sessions") or {}).get("away_missed_packets"),
        "channel_b_client_session_tau90_s": second.get("client_session_tau90_s"),
        "channel_b_gap_pull_sessions": (
            second.get("client_sessions") or {}).get("gap_pull_sessions"),
        "text_history_p50": history.get("p50"),
        "text_history_bottom_fifth": history.get("bottom_fifth_mean"),
        "text_history_far_fifth": history.get("far_fifth_mean"),
        "text_history_bottom_degree": (history.get("bottom_fifth") or {}).get("degree"),
        "text_history_bottom_presence": (history.get("bottom_fifth") or {}).get("presence"),
        "text_history_bottom_hops": (history.get("bottom_fifth") or {}).get("archive_hops_p50"),
        "text_history_bottom_hops_p90": (history.get("bottom_fifth") or {}).get("archive_hops_p90"),
        "text_history_far_degree": (history.get("far_fifth") or {}).get("degree"),
        "text_history_far_presence": (history.get("far_fifth") or {}).get("presence"),
        "text_history_far_hops": (history.get("far_fifth") or {}).get("archive_hops_p50"),
        "text_history_far_hops_p90": (history.get("far_fifth") or {}).get("archive_hops_p90"),
        "text_history_bottom_ring": (history.get("bottom_fifth") or {}).get("ring_share"),
        "text_history_far_ring": (history.get("far_fifth") or {}).get("ring_share"),
        "sfpp_airtime_s": round(airtime, 3) if airtime is not None else None,
        "m18_airtime_share": None if sfpp_off else share,
        "m13_tau90_s": None if sfpp_off else (round(sum(taus) / len(taus), 3) if taus else None),
        "m16_p90_s": None if sfpp_off else lag,
        "m22_p50_nodes_per_text": None if sfpp_off else per_text.get("median"),
        "m14_texts_reached": None if sfpp_off else bonus.get("texts_reached"),
        "serve_once_refusals": None if sfpp_off else sfpp.get("serve_once_skipped"),
        "item_retries": None if sfpp_off else sfpp.get("item_retries"),
        "airtime_ms": traffic.get("airtime_ms"),
        "manual_requests": (result.get("manual_catchup") or {}).get("requests"),
        "manual_served_frames": (result.get("manual_catchup") or {}).get("served_frames"),
        "manual_served_objects": (result.get("manual_catchup") or {}).get("served_objects"),
        "manual_neighbours_filed": (result.get("manual_catchup") or {}).get("neighbours_filed"),
        "manual_holes_closed": (result.get("manual_catchup") or {}).get("holes_closed"),
        "manual_airtime_s": (result.get("manual_catchup") or {}).get("airtime_s"),
        "m11_busiest_node_channel_util_p90": d19.get("busiest_node_channel_util_p90"),
        "delivery_ratio": baseline.get("text_on_air_mean"),
        "reach_per_text": baseline.get("text_reception_mean"),
        "reach_ceiling": baseline.get("reach_ceiling_mean"),
        "channel_utilisation": traffic.get("channel_utilisation"),
        "busiest_node_util_p90": d19.get("busiest_node_channel_util_p90"),
        "busiest_node_index": d19.get("busiest_node_index"),
        "busiest_node_degree": d19.get("busiest_node_degree"),
        "busiest_node_role": d19.get("busiest_node_role"),
        "node_util_p50": (traffic.get("node_channel_util_percent") or {}).get("median"),
        "node_util_p90": (traffic.get("node_channel_util_percent") or {}).get("p90"),
        "node_util_max": (traffic.get("node_channel_util_percent") or {}).get("max"),
        "node_util_over_25_share": traffic.get("node_util_over_25_share"),
        "router_util_p50": (traffic.get("router_channel_util_percent") or {}).get("median"),
        "router_util_p90": (traffic.get("router_channel_util_percent") or {}).get("p90"),
        "router_util_over_25_share": traffic.get("router_util_over_25_share"),
        "router_node_util_over_25_median": (traffic.get("router_node_util_over_25_share") or {}).get("median"),
        "router_node_util_over_25_p90": (traffic.get("router_node_util_over_25_share") or {}).get("p90"),
        "router_node_util_over_25_max": (traffic.get("router_node_util_over_25_share") or {}).get("max"),
        "collisions": traffic.get("lost_to_collision"),
        "relays": traffic.get("rebroadcasts"),
        "airtime_text_s": by_kind.get("text"),
        "airtime_position_s": by_kind.get("position"),
        "airtime_telemetry_s": by_kind.get("telemetry"),
        # The position-class archive hearing shape the loss fit reads, per job.
        "hearing_heard_share": hearing.get("archive_heard_share"),
        "observer_heard_share_training": position.get("observer_training_heard_share"),
        "observer_share_p50": (
            (position.get("observer_training_share_dist") or {}).get("median")),
        "observer_share_min": (
            (position.get("observer_training_share_dist") or {}).get("min")),
        "observer_heard_share_holdout": position.get("observer_holdout_heard_share"),
        "observer_conditioned_packets": position.get("observer_conditioned_packets"),
        "observer_receivers_per_packet": (
            (position.get("observer_receivers_per_packet") or {}).get("mean")
        ),
        "observer_snr_median": (position.get("observer_snr") or {}).get("median"),
        "observer_direct_success_by_snr": position.get("observer_direct_success_by_snr"),
        "observer_direct_success_by_snr_table": position.get(
            "observer_direct_success_by_snr_table"),
        "hearing_receivers_mean": receivers.get("mean"),
        "hearing_receivers_p50": receivers.get("median"),
        "hearing_receivers_p90": receivers.get("p90"),
        "hearing_position_sends": on_air_sends,
        "hearing_heard_share_on_air": heard_on_air,
        "hearing_receivers_mean_on_air": recv_on_air,
        "hearing_snr_p10_db": snr.get("p10"),
        "hearing_snr_p50_db": snr.get("median"),
        "hearing_snr_p90_db": snr.get("p90"),
        **{
            f"hearing_hops_{hop}_pct": (
                round(100.0 * hop_counts.get(str(hop), 0) / hop_total, 4)
                if hop_total
                else None
            )
            for hop in range(8)
        },
        # Gate-retry spacing: output only. The bound is delayed-then-close airtime over
        # position plus telemetry airtime.
        "delayed_sends": traffic.get("delayed_sends"),
        "retry_attempts": traffic.get("retry_attempts"),
        "delayed_then_close_sends": traffic.get("delayed_then_close_sends"),
        "delayed_then_close_bytes": traffic.get("delayed_then_close_bytes"),
        "delayed_then_close_airtime_ms": traffic.get("delayed_then_close_airtime_ms"),
        "retry_pending_at_end": traffic.get("retry_pending_at_end"),
        "max_retry_wait_s": traffic.get("max_retry_wait_s"),
        "gate_retry_known_error_bound": traffic.get("gate_retry_known_error_bound"),
        # Adverts alone, not all SF++ traffic: a cadence switch spends this and the rest of the
        # protocol is the cost it has to keep paying.
        "advert_airtime_s": scorecard_kinds.get("sr:advert"),
        # Windowing and fallback cost, so a practicality rule can see a doomed decode rather than
        # only its downstream repair time.
        "whole_window_skips": result.get("whole_window_skips"),
        "whole_window_failures": result.get("whole_window_failures"),
        "range_requests": result.get("range_requests", sfpp.get("range_requests")),
        # Liveness: an arm whose fallback never ran must not pass its rule (the paged listing
        # sends window enum requests, the range arm sends range probes).
        "enum_requests": sfpp.get("enum_requests"),
        "range_replies": result.get("range_replies", sfpp.get("range_replies")),
        "range_splits": result.get("range_splits"),
        "range_decode_failures": result.get("range_decode_failures"),
        "range_largest_c": result.get("range_largest_c"),
        "request_adverts": sfpp.get("request_adverts"),
        "request_advert_serves": sfpp.get("request_advert_serves"),
        "request_advert_fallbacks": sfpp.get("request_advert_fallbacks"),
        "request_advert_frames": sfpp.get("request_advert_frames"),
        "reply_seq_frames": sfpp.get("reply_seq_frames"),
        "reply_seq_gap_reasks": sfpp.get("reply_seq_gap_reasks"),
        "reply_seq_early_finishes": sfpp.get("reply_seq_early_finishes"),
        "duplicate_item_requests": result.get(
            "duplicate_item_requests", sfpp.get("duplicate_item_requests")
        ),
        "item_retries": sfpp.get("item_retries"),
        "resend_missing_only": sfpp.get("resend_missing_only"),
        "overheard_recheck": sfpp.get("overheard_recheck"),
        "queue_busy_advert": sfpp.get("queue_busy_advert"),
        "retry_jitter_draws": (
            sum(
                int(row.get("retry_jitter_draws") or 0)
                for row in (result.get("hole_ledger") or {}).values()
                if isinstance(row, dict)
            )
            if result.get("hole_ledger")
            else None
        ),
        # Liveness counters: an arm whose switch never fires must not pass its rule.
        "relay_dedupe_dropped": counter("relay_dedupe_dropped"),
        "hop_by_reach_frames": counter("hop_by_reach_frames"),
        "reply_hop_limited_frames": counter("reply_hop_limited_frames"),
        "broadcast_item_frames": counter("broadcast_item_frames"),
        "serve_peer_capped": counter("serve_peer_capped"),
        "range_listings_sent": counter("range_listings_sent"),
        "range_listing_replies": counter("range_listing_replies"),
        "range_listing_frames": counter("range_listing_frames"),
        "range_listing_holes": counter("range_listing_holes"),
        "doomed_decode_skips": counter("doomed_decode_skips"),
    }
    fallback = result.get("fallback") or {}
    for name in ("calls", "requests", "replies", "frames", "bytes", "round_trips", "stages", "decoded", "listed"):
        out[f"fallback_{name}"] = fallback.get(name)
    latency = result.get("delivery_latency_ms") or {}
    out["latency_p50_s"] = (
        round(latency["median"] / 1000.0, 3) if _number(latency.get("median")) else None
    )
    out["latency_p90_s"] = (
        round(latency["p90"] / 1000.0, 3) if _number(latency.get("p90")) else None
    )
    # When an object reached one archive and another first asked for it. --track-detection
    # records it; it is the metric a quieter advert cadence can spend.
    detection = result.get("detection_latency") or {}
    out["detection_pairs"] = detection.get("pairs")
    out["detection_p50_s"] = detection.get("p50_s")
    out["detection_p90_s"] = detection.get("p90_s")
    for key, value in by_kind.items():
        out.setdefault(f"airtime_{key}_s", value)
    # The class arms carry a by-class table; a text-only run has none and these stay absent.
    for kind, row in (result.get("by_class") or {}).items():
        if not isinstance(row, dict):
            continue
        out[f"{kind}_airtime_s"] = row.get("airtime_s")
        out[f"{kind}_archived"] = row.get("archived")
        repair = row.get("repair") or {}
        out[f"{kind}_repair_p90_s"] = repair.get("p90_s")
    for kind, rows in (card.get("class_session_catchup") or {}).items():
        taus = [
            row.get("tau_90_s")
            for row in rows
            if _number(row.get("tau_90_s")) is not None
        ]
        out[f"{kind}_m13_tau90_s"] = (
            round(sum(taus) / len(taus), 3) if taus else None
        )
    for class_name in ("position", "telemetry", "nodeinfo", "text"):
        cls = (result.get("by_class") or {}).get(class_name) or {}
        out[f"observer_{class_name}_heard_share_training"] = cls.get(
            "observer_training_heard_share")
        out[f"observer_{class_name}_heard_share_holdout"] = cls.get(
            "observer_holdout_heard_share")
        out[f"observer_{class_name}_conditioned_packets"] = cls.get(
            "observer_conditioned_packets")
        out[f"observer_{class_name}_receivers_per_packet"] = (
            cls.get("observer_receivers_per_packet") or {}).get("mean")
        out[f"observer_{class_name}_snr_median"] = (
            cls.get("observer_snr") or {}).get("median")
        out[f"observer_{class_name}_direct_success_by_snr"] = cls.get(
            "observer_direct_success_by_snr")
        out[f"observer_{class_name}_direct_success_by_snr_table"] = cls.get(
            "observer_direct_success_by_snr_table")
    client = result.get("client") or {}
    m23 = client.get("m23") or {}
    out["m23_tau90_s"] = m23.get("tau90_s")
    out["m23_completeness"] = m23.get("completeness")
    for key in (
        "sessions", "sessions_total", "sessions_nonempty", "missing_pairs",
        "held_pairs", "sessions_reaching_50", "sessions_reaching_90",
        "sessions_reaching_100", "censored_sessions", "tau50_s",
        "tau90_denominator", "tau100_s", "completeness_denominator",
        "completeness_all_pairs", "tau90_summary",
    ):
        target = "m23_sessions" if key == "sessions" else f"m23_{key}"
        out[target] = m23.get(key)
    for kind in ("position", "telemetry", "nodeinfo"):
        class_tau = out.get(f"{kind}_m13_tau90_s")
        text_tau = out.get("m13_tau90_s")
        if class_tau is not None and text_tau:
            out[f"{kind}_m13_over_text"] = round(class_tau / text_tau - 1.0, 4)
    return out


def pooled(results):
    """Mean of every numeric metric over a set of results."""
    rows = [metrics_of(result) for result in results]
    out = {}
    for key in sorted({key for row in rows for key in row}):
        values = [row[key] for row in rows if _number(row.get(key)) is not None]
        out[key] = round(sum(values) / len(values), 6) if values else None
    out["n"] = len(rows)
    return out


def group_results(directory):
    """Finished on results under one arm directory, by cell."""
    groups = {}
    directory = Path(directory)
    if not directory.is_dir():
        return groups
    for path in sorted(directory.glob("*.json")):
        row = _json(path)
        if not isinstance(row, dict) or not SC.looks_like_result(row):
            continue
        if row.get("baseline") is True:
            continue
        if str(path.name).endswith("-noabs.json"):
            continue
        match = re.match(r"(.+?)__s\d+(?:-noabs)?$", path.stem)
        cell = match.group(1) if match else (row.get("cell") or path.stem)
        groups.setdefault(cell, []).append(row)
    return groups


def cell_means(spec, out):
    """cell -> arm -> pooled metrics, over every finished on result."""
    means = {}
    for arm in spec["arms"]:
        for cell, results in group_results(out / arm).items():
            means.setdefault(cell, {})[arm] = pooled(results)
    return means


def cell_signatures(spec, out):
    """cell -> arm -> seed -> metrics, for the rule's liveness check."""
    signatures = {}
    for arm in spec["arms"]:
        for cell, results in group_results(out / arm).items():
            for row in results:
                seed = row.get("seed")
                if seed is None:
                    continue
                signatures.setdefault(cell, {}).setdefault(arm, {})[seed] = metrics_of(row)
    return signatures


def _identical_on_every_seed(signatures, cell, arm, baseline):
    """True when the arm and the baseline agree on every shared seed for every metric."""
    cell_sigs = (signatures or {}).get(cell) or {}
    arm_sigs = cell_sigs.get(arm) or {}
    base_sigs = cell_sigs.get(baseline) or {}
    seeds = set(arm_sigs) & set(base_sigs)
    return bool(seeds) and all(arm_sigs[seed] == base_sigs[seed] for seed in seeds)


def _condition_ok(condition, base, value):
    lower_better = condition.get("lower_is_better", True)
    # A guard the run did not record cannot pass: a missing metric is not evidence that it held.
    if value is None:
        return False
    # A ceiling/floor is read off the arm alone; it needs no baseline value.
    if "at_most" in condition:
        return value <= float(condition["at_most"])
    if "at_least" in condition:
        return value >= float(condition["at_least"])
    if base is None:
        return False
    if "drop_at_least" in condition:
        return base > 0 and (1.0 - value / base) >= float(condition["drop_at_least"])
    if "within_points" in condition:
        worse = value > base if lower_better else value < base
        return (not worse) or abs(value - base) <= float(condition["within_points"])
    if "within" in condition:
        if base == 0:
            return True
        change = value / base - 1.0
        worse = change > 0 if lower_better else change < 0
        return (not worse) or abs(change) <= float(condition["within"])
    if "no_worse" in condition:
        return value <= base if lower_better else value >= base
    raise SpecError(f"unknown rule condition {condition!r}")


def _absolute(condition):
    """A ceiling or floor is read off the arm alone; a relative condition needs the baseline."""
    return isinstance(condition, dict) and (
        "at_most" in condition or "at_least" in condition
    )


def apply_rule(rule, means, signatures=None):
    """Apply a pre-registered rule per cell, returning one decision per cell.

    A missing metric is not a failed condition: when no step passes and a metric the rule needs
    was absent, the cell gets no verdict rather than the default arm.
    """
    baseline = rule.get("baseline") or next(iter(means.get(next(iter(means), ""), {})), None)
    higher = set(rule.get("higher_is_better") or HIGHER_IS_BETTER)
    default = rule.get("default")
    decisions = []
    for cell in sorted(means):
        arms = means[cell]
        if baseline not in arms:
            decisions.append({"cell": cell, "decision": None, "reason": f"no {baseline} arm"})
            continue
        base = arms[baseline]
        chosen = None
        reason = None
        missing = []
        for step in rule.get("decisions") or []:
            arm = step.get("choose")
            if arm not in arms:
                continue
            conditions = step.get("when") or {}
            ok = True
            failed = None
            step_missing = []
            for metric in step.get("require") or rule.get("require") or []:
                if arms[arm].get(metric) is None:
                    ok = False
                    failed = f"{metric} missing"
                    step_missing.append(f"{arm}.{metric}")
                    break
            for metric, condition in conditions.items():
                if not ok:
                    break
                if metric == "no_worse":
                    names = list(condition)
                    absolute = False
                else:
                    names = [metric]
                    absolute = _absolute(condition)
                for name in names:
                    if arms[arm].get(name) is None:
                        ok = False
                        failed = f"{name} missing"
                        step_missing.append(f"{arm}.{name}")
                    elif not absolute and base.get(name) is None:
                        ok = False
                        failed = f"{name} missing in {baseline}"
                        step_missing.append(f"{baseline}.{name}")
                if not ok:
                    break
                if metric == "no_worse":
                    for name in names:
                        lower = name not in higher
                        if not _condition_ok(
                            {"no_worse": True, "lower_is_better": lower},
                            base.get(name),
                            arms[arm].get(name),
                        ):
                            ok = False
                            failed = name
                            break
                    if not ok:
                        break
                    continue
                lower = metric not in higher
                cond = dict(condition)
                cond["lower_is_better"] = lower
                if not _condition_ok(cond, base.get(metric), arms[arm].get(metric)):
                    ok = False
                    failed = metric
                    break
            if ok and signatures is not None and _identical_on_every_seed(
                signatures, cell, arm, baseline
            ):
                # An arm that repeats the baseline on every seed is not a result; a rule must
                # not choose it on a no-worse guard that passes trivially.
                ok = False
                failed = f"identical to {baseline} on every seed"
            missing.extend(step_missing)
            if ok:
                chosen = arm
                break
            reason = f"{arm} failed {failed}"
        if chosen is None and missing:
            chosen = None
            reason = "no verdict: missing " + ", ".join(dict.fromkeys(missing))
        elif chosen is None:
            chosen = default or baseline
            reason = reason or "no arm passed the rule"
        decisions.append({"cell": cell, "decision": chosen, "reason": reason})
    return decisions


OUTCOME_SECTIONS = (
    "sfpp",
    "scorecard",
    "traffic",
    "baseline",
    "d19",
    "delivery_latency_ms",
    "mesh",
)


def outcome_signature(result):
    """What two arms must differ on: the outcome sections, never the flag echoes."""
    return json.dumps(
        {key: result.get(key) for key in OUTCOME_SECTIONS},
        sort_keys=True,
        default=str,
    )


def identical_arms(results):
    """Pairs of differently named arms whose outcome sections are byte-identical."""
    by_signature = {}
    for arm, result in results.items():
        by_signature.setdefault(outcome_signature(result), []).append(arm)
    return [arms for arms in by_signature.values() if len(arms) > 1]


# ---- charts ---------------------------------------------------------------------------------


def render_charts(spec, means, out):
    """One SVG per headline metric: named cells on x, one line per arm."""
    directory = Path(out) / "figures"
    directory.mkdir(parents=True, exist_ok=True)
    cells = list(spec["cells"])
    written = []
    for metric, title, _unit in HEADLINE:
        series = {}
        top = 0.0
        for arm in spec["arms"]:
            points = []
            for index, cell in enumerate(cells):
                value = ((means.get(cell) or {}).get(arm) or {}).get(metric)
                points.append((index, value))
                if _number(value):
                    top = max(top, float(value))
            series[arm] = points
        if not any(value is not None for points in series.values() for _, value in points):
            continue
        panel = AC.Panel(0, title, cells, lo=0.0, hi=top * 1.1 or 1.0, nice=True)
        panel.frame()
        colours = (AC.INK, AC.ACCENT, AC.COOL, AC.WARN, "#5A7D4F", "#7D5A8A")
        for index, (arm, points) in enumerate(series.items()):
            colour = colours[index % len(colours)]
            AC._series_line(panel, points, colour)
            panel.text(
                panel.plot_left + panel.plot_width - 4,
                panel.y(points[-1][1]) - 4 if points and points[-1][1] is not None else AC.PAD_T,
                arm,
                size=8,
                fill=colour,
                anchor="end",
            )
        footer = f"{spec['name']} · {spec['question']} · load increases to the right"
        doc = AC._document([panel], title, footer)
        path = directory / f"{metric}.svg"
        path.write_text(doc, encoding="utf-8")
        written.append(path)
    return written


# ---- summary and events ---------------------------------------------------------------------


def _mean_table(means):
    lines = ["| cell | arm | delivery | reach | p50 s | p90 s | util | collisions |", "|---|---|---|---|---|---|---|---|"]
    for cell in sorted(means):
        for arm in sorted(means[cell]):
            row = means[cell][arm]
            def fmt(key, places=3):
                value = row.get(key)
                return "-" if value is None else f"{value:.{places}f}"
            lines.append(
                f"| {cell} | {arm} | {fmt('delivery_ratio')} | {fmt('reach_per_text')} | "
                f"{fmt('latency_p50_s', 1)} | {fmt('latency_p90_s', 1)} | "
                f"{fmt('channel_utilisation')} | {row.get('collisions', '-')} |"
            )
    return "\n".join(lines)


def write_summary(spec, out, manifest, means, decisions, paired_paths, failures, charts):
    summary = {
        "schema": "sfpp-campaign-summary-v1",
        "campaign": spec["name"],
        "question": spec["question"],
        "manifest": manifest,
        "metrics": means,
        "paired": [str(path) for path in paired_paths],
        "decision": decisions,
        "failures": failures,
        "charts": [str(path) for path in charts],
    }
    (Path(out) / "summary.json").write_text(
        json.dumps(summary, indent=2, default=str) + "\n", encoding="utf-8"
    )
    lines = [
        f"# {spec['name']}",
        "",
        spec["question"],
        "",
        f"commit {manifest['short_sha']} · world {manifest['world']['name']} "
        f"{manifest['world'].get('sha256') or ''} · spec {manifest['spec_sha256'][:12]}",
        "",
        _mean_table(means),
    ]
    if decisions:
        lines.extend(["", "## Decision", ""])
        for row in decisions:
            lines.append(f"- {row['cell']}: {row['decision']} ({row.get('reason') or '-'})")
    if failures:
        lines.extend(["", "## Failures", ""])
        for row in failures:
            lines.append(f"- {row['job']['kind']} {row['job']['cell']} {row['job']['arm']} "
                         f"seed {row['job']['seed']}: {row.get('reason') or row['status']}")
    (Path(out) / "summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return summary


def events_line(path, text):
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(f"{datetime.now(timezone.utc).isoformat()} {text}\n")
    except OSError:
        pass


# ---- the command ----------------------------------------------------------------------------


def _out_dir(spec, commit):
    template = os.path.expandvars(os.path.expanduser(str(spec["output"])))
    rendered = template.format(sha=commit[:7], commit=commit)
    return Path(rendered)


def _progress(outcome):
    job = outcome["job"]
    status = outcome.get("status")
    mark = "ok" if status == 0 else f"FAIL {status}"
    print(f"{mark:8} {job['kind']:5} {job['cell']} {job['arm']} s{job['seed']:02d}", flush=True)


def _uses_warmup(spec):
    groups = [spec.get("base") or []] + list((spec.get("cells") or {}).values()) \
        + list((spec.get("arms") or {}).values())
    for args in groups:
        args = list(args or [])
        for index, arg in enumerate(args[:-1]):
            if arg == "--warmup-hours" and float(args[index + 1]) > 0.0:
                return True
    return False


def preflight_cell_args(spec, cell_args, hours):
    """A cell's arguments for the short trial run; a warm-up is inside --hours, so it shrinks too."""
    extra = ["--hours", str(hours)]
    if _uses_warmup(spec):
        extra += ["--warmup-hours", str(hours / 2.0)]
    return list(cell_args) + extra


def preflight(spec, snapshot, python, use_systemd=True, hours=0.1):
    """Run every cell and arm for a few simulated minutes before the matrix starts.

    This is the check the campaign matrix lacked: an injected arm (the no-SF++ control) inherits
    the spec's base arguments, so an archive-only argument would not fail until a matrix job ran.
    """
    trial = copy.deepcopy(spec)
    trial["seeds"] = [trial["seeds"][0]]
    trial["paired"] = False
    trial["no_absence"] = False
    for cell in list(trial["cells"]):
        trial["cells"][cell] = preflight_cell_args(spec, trial["cells"][cell], hours)
    world, world_args = world_identity(
        trial, snapshot if trial.get("world") == "reference" else None
    )
    out = Path(tempfile.mkdtemp(prefix="sfpp-preflight-"))
    jobs = [job for job in plan(trial, out, "preflight", world_args) if job["kind"] == "on"]
    outcomes = execute(
        trial, snapshot, python, jobs, use_systemd=use_systemd, progress=_progress
    )
    failures = [row for row in outcomes if row.get("status") != 0]
    for row in failures:
        job = row["job"]
        print(
            f"preflight failed {job['cell']} {job['arm']} seed {job['seed']}: "
            f"{row.get('reason') or row.get('status')}",
            flush=True,
        )
    return failures


def run_main(argv=None):
    parser = argparse.ArgumentParser(prog="sfpp.runner", description=__doc__.splitlines()[0])
    parser.add_argument("spec", nargs="?", help="JSON or YAML campaign spec")
    parser.add_argument("--spec", dest="spec_option", help="the spec, when positional is omitted")
    parser.add_argument("--repo", default=str(Path(__file__).resolve().parents[1]))
    parser.add_argument("--dry-run", action="store_true", help="one seed, one cell, every arm; fail on identical arms")
    parser.add_argument("--plan", action="store_true", help="print the jobs and do not run them")
    parser.add_argument(
        "--preflight",
        action="store_true",
        help="run one short seed of every cell and arm, injected arms included, and fail on error",
    )
    parser.add_argument(
        "--no-run",
        action="store_true",
        help="collate existing results only; a pending job fails the run",
    )
    parser.add_argument("--allow-dirty", action="store_true")
    parser.add_argument("--no-systemd", action="store_true")
    parser.add_argument("--no-view", action="store_true", help="do not write campaign-results.json")
    parser.add_argument("--cell", help="with --dry-run, use this cell instead of the first")
    parser.add_argument("--out", help="override the spec's output directory")
    parser.add_argument("--python", default=sys.executable)
    args = parser.parse_args(argv)

    spec_path = args.spec or args.spec_option or DEFAULT_SPEC
    spec = normalize(load_spec(spec_path))
    if args.allow_dirty:
        spec["allow_dirty"] = True
    if args.dry_run:
        validate_roles(spec)
        if args.cell:
            if args.cell not in spec["cells"]:
                raise SpecError(f"unknown cell {args.cell!r}")
            spec["cells"] = {args.cell: spec["cells"][args.cell]}
        else:
            spec["cells"] = {next(iter(spec["cells"])): next(iter(spec["cells"].values()))}
        spec["seeds"] = spec["seeds"][:1]
        spec["paired"] = False
        spec["no_absence"] = False

    repo = Path(args.repo).resolve()
    snapshot, commit = snapshot_repo(
        repo, spec["commit"], spec["snapshot_root"], spec["allow_dirty"]
    )
    world, world_args = world_identity(spec, snapshot if spec.get("world") == "reference" else None)
    out = Path(args.out) if args.out else _out_dir(spec, commit)

    if args.preflight or args.dry_run:
        full = normalize(load_spec(spec_path))
        if args.allow_dirty:
            full["allow_dirty"] = True
        if preflight(full, snapshot, args.python, not args.no_systemd):
            return 1
        if args.preflight:
            return 0

    manifest = write_manifest(out / "manifest.json", spec, commit, world, snapshot)
    # The spec travels with the results so the page can be rebuilt from this directory alone.
    (Path(out) / "spec.json").write_text(json.dumps(spec, indent=2) + "\n", encoding="utf-8")
    all_jobs = plan(spec, out, commit, world_args)
    apply_store(spec, all_jobs, manifest, world)
    link_failures = materialize_links(spec, all_jobs) if args.no_run else []
    jobs = pending(spec, all_jobs)
    print(f"{spec['name']}: {len(jobs)} pending jobs, world {world['name']}, snapshot {snapshot}")
    if args.plan:
        for job in jobs:
            print(f"  {job['kind']:5} {job['cell']} {job['arm']} s{job['seed']:02d} -> {job['path']}")
        return 0

    if not jobs and not (out / "summary.json").exists():
        print("everything is already finished")
    if args.no_run and (jobs or link_failures):
        failures = link_failures + [
            {"job": job, "status": 3, "reason": "no result artifact for this job"}
            for job in jobs
        ]
        for job in jobs:
            print(
                f"missing {job['kind']} {job['cell']} {job['arm']} "
                f"seed {job['seed']:02d}: {job['path']}",
                flush=True,
            )
        means = cell_means(spec, out)
        decisions = apply_rule(spec["rule"], means, signatures=cell_signatures(spec, out)) if spec.get("rule") else []
        write_summary(spec, out, manifest, means, decisions, [], failures, [])
        print(f"{len(jobs)} missing job(s); no verdict", file=sys.stderr)
        return 2
    try:
        build_decoder(snapshot, args.python, spec["allow_python_decoder"])
    except SpecError as exc:
        events_line(spec["events"], f"{spec['name']} FAILED decoder {exc}")
        raise
    failures = []
    if jobs:
        outcomes = execute(
            spec, snapshot, args.python, jobs,
            use_systemd=not args.no_systemd, progress=_progress,
        )
        failures = [row for row in outcomes if row.get("status") != 0]
    failures += materialize_links(spec, all_jobs)
    record_store(spec, all_jobs, manifest, world)

    paired_paths = []
    if spec["paired"]:
        # The off control is one run per cell and seed, so it is copied into every arm directory
        # before the pair is read; scorecard pairs by the result's own identity, not its name.
        for arm in spec["arms"]:
            for off in (out / "off").glob("*.json") if (out / "off").is_dir() else []:
                target = out / arm / off.name
                if not target.exists():
                    try:
                        os.link(off, target)
                    except OSError:
                        target.write_bytes(off.read_bytes())
        for arm in spec["arms"]:
            directory = out / arm
            if not directory.is_dir():
                continue
            target = directory / "paired.json"
            result = subprocess.run(
                [args.python, "-m", "sfpp.scorecard", "paired", str(directory), "--json", str(target)],
                cwd=str(snapshot),
                capture_output=True,
                text=True,
                env=job_env(),
            )
            if result.returncode:
                failures.append({"job": {"kind": "scorecard", "cell": "-", "arm": arm, "seed": "-"},
                                 "status": result.returncode, "reason": result.stderr.strip()})
            else:
                paired_paths.append(target)

    means = cell_means(spec, out)
    decisions = apply_rule(spec["rule"], means, signatures=cell_signatures(spec, out)) if spec.get("rule") else []

    if args.dry_run:
        seed = spec["seeds"][0]
        cell = next(iter(spec["cells"]))
        same = {}
        for arm in spec["arms"]:
            row = _json(output_path(spec, out, arm, cell, seed, "on"))
            if isinstance(row, dict):
                same[arm] = row
        clashes = identical_arms(same)
        if clashes:
            message = "; ".join(", ".join(group) for group in clashes)
            failures.append({"job": {"kind": "dry-run", "cell": cell, "arm": "-", "seed": seed},
                             "status": 1, "reason": f"identical arms: {message}"})
            print(f"DRY RUN FAILED: identical arms: {message}", file=sys.stderr)
            events_line(spec["events"], f"{spec['name']} FAILED identical-arms {message}")
            write_summary(spec, out, manifest, means, decisions, paired_paths, failures, [])
            return 1

    # The view carries the sweep's small multiples; the older per-run chart set is drawn only when
    # there is no view, so a campaign does not leave two answers to the same question.
    charts = render_charts(spec, means, out) if spec["charts"] and not spec.get("view") else []
    summary = write_summary(spec, out, manifest, means, decisions, paired_paths, failures, charts)
    if spec.get("view") and not args.no_view:
        from . import results_view

        path = results_view.write_results(out)
        print(f"wrote {path}")
    if failures:
        events_line(spec["events"], f"{spec['name']} FAILED {len(failures)} run(s) out={out}")
        print(f"{len(failures)} failed; see {out / 'summary.json'}", file=sys.stderr)
        return 1
    events_line(spec["events"], f"{spec['name']} DONE out={out} decision={summary['decision']}")
    print(f"wrote {out / 'summary.json'}")
    return 0
