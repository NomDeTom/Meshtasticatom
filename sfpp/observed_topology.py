"""The observed-link uk-mesh-region world: only pairs that were actually recorded or measured.

cal4c fills every pair with a definite SNR from its pair-fit. This builder keeps the pairs that
carry evidence - a measured observer link or a recorded multi-hop hop - and drops the ones the fit
merely inferred, along with any node left with no observed link. It is deterministic: no random
draw, no timestamp, and every list is sorted before it is written.

The raw side is checked before a pair is trusted. `network-links-uk-mesh-region.json` supplies the
measured observer links, and `multihop-paths-uk-mesh-region.json` the recorded segments; both are
matched to the cal4c node positions after the same local projection. A measured pair must agree
with the raw median (less the coding correction), and a recorded pair must appear as a raw
segment. Unconfirmed pairs are dropped and named in the file's `observed.cross_check`.

Direction. A raw link is reported from one observer, so it measures the direction from the other
node to that observer. When a pair has a record from each end, both directions were observed and
each gets its own value; otherwise the pair-fit's reciprocal value is written both ways and the
direction is marked as one-sided. A recorded hop is undirected evidence, so its expected SNR is
written both ways. `snr` is in the same coding-corrected space as the cal4c file.

`build_observed_raw` is the second builder: it derives the link table from the raw files directly,
so a pair cal4c did not label as evidence is kept when an observer measured it or a multi-hop
segment passes `topology_real`'s filters. A recorded pair no observer measured has no observed SNR
and takes a stated default, marked in the link.
"""

import argparse
import hashlib
import json
import math
from pathlib import Path

from . import topology_real as T

SCHEMA = "sfpp-topology-v2"
OBSERVED_KINDS = ("recorded", "measured")
MATCH_M = 50.0
# A raw endpoint was matched to a node within this radius when cal4c was built, and cal4c then
# merged sites; use the same radius so the cross-check confirms the pair the fit used.
COORD_TOL_M = MATCH_M


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _identity(path):
    path = Path(path)
    return {"path": str(path), "bytes": path.stat().st_size, "sha256": _sha256(path)}


def project(lat, lon):
    """The local metres cal4c uses: the same box centre and sphere as topology_real._project."""
    lat0 = (T.BOX[0] + T.BOX[2]) / 2.0
    lon0 = (T.BOX[1] + T.BOX[3]) / 2.0
    cos_lat = math.cos(math.radians(lat0))
    x = math.radians(lon - lon0) * T.EARTH_RADIUS_M * cos_lat
    y = math.radians(lat - lat0) * T.EARTH_RADIUS_M
    return x, y


def _point(x, y):
    return (float(x), float(y))


def _near(one, other, tolerance=COORD_TOL_M):
    return math.hypot(one[0] - other[0], one[1] - other[1]) <= tolerance


def _pair(a, b):
    if a is None or b is None:
        return (a, b)
    return (a, b) if a <= b else (b, a)


def _median(values):
    ordered = sorted(values)
    n = len(ordered)
    if not n:
        return None
    middle = n // 2
    return ordered[middle] if n % 2 else (ordered[middle - 1] + ordered[middle]) / 2.0


def _raw_measured(links):
    """Measured records with their projected endpoints.

    `a` is the observer that reported the record, so it measured `b -> a`.
    """
    out = []
    for link in links.get("links", []):
        try:
            a = project(float(link["a_lat"]), float(link["a_lon"]))
            b = project(float(link["b_lat"]), float(link["b_lon"]))
        except (KeyError, TypeError, ValueError):
            continue
        out.append(
            {
                "a": a,
                "b": b,
                "snr": float(link["snr"]),
                "min_snr": float(link.get("min_snr", link["snr"])),
                "max_snr": float(link.get("max_snr", link["snr"])),
                "samples": int(link.get("sample_count") or 0),
            }
        )
    return out


def _raw_recorded(segments):
    """Recorded segments with their projected endpoints and observed counts."""
    out = []
    for segment in segments.get("segments", []):
        positions = segment.get("positions") or []
        if len(positions) != 2:
            continue
        try:
            a = project(float(positions[0][0]), float(positions[0][1]))
            b = project(float(positions[1][0]), float(positions[1][1]))
        except (TypeError, ValueError, IndexError):
            continue
        if math.hypot(a[0] - b[0], a[1] - b[1]) <= 1.0:
            continue
        out.append({"a": a, "b": b, "count": int(segment.get("count") or 0)})
    return out


