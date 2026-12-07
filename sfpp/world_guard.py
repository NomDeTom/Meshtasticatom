"""Refuse a committed world, schedule or sidecar that still names private evidence.

The public fork may carry a world derived from observed links only after it has been recentred,
rotated and mirrored by a key kept outside the repository, with every source path and hash removed.
This check is the gate: it walks `sfpp/worlds` and returns one line per marker that would leak the
original location or file identity.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from pathlib import Path

WORLDS = Path(__file__).resolve().parent / "worlds"
PRIVATE_MARKERS = ("/home/", "/Users/", "mesh-corpus", "D:\\", "C:\\")
SOURCE_KEYS = ("path", "paths", "sha256", "bytes")
# Empty in the repository. The real digest list is supplied by the local pre-push scan
# (mesh-corpus only), so the repository carries the mechanism without the region.
NAME_DIGESTS = frozenset()
# Worlds built by these are synthetic or a bench bundle; the centroid rule is for observed worlds.
SYNTHETIC_BUILDERS = {"reference", "bench2sim+t22"}


def _strings(value, trail):
    if isinstance(value, dict):
        for key, item in value.items():
            yield from _strings(item, trail + [str(key)])
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _strings(item, trail + [str(index)])
    elif isinstance(value, str):
        yield ".".join(trail), value


def _problems_in_json(path, data, name_digests=NAME_DIGESTS):
    problems = []
    for trail, text in _strings(data, []):
        if any(marker in text for marker in PRIVATE_MARKERS):
            problems.append(f"{path}: {trail} names a private path: {text!r}")
        for token in re.findall(r"[a-z0-9]+", text.lower()):
            digest = hashlib.sha256(token.encode()).hexdigest()
            if digest in name_digests:
                problems.append(
                    f"{path}: {trail} carries a hashed place token ({digest[:12]}…)")
                break
    observed = data.get("observed") if isinstance(data, dict) else None
    if isinstance(observed, dict):
        sources = observed.get("sources")
        if isinstance(sources, dict):
            leaked = sorted(set(sources) & set(SOURCE_KEYS))
            if leaked:
                problems.append(
                    f"{path}: observed.sources still carries {', '.join(leaked)}"
                )
        nodes = data.get("nodes")
        builder = observed.get("builder")
        if isinstance(nodes, list) and nodes and builder not in SYNTHETIC_BUILDERS:
            try:
                cx = sum(float(node["x"]) for node in nodes) / len(nodes)
                cy = sum(float(node["y"]) for node in nodes) / len(nodes)
            except (KeyError, TypeError, ValueError):
                problems.append(f"{path}: observed world has no numeric x/y centroid")
            else:
                if math.hypot(cx, cy) > 1.0:
                    problems.append(
                        f"{path}: observed world centroid is {math.hypot(cx, cy):.2f} m from (0,0)"
                    )
    return problems


def problems(root=WORLDS, name_digests=NAME_DIGESTS):
    """Every private marker under `root`, as one human-readable line each."""
    out = []
    for path in sorted(Path(root).rglob("*")):
        if not path.is_file() or path.suffix.lower() != ".json":
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            out.append(f"{path}: not valid JSON")
            continue
        out.extend(_problems_in_json(path, data, name_digests))
    return out
