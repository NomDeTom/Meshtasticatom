"""Anonymise an observed-world topology and replay so they can live in a public checkout.

The topology's x/y are recentred on the node centroid, rotated and optionally mirrored by a key
kept outside the repository. Translation, rotation and mirroring preserve every pairwise distance,
so a run that only reads the link table and the relative geometry is unchanged. The schedule keeps
its row count, hourly counts, sender weights and payload-length distribution, with the sender ids
permuted and the timestamps redrawn inside each hour.

    python -m sfpp.anonymise_world --topology RAW.json --replay RAW.csv \
        --out sfpp/worlds/uk-mesh-region-observed-anon --key /path/outside/repo/anon-key.json
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import os
import random
import secrets
from pathlib import Path

from . import replay_schedule as RS

KEY_SCHEMA = "sfpp-anonymise-key-v1"
REPLAY_SCHEMA = "sfpp-replay-schedule-v1"


def load_key(path):
    """Load the transform key, creating it once with 0600 permissions. Never print it."""
    path = Path(path)
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    path.parent.mkdir(parents=True, exist_ok=True)
    key = {
        "schema": KEY_SCHEMA,
        "angle_rad": secrets.SystemRandom().uniform(0.0, 2.0 * math.pi),
        "mirror": secrets.choice((-1, 1)),
        "schedule_seed": secrets.randbits(63),
    }
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        json.dump(key, handle, indent=2)
        handle.write("\n")
    return key


def _centroid(nodes):
    if not nodes:
        return 0.0, 0.0
    return (
        sum(float(node["x"]) for node in nodes) / len(nodes),
        sum(float(node["y"]) for node in nodes) / len(nodes),
    )


def transform_topology(world, key):
    """Rebuild x/y around the centroid, rotate and mirror; leave links and roles untouched."""
    out = json.loads(json.dumps(world))
    nodes = out.get("nodes") or []
    cx, cy = _centroid(nodes)
    angle = float(key["angle_rad"])
    mirror = -1.0 if int(key["mirror"]) < 0 else 1.0
    cos_a, sin_a = math.cos(angle), math.sin(angle)
    for node in nodes:
        dx = float(node["x"]) - cx
        dy = float(node["y"]) - cy
        node["x"] = mirror * (cos_a * dx - sin_a * dy)
        node["y"] = sin_a * dx + cos_a * dy
    observed = out.get("observed")
    if isinstance(observed, dict):
        observed["sources"] = {
            "anonymised": True,
            "schema": out.get("schema"),
        }
        observed["anonymised"] = True
    return out


def _hourly(rows):
    counts = {}
    for row in rows:
        hour = int(float(row["t_s"]) // 3600)
        counts[hour] = counts.get(hour, 0) + 1
    return counts


def _sender_weights(rows):
    weights = {}
    for row in rows:
        sender = int(row["src_index"])
        weights[sender] = weights.get(sender, 0) + 1
    return weights


def synthetic_schedule(rows, key):
    """Same row count, hourly counts, sender weights and lengths; ids permuted, times redrawn."""
    rng = random.Random(int(key["schedule_seed"]))
    hourly = _hourly(rows)
    weights = _sender_weights(rows)
    senders = sorted(weights)
    permuted = list(senders)
    rng.shuffle(permuted)
    sender_map = dict(zip(senders, permuted))
    pool = []
    for sender, weight in weights.items():
        pool.extend([sender_map[sender]] * int(weight))
    rng.shuffle(pool)
    lengths = [int(row["payload_len"]) for row in rows]
    rng.shuffle(lengths)
    out = []
    index = 0
    for hour in sorted(hourly):
        stamps = sorted(hour * 3600.0 + 3600.0 * rng.random() for _ in range(hourly[hour]))
        for at_s in stamps:
            row = rows[index]
            dst = int(row["dst_index"])
            dst = sender_map.get(dst, dst) if dst >= 0 else dst
            out.append(
                {
                    "t_s": f"{at_s:.3f}",
                    "src_index": pool[index],
                    "dst_index": dst,
                    "payload_len": lengths[index],
                }
            )
            index += 1
    if index != len(rows):
        raise ValueError(f"generated {index} rows, want {len(rows)}")
    return out


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def render_topology(world):
    return (json.dumps(world, indent=1, sort_keys=False) + "\n").encode("utf-8")


def render_schedule(rows):
    lines = ["t_s,src_index,dst_index,payload_len"]
    for row in rows:
        lines.append(
            f"{row['t_s']},{row['src_index']},{row['dst_index']},{row['payload_len']}"
        )
    return ("\n".join(lines) + "\n").encode("utf-8")


def render_metadata(topology_bytes, rows, label, world):
    observed = world.get("observed") or {}
    components = observed.get("components") or [world.get("node_count")]
    return (
        json.dumps(
            {
                "schema": REPLAY_SCHEMA,
                "topology": {
                    "path": label,
                    "bytes": len(topology_bytes),
                    "sha256": _digest(topology_bytes),
                },
                "world": {
                    "schema": world.get("schema"),
                    "node_count": world.get("node_count"),
                    "component_size": components[0] if components else None,
                    "components": components,
                },
                "rows": len(rows),
                "schedule_sha256": RS.schedule_digest(
                    [
                        {
                            "t_s": float(row["t_s"]),
                            "src_index": row["src_index"],
                            "dst_index": row["dst_index"],
                            "payload_len": row["payload_len"],
                        }
                        for row in rows
                    ]
                ),
            },
            indent=2,
        )
        + "\n"
    ).encode("utf-8")


def read_rows(path):
    with open(path, newline="", encoding="utf-8") as handle:
        return [
            {
                "t_s": row["t_s"],
                "src_index": int(row["src_index"]),
                "dst_index": int(row["dst_index"]),
                "payload_len": int(row["payload_len"]),
            }
            for row in csv.DictReader(handle)
        ]


def build(topology_path, replay_path, key):
    world = json.loads(Path(topology_path).read_text(encoding="utf-8"))
    transform = transform_topology(world, key)
    rows = synthetic_schedule(read_rows(replay_path), key)
    topology_bytes = render_topology(transform)
    schedule_bytes = render_schedule(rows)
    label = "sfpp/worlds/uk-mesh-region-observed-anon/uk-mesh-region-observed-anon-topology.json"
    return {
        "topology": topology_bytes,
        "schedule": schedule_bytes,
        "metadata": render_metadata(topology_bytes, rows, label, transform),
    }


def write(out_dir, rendered):
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    paths = {
        "topology": out_dir / "uk-mesh-region-observed-anon-topology.json",
        "schedule": out_dir / "uk-mesh-region-observed-anon-schedule.csv",
        "metadata": out_dir / "uk-mesh-region-observed-anon-schedule.meta.json",
    }
    for kind, path in paths.items():
        path.write_bytes(rendered[kind])
    return paths


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--topology", required=True)
    parser.add_argument("--replay", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--key", required=True)
    args = parser.parse_args(argv)
    key = load_key(args.key)
    rendered = build(args.topology, args.replay, key)
    paths = write(args.out, rendered)
    for kind, path in sorted(paths.items()):
        print(f"wrote {kind}: {path}")


if __name__ == "__main__":
    main()