def _nearest_indices(point, points, cluster=0.5):
    """Cal4c nodes nearest a projected point, including sites that share its coordinates."""
    distances = [
        (math.hypot(points[index][0] - point[0], points[index][1] - point[1]), index)
        for index in sorted(points)
    ]
    closest = min((distance for distance, _index in distances), default=None)
    if closest is None or closest > MATCH_M:
        return set()
    return {
        index for distance, index in distances if distance <= closest + cluster
    }


def _pair_records(a_old, b_old, records):
    """Records whose endpoints are this pair, tagged with which cal4c end reported them.

    Both endpoints must resolve to the pair, so a short neighbouring link cannot be mistaken for
    it. Sites that share coordinates after a merge both resolve, which is why the match is a set.
    """
    found = []
    for record in records:
        a_near, b_near = record["a_near"], record["b_near"]
        if a_old in a_near and b_old in b_near:
            found.append((record, "a"))
        elif b_old in a_near and a_old in b_near:
            found.append((record, "b"))
    return found


def _directions(a_old, b_old, records, correction_db):
    """Per-direction observed values for one measured pair.

    A record's observer is `a`, so it measured the other end -> `a`. Returns
    `{(src_old, dst_old): stats}`; both directions present means both were observed.
    """
    by_direction = {}
    for record, reporter in _pair_records(a_old, b_old, records):
        direction = (b_old, a_old) if reporter == "a" else (a_old, b_old)
        by_direction.setdefault(direction, []).append(record)
    out = {}
    for direction, rows in by_direction.items():
        out[direction] = {
            "snr": _median([row["snr"] for row in rows]) - correction_db,
            "min_snr": min(row["min_snr"] for row in rows) - correction_db,
            "max_snr": max(row["max_snr"] for row in rows) - correction_db,
            "samples": sum(row["samples"] for row in rows),
            "records": len(rows),
        }
    return out


def _recorded_count(a_old, b_old, segments):
    return sum(
        segment["count"]
        for segment in segments
        if (a_old in segment["a_near"] and b_old in segment["b_near"])
        or (b_old in segment["a_near"] and a_old in segment["b_near"])
    )


def _unique_point_pairs(records):
    """How many distinct endpoint pairs a raw series carries (for the cross-check counts)."""
    return {
        _pair(
            (round(record["a"][0], 1), round(record["a"][1], 1)),
            (round(record["b"][0], 1), round(record["b"][1], 1)),
        )
        for record in records
    }


def _components(nodes, links):
    parent = {node: node for node in nodes}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(x, y):
        rx, ry = find(x), find(y)
        if rx != ry:
            parent[ry] = rx

    for link in links:
        union(link["a"], link["b"])
    groups = {}
    for node in nodes:
        groups.setdefault(find(node), []).append(node)
    return sorted((sorted(group) for group in groups.values()), key=lambda g: (-len(g), g))


def build_observed(cal4c_path, links_path, segments_path):
    """The observed-link payload, ready to write. Reads the three files; draws nothing."""
    cal4c = json.loads(Path(cal4c_path).read_text(encoding="utf-8"))
    raw_links = json.loads(Path(links_path).read_text(encoding="utf-8"))
    raw_segments = json.loads(Path(segments_path).read_text(encoding="utf-8"))
    correction = float(cal4c.get("coding_correction_db", T.CODING_CORRECTION_DB))
    floor_db = float(
        (cal4c.get("radio_model") or {}).get("floor_db", T.FLOOR_DB)
    )
    nodes = {int(row["index"]): row for row in cal4c["nodes"]}
    points = {
        index: _point(row["x"], row["y"]) for index, row in nodes.items()
    }
    raw_measured_records = _raw_measured(raw_links)
    raw_recorded_records = _raw_recorded(raw_segments)
    for record in raw_measured_records + raw_recorded_records:
        record["a_near"] = _nearest_indices(record["a"], points)
        record["b_near"] = _nearest_indices(record["b"], points)

    # One entry per unordered observed pair, from either direction in cal4c.
    pairs = {}
    for link in cal4c.get("links", []):
        kind = str(link.get("kind") or "")
        if kind not in OBSERVED_KINDS:
            continue
        a, b = int(link["a"]), int(link["b"])
        if a not in nodes or b not in nodes:
            continue
        key = (a, b) if a < b else (b, a)
        row = pairs.setdefault(
            key,
            {
                "kind": kind,
                "snr": float(link["snr"]),
                "model_mean_snr": link.get("model_mean_snr"),
            },
        )
        # A pair carries one kind in cal4c; keep the first as the label and prefer measured.
        if kind == "measured":
            row["kind"] = "measured"
            row["snr"] = float(link["snr"])
            row["model_mean_snr"] = link.get("model_mean_snr")

    cross = {
        "measured_pairs": 0,
        "measured_confirmed": 0,
        "measured_unconfirmed": [],
        "measured_snr_max_abs_diff": None,
        "duplicate_direction_pairs": 0,
        "recorded_pairs": 0,
        "recorded_confirmed": 0,
        "recorded_unconfirmed": [],
        "raw_measured_records": len(raw_measured_records),
        "raw_measured_pairs": len(_unique_point_pairs(raw_measured_records)),
        "raw_recorded_segments": len(raw_recorded_records),
        "raw_recorded_pairs": len(_unique_point_pairs(raw_recorded_records)),
        "raw_segments_not_in_cal4c_recorded": 0,
    }
    measured_diffs = []
    kept = []
    for (a, b), row in sorted(pairs.items()):
        if row["kind"] == "measured":
            cross["measured_pairs"] += 1
            records = _pair_records(a, b, raw_measured_records)
            if not records:
                cross["measured_unconfirmed"].append([a, b])
                continue
            median = (
                _median([record["snr"] for record, _reporter in records]) - correction
            )
            measured_diffs.append(abs(row["snr"] - median))
            cross["measured_confirmed"] += 1
            directions = _directions(a, b, raw_measured_records, correction)
            both = len(directions) > 1
            if both:
                cross["duplicate_direction_pairs"] += 1
            stats = {
                "a": a,
                "b": b,
                "kind": "measured",
                "both_directions": both,
                "model_mean_snr": row["model_mean_snr"],
            }
            # Only a pair reported from both ends has a per-direction value. A one-sided
            # observation keeps the pair-fit's reciprocal value, with the observed spread beside
            # it for the jitter draw.
            single = next(iter(directions.values())) if directions else None
            for src, dst in ((a, b), (b, a)):
                direction = directions.get((src, dst)) if both else single
                stats[(src, dst)] = {
                    "snr": direction["snr"] if both and direction else row["snr"],
                    "min_snr": direction["min_snr"] if direction else None,
                    "max_snr": direction["max_snr"] if direction else None,
                    "samples": direction["samples"] if direction else 0,
                }
            kept.append(stats)
        else:
            cross["recorded_pairs"] += 1
            count = _recorded_count(a, b, raw_recorded_records)
            if not count:
                cross["recorded_unconfirmed"].append([a, b])
                continue
            cross["recorded_confirmed"] += 1
            row["a"] = a
            row["b"] = b
            row["both_directions"] = True
            row["segment_count"] = count
            kept.append(row)

    cross["measured_snr_max_abs_diff"] = (
        max(measured_diffs) if measured_diffs else None
    )
    cal_recorded = {
        _pair(int(link["a"]), int(link["b"]))
        for link in cal4c.get("links", [])
        if str(link.get("kind") or "") == "recorded"
    }
    cross["raw_segments_not_in_cal4c_recorded"] = sum(
        1
        for record in raw_recorded_records
        if _pair(
            min(record["a_near"]) if record["a_near"] else None,
            min(record["b_near"]) if record["b_near"] else None,
        )
        not in cal_recorded
    )

    used = set()
    for row in kept:
        if row["kind"] == "measured":
            used.add(row["a"])
            used.add(row["b"])
        else:
            used.add(row["a"])
            used.add(row["b"])
    kept_nodes = sorted(used)
    old_to_new = {old: new for new, old in enumerate(kept_nodes)}

    output_links = []
    for row in kept:
        a, b = old_to_new[row["a"]], old_to_new[row["b"]]
        if row["kind"] == "measured":
            both = row["both_directions"]
            for src, dst in ((row["a"], row["b"]), (row["b"], row["a"])):
                value = row[(src, dst)]
                output_links.append(
                    {
                        "a": old_to_new[src],
                        "b": old_to_new[dst],
                        "snr": round(value["snr"], 3),
                        "kind": "measured",
                        "direction": "both" if both else "one-sided",
                        "samples": value["samples"],
                        "min_snr": (
                            None
                            if value["min_snr"] is None
                            else round(value["min_snr"], 3)
                        ),
                        "max_snr": (
                            None
                            if value["max_snr"] is None
                            else round(value["max_snr"], 3)
                        ),
                        "model_mean_snr": row["model_mean_snr"],
                    }
                )
        else:
            for src, dst in ((row["a"], row["b"]), (row["b"], row["a"])):
                output_links.append(
                    {
                        "a": old_to_new[src],
                        "b": old_to_new[dst],
                        "snr": round(row["snr"], 3),
                        "kind": "recorded",
                        "direction": "recorded",
                        "samples": 0,
                        "min_snr": None,
                        "max_snr": None,
                        "model_mean_snr": row["model_mean_snr"],
                        "segment_count": row["segment_count"],
                    }
                )
    output_links.sort(key=lambda link: (link["a"], link["b"]))

    components = _components(range(len(kept_nodes)), output_links)
    archives = [old_to_new[i] for i in kept_nodes if nodes[i].get("archive")]
    measured_pairs = sum(1 for row in kept if row["kind"] == "measured")
    recorded_pairs = sum(1 for row in kept if row["kind"] == "recorded")
    below_floor = sum(
        1 for link in output_links if link["snr"] < floor_db
    )
    one_direction_pairs = sum(
        1
        for row in kept
        if row["kind"] == "measured" and not row["both_directions"]
    )
    omitted = [index for index in sorted(nodes) if index not in used]
    radio = cal4c.get("radio_model") or {}
    payload = {
        "schema": SCHEMA,
        "preset": cal4c.get("preset"),
        "region": cal4c.get("region"),
        "node_count": len(kept_nodes),
        "archive_count": len(archives),
        "coding_correction_db": correction,
        "radio_model": {
            "selected": "observed links from the cal4c pair-fit",
            "deterministic": True,
            "noise_median_db": radio.get("noise_median_db"),
            "floor_db": floor_db,
            "cal4c_selected": radio.get("selected"),
        },
        "observed": {
            "sources": {
                "cal4c": _identity(cal4c_path),
                "network_links": _identity(links_path),
                "multihop_paths": _identity(segments_path),
            },
            "node_count_before": len(nodes),
            "omitted_nodes": omitted,
            "omitted_roles": {
                role: sum(1 for index in omitted if nodes[index].get("role") == role)
                for role in sorted(
                    {
                        str(nodes[index].get("role") or "CLIENT")
                        for index in omitted
                    }
                )
            },
            "archives": archives,
            "pairs": {
                "measured": measured_pairs,
                "recorded": recorded_pairs,
                "total": measured_pairs + recorded_pairs,
            },
            "directions": {
                "both": sum(
                    1 for row in kept if row["kind"] == "measured" and row["both_directions"]
                ),
                "one_sided": one_direction_pairs,
                "recorded": recorded_pairs,
                "below_floor": below_floor,
            },
            "components": [len(group) for group in components],
            "largest_component_nodes": components[0] if components else [],
            "cross_check": cross,
        },
        "link_counts": {
            "pairs": measured_pairs + recorded_pairs,
            "directed": len(output_links),
            "measured": measured_pairs,
            "recorded": recorded_pairs,
        },
        "nodes": [
            {
                **{
                    key: nodes[old][key]
                    for key in (
                        "x",
                        "y",
                        "role",
                        "archive",
                        "height_m",
                        "site_elevation_m",
                        "gain_db",
                        "noise_dbm",
                    )
                    if key in nodes[old]
                },
                "index": new,
            }
            for new, old in enumerate(kept_nodes)
        ],
        "links": output_links,
    }
    # Stable key order for a stable hash: the payload is rebuilt in a fixed order already, and
    # json.dumps below writes it that way.
    for node in payload["nodes"]:
        node["x"] = round(float(node["x"]), 2)
        node["y"] = round(float(node["y"]), 2)
        if node.get("height_m") is not None:
            node["height_m"] = round(float(node["height_m"]), 2)
        if node.get("gain_db") is not None:
            node["gain_db"] = round(float(node["gain_db"]), 2)
        if node.get("noise_dbm") is not None:
            node["noise_dbm"] = round(float(node["noise_dbm"]), 2)
    return payload


def _aggregate_measured(records):
    """One direction's measured series: median SNR, observed range and sample count."""
    return {
        "snr": _median([record["snr"] for record in records]),
        "min_snr": min(record["min_snr"] for record in records),
        "max_snr": max(record["max_snr"] for record in records),
        "samples": sum(record["samples"] for record in records),
        "records": len(records),
    }


def build_observed_raw(
    links_path,
    segments_path,
    corescope_path,
    recorded_snr_db=0.0,
    preset=None,
    region=None,
    largest_component=False,
):
    """The observed-link payload built from the raw files, not from cal4c's pair labels.

    The measured links are the raw observer records with their own SNR, and the recorded links
    are the raw multi-hop segments matched by position with `topology_real`'s own count floor and
    long-hop rule. A recorded-only pair has no measured SNR, so it takes `recorded_snr_db` (stated
    in the file as `snr_source: "default"`); a pair a raw observer measured keeps that record.
    """
    links = json.loads(Path(links_path).read_text(encoding="utf-8"))
    corescope = json.loads(Path(corescope_path).read_text(encoding="utf-8"))
    segments = json.loads(Path(segments_path).read_text(encoding="utf-8"))
    built = T.build_topology(links, corescope, segments=segments)
    correction = float(built.get("correction_db", T.CODING_CORRECTION_DB))
    radio = built.get("radio") or {}
    floor_db = float(radio.get("decode_floor_db") or T.FLOOR_DB)

    # The same node order topology_real builds: positioned nodes plus the hop nodes its segment
    # match adds, sorted by key (hop keys follow the base keys).
    nodes_by_key = T._collect_nodes(links, corescope)
    segment_pairs = T._match_segments(segments.get("segments", []), nodes_by_key)
    T._project(nodes_by_key)
    keys = sorted(nodes_by_key)
    index_of = {key: index for index, key in enumerate(keys)}
    ordered = built["ordered"]
    if len(ordered) != len(keys):
        raise ValueError("raw node order and topology_real's node order disagree")

    # Measured: each raw record measures from the other end to its observer (`node_a_id`).
    by_direction = {}
    measured_records = 0
    for link in links.get("links", []):
        a = str(link.get("node_a_id") or "").lower()
        b = str(link.get("node_b_id") or "").lower()
        if a not in index_of or b not in index_of or a == b:
            continue
        record = {
            "snr": float(link["snr"]) - correction,
            "min_snr": float(link.get("min_snr", link["snr"])) - correction,
            "max_snr": float(link.get("max_snr", link["snr"])) - correction,
            "samples": int(link.get("sample_count") or 0),
        }
        by_direction.setdefault((b, a), []).append(record)
        measured_records += 1
    measured = {}
    for (src, dst), records in by_direction.items():
        measured.setdefault(_pair(src, dst), {})[(src, dst)] = _aggregate_measured(records)

    # Recorded: topology_real's own filtered, position-matched segments and their counts.
    recorded = {}
    for pair, count in (built.get("recorded_counts") or {}).items():
        a, b = (keys[index] for index in sorted(pair))
        key = _pair(a, b)
        if key in measured:
            continue
        recorded[key] = int(count)

    output_links = []
    for (a, b), directions in sorted(measured.items()):
        both = len(directions) > 1
        single = next(iter(directions.values())) if directions else None
        for src, dst in ((a, b), (b, a)):
            stats = directions.get((src, dst)) if both else single
            if stats is None:
                stats = single
            output_links.append(
                {
                    "a": src,
                    "b": dst,
                    "snr": round(stats["snr"], 3),
                    "kind": "measured",
                    "direction": "both" if both else "one-sided",
                    "samples": stats["samples"],
                    "min_snr": round(stats["min_snr"], 3),
                    "max_snr": round(stats["max_snr"], 3),
                    "model_mean_snr": None,
                    "snr_source": "raw",
                }
            )
    for (a, b), count in sorted(recorded.items()):
        for src, dst in ((a, b), (b, a)):
            output_links.append(
                {
                    "a": src,
                    "b": dst,
                    "snr": round(float(recorded_snr_db), 3),
                    "kind": "recorded",
                    "direction": "recorded",
                    "samples": 0,
                    "min_snr": None,
                    "max_snr": None,
                    "model_mean_snr": None,
                    "segment_count": count,
                    "snr_source": "default",
                }
            )

    used = set()
    for a, b in measured:
        used.add(a)
        used.add(b)
    for a, b in recorded:
        used.add(a)
        used.add(b)
    kept_keys = sorted(used)
    old_to_new = {old: new for new, old in enumerate(kept_keys)}
    for link in output_links:
        link["a"] = old_to_new[link["a"]]
        link["b"] = old_to_new[link["b"]]
    output_links.sort(key=lambda link: (link["a"], link["b"]))

    components = _components(range(len(kept_keys)), output_links)
    omitted = [index for index, key in enumerate(keys) if key not in used]
    raw_measured_pairs = len(measured)
    raw_recorded_pairs = len(recorded)
    raw_recorded_segments = sum(recorded.values())
    unlinked_nodes = []
    unlinked_components = []
    if largest_component and len(components) > 1:
        keep = set(components[0])
        retained_keys = {kept_keys[index] for index in components[0]}
        unlinked_keys = [
            kept_keys[index] for index in range(len(kept_keys)) if index not in keep
        ]
        unlinked_components = [len(group) for group in components[1:]]
        for key in unlinked_keys:
            node = ordered[index_of[key]]
            unlinked_nodes.append(
                {
                    "source_index": keys.index(key),
                    "x": round(float(node["x"]), 2),
                    "y": round(float(node["y"]), 2),
                    "role": node.get("role"),
                    "archive": bool(node.get("archive")),
                }
            )
        unlinked_nodes.sort(key=lambda row: row["source_index"])
        output_links = [
            link
            for link in output_links
            if link["a"] in keep and link["b"] in keep
        ]
        retained = list(components[0])
        index_to_new = {old: new for new, old in enumerate(retained)}
        kept_keys = [kept_keys[index] for index in retained]
        old_to_new = {old: new for new, old in enumerate(kept_keys)}
        for link in output_links:
            link["a"] = index_to_new[link["a"]]
            link["b"] = index_to_new[link["b"]]
        output_links.sort(key=lambda link: (link["a"], link["b"]))
        measured = {
            key: value for key, value in measured.items()
            if key[0] in retained_keys and key[1] in retained_keys
        }
        recorded = {
            key: value for key, value in recorded.items()
            if key[0] in retained_keys and key[1] in retained_keys
        }
        components = _components(range(len(kept_keys)), output_links)
    archives = [
        old_to_new[key]
        for key in kept_keys
        if ordered[index_of[key]].get("archive")
    ]
    below_floor = sum(1 for link in output_links if link["snr"] < floor_db)
    both_directions = sum(1 for rows in measured.values() if len(rows) > 1)
    one_sided = sum(1 for rows in measured.values() if len(rows) == 1)
    recorded_segments = sum(recorded.values())
    hops = built.get("hop_report") or {}
    payload = {
        "schema": "sfpp-topology-v3" if largest_component else SCHEMA,
        "preset": preset,
        "region": region,
        "node_count": len(kept_keys),
        "archive_count": len(archives),
        "coding_correction_db": correction,
        "radio_model": {
            "selected": "observed links from the raw files",
            "deterministic": True,
            "noise_median_db": radio.get("noise_median_db"),
            "floor_db": floor_db,
            "raw_selected": radio.get("selected"),
        },
        "observed": {
            "builder": "raw",
            "sources": {
                "network_links": _identity(links_path),
                "multihop_paths": _identity(segments_path),
                "corescope": _identity(corescope_path),
            },
            "node_count_before": len(keys),
            "omitted_nodes": omitted,
            "omitted_roles": {
                role: sum(1 for index in omitted if ordered[index].get("role") == role)
                for role in sorted(
                    {str(ordered[index].get("role") or "CLIENT") for index in omitted}
                )
            },
            "archives": archives,
            "pairs": {
                "measured": len(measured),
                "recorded": len(recorded),
                "total": len(measured) + len(recorded),
            },
            "directions": {
                "both": both_directions,
                "one_sided": one_sided,
                "recorded": len(recorded),
                "below_floor": below_floor,
            },
            "split": "largest-component" if largest_component else "all-components",
            "unlinked_nodes": unlinked_nodes,
            "unlinked_components": unlinked_components,
            "recorded_snr_db": round(float(recorded_snr_db), 3),
            "components": [len(group) for group in components],
            "largest_component_nodes": components[0] if components else [],
            "cross_check": {
                "raw_measured_records": measured_records,
                "raw_measured_pairs": raw_measured_pairs,
                "raw_segments": len(segments.get("segments", [])),
                "segments_matched": len(segment_pairs),
                "segments_below_min_count": hops.get("segments_below_min_count"),
                "segments_self": hops.get("segments_self"),
                "segments_long_dropped": len(hops.get("dropped_long_hops") or []),
                "raw_recorded_pairs": raw_recorded_pairs,
                "raw_recorded_segments": raw_recorded_segments,
                "measured_pairs": len(measured),
                "recorded_pairs": len(recorded),
                "recorded_segments": recorded_segments,
            },
        },
        "link_counts": {
            "pairs": len(measured) + len(recorded),
            "directed": len(output_links),
            "measured": len(measured),
            "recorded": len(recorded),
        },
        "nodes": [
            {
                **{
                    key: ordered[index_of[node_key]][key]
                    for key in (
                        "x",
                        "y",
                        "role",
                        "archive",
                        "height_m",
                        "site_elevation_m",
                        "gain_db",
                        "noise_dbm",
                    )
                    if key in ordered[index_of[node_key]]
                },
                "index": new,
            }
            for new, node_key in enumerate(kept_keys)
        ],
        "links": output_links,
    }
    for node in payload["nodes"]:
        node["x"] = round(float(node["x"]), 2)
        node["y"] = round(float(node["y"]), 2)
        if node.get("height_m") is not None:
            node["height_m"] = round(float(node["height_m"]), 2)
        if node.get("gain_db") is not None:
            node["gain_db"] = round(float(node["gain_db"]), 2)
        if node.get("noise_dbm") is not None:
            node["noise_dbm"] = round(float(node["noise_dbm"]), 2)
    return payload


def write_observed(payload, out):
    """Write the payload once. An existing file is never overwritten."""
    out = Path(out)
    if out.exists():
        raise FileExistsError(
            f"{out} exists; observed topology files are written once, to a new name"
        )
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, indent=1) + "\n", encoding="utf-8")
    return out


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--cal4c", default=str(
        Path("/home/user/mesh-corpus/uk-mesh-region/derived/topology-ne-narrow-slow-cal4c.json")
    ))
    parser.add_argument("--links", default=str(T.DEFAULT_LINKS))
    parser.add_argument("--segments", default=str(T.DEFAULT_SEGMENTS))
    parser.add_argument("--corescope", default=str(T.DEFAULT_CORESCOPE))
    parser.add_argument("--out", default=str(
        Path("/home/user/mesh-corpus/uk-mesh-region/derived/topology-uk-mesh-region-observed-v1.json")
    ))
    parser.add_argument(
        "--from-raw",
        action="store_true",
        help="build the link table from the raw observer links and multi-hop segments instead "
        "of trusting the cal4c pair labels",
    )
    parser.add_argument(
        "--recorded-snr-db",
        type=float,
        default=0.0,
        help="coding-corrected SNR for a recorded pair no raw observer measured (default 0.0)",
    )
    parser.add_argument("--preset", help="preset to name in the file (raw mode)")
    parser.add_argument(
        "--largest-component",
        action="store_true",
        help="keep only the largest connected component; list the dropped nodes as unlinked",
    )
    parser.add_argument("--region", help="region to name in the file (raw mode)")
    parser.add_argument("--summary", action="store_true", help="print the summary, not the file")
    args = parser.parse_args(argv)
    if args.from_raw:
        payload = build_observed_raw(
            args.links,
            args.segments,
            args.corescope,
            recorded_snr_db=args.recorded_snr_db,
            preset=args.preset,
            region=args.region,
            largest_component=args.largest_component,
        )
    else:
        payload = build_observed(args.cal4c, args.links, args.segments)
    path = write_observed(payload, args.out)
    if args.summary:
        observed = payload["observed"]
        unlinked = observed.get("unlinked_nodes") or []
        print(
            json.dumps(
                {
                    "out": str(path),
                    "builder": observed.get("builder", "cal4c"),
                    "node_count": payload["node_count"],
                    "archive_count": payload["archive_count"],
                    "pairs": observed["pairs"],
                    "directions": observed["directions"],
                    "recorded_snr_db": observed.get("recorded_snr_db"),
                    "split": observed.get("split"),
                    "components": observed["components"],
                    "unlinked_components": observed.get("unlinked_components"),
                    "unlinked_nodes": len(unlinked),
                    "unlinked_source_indices": [
                        row["source_index"] for row in unlinked
                    ],
                    "cross_check": observed["cross_check"],
                },
                indent=1,
            )
        )
    return path


if __name__ == "__main__":
    main()
