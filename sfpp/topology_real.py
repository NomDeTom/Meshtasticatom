"""Anonymised simulator topology from the uk-mesh-region mesh observatory.

The link file holds observer-to-node links with a measured median SNR, and a set of positioned
nodes. The CoreScope snapshot fills in nodes the observers did not report. Everything derived from
them is written as indices, local metres and statistics - never a name, a key or a latitude.

The fit is a left-censored log-distance model. A measured link contributes its SNR; a node the
observers know about but did not hear contributes only the fact that its SNR is under the decode
floor. Censoring uses the link file's last-hop nodes rather than every CoreScope infill node: a
node that never appears in the link file may simply not have transmitted, so its absence is not
evidence that an observer failed to hear it.
"""

import argparse
import json
import math
import random
import statistics
from pathlib import Path
from xml.sax.saxutils import escape

from .terrain import Scenario

BOX = (54.2, -2.6, 55.4, -0.8)
RADIUS_M = 40000.0
EARTH_RADIUS_M = 6371000.0
FLOOR_DB = -10.0
CODING_CORRECTION_DB = 1.0
DEFAULT_OUT = Path("/home/user/mesh-corpus/uk-mesh-region/derived/topology-ne-narrow-slow.json")
DEFAULT_SVG = Path("/home/user/mesh-corpus/uk-mesh-region/derived/ne-topology.svg")



def _key(record):
    return str(record.get("public_key") or record.get("node_id")).lower()


def _positioned(record):
    lat, lon = record.get("lat"), record.get("lon")
    return (
        isinstance(lat, (int, float))
        and isinstance(lon, (int, float))
        and not (lat == 0 and lon == 0)
    )


def _in_box(lat, lon):
    return BOX[0] <= lat <= BOX[2] and BOX[1] <= lon <= BOX[3]


def _role(record):
    role = record.get("role")
    if isinstance(role, str):
        role = role.strip().lower()
        if role in ("companion", "client", "client_mute"):
            return "CLIENT"
        return "REPEATER"
    # MeshCore reports infrastructure as role 2.
    return "REPEATER"


def _kind(record):
    role = record.get("role")
    if isinstance(role, str):
        role = role.strip().lower()
        if role == "room":
            return "room"
        if role in ("companion", "client", "client_mute"):
            return "companion"
    return "repeater"


def _collect_nodes(links, core):
    nodes = {}

    def add(record, archive=False):
        key = _key(record)
        if not _positioned(record):
            return
        lat, lon = float(record["lat"]), float(record["lon"])
        if not _in_box(lat, lon):
            return
        if key not in nodes:
            nodes[key] = {
                "lat": lat,
                "lon": lon,
                "role": _role(record),
                "kind": "observer" if archive else _kind(record),
                "archive": bool(archive),
            }
        elif archive:
            nodes[key]["archive"] = True
            nodes[key]["kind"] = "observer"

    for observer in links.get("observers", []):
        add(observer, archive=True)
    for node in links.get("lastHopNodes", []):
        add(node)
    for node in core.get("nodes", []):
        add(node)
    return nodes


def _project(nodes):
    lat0 = (BOX[0] + BOX[2]) / 2.0
    lon0 = (BOX[1] + BOX[3]) / 2.0
    cos_lat = math.cos(math.radians(lat0))
    for node in nodes.values():
        node["x"] = math.radians(node["lon"] - lon0) * EARTH_RADIUS_M * cos_lat
        node["y"] = math.radians(node["lat"] - lat0) * EARTH_RADIUS_M


def _distance_m(a, b):
    return math.hypot(a["x"] - b["x"], a["y"] - b["y"])


def _log_distance(distance_m):
    return math.log10(max(float(distance_m), 1.0) / 1000.0)


_SQRT2 = math.sqrt(2.0)
_LOG_SQRT_2PI = 0.5 * math.log(2.0 * math.pi)


def _log_phi(z):
    """log of the standard normal CDF, stable in both tails."""
    if z > -10.0:
        probability = 0.5 * math.erfc(-z / _SQRT2)
        if probability > 0.0:
            return math.log(probability)
    # Mills-ratio asymptotic for the far left tail.
    inv = 1.0 / (z * z)
    return (
        -0.5 * z * z
        - _LOG_SQRT_2PI
        - math.log(-z)
        + math.log1p(-inv + 3.0 * inv * inv)
    )


def _censored_nll(params, links, nonlinks, floor_db):
    intercept, exponent, log_sigma = params
    if not (0.05 <= exponent <= 12.0):
        return 1e300
    sigma = math.exp(log_sigma)
    if not (0.2 <= sigma <= 60.0):
        return 1e300
    total = 0.0
    for distance, snr in links:
        mu = intercept - 10.0 * exponent * _log_distance(distance)
        residual = (snr - mu) / sigma
        total += 0.5 * residual * residual + log_sigma + _LOG_SQRT_2PI
    for distance in nonlinks:
        mu = intercept - 10.0 * exponent * _log_distance(distance)
        z = (floor_db - mu) / sigma
        total -= _log_phi(z)
    return total


def _nelder_mead(function, start, step=0.5, iterations=4000):
    size = len(start)
    simplex = [list(start)]
    for i in range(size):
        point = list(start)
        point[i] += step
        simplex.append(point)
    values = [function(point) for point in simplex]
    for _ in range(iterations):
        order = sorted(range(size + 1), key=lambda i: values[i])
        simplex = [simplex[i] for i in order]
        values = [values[i] for i in order]
        spread = max(abs(simplex[-1][j] - simplex[0][j]) for j in range(size))
        if abs(values[-1] - values[0]) < 1e-10 and spread < 1e-8:
            break
        centroid = [
            sum(simplex[i][j] for i in range(size)) / size for j in range(size)
        ]
        reflected = [
            centroid[j] + (centroid[j] - simplex[-1][j]) for j in range(size)
        ]
        f_reflected = function(reflected)
        if f_reflected < values[0]:
            expanded = [centroid[j] + 2.0 * (centroid[j] - simplex[-1][j]) for j in range(size)]
            f_expanded = function(expanded)
            if f_expanded < f_reflected:
                simplex[-1], values[-1] = expanded, f_expanded
            else:
                simplex[-1], values[-1] = reflected, f_reflected
        elif f_reflected < values[-2]:
            simplex[-1], values[-1] = reflected, f_reflected
        else:
            contracted = [
                centroid[j] + 0.5 * (simplex[-1][j] - centroid[j]) for j in range(size)
            ]
            f_contracted = function(contracted)
            if f_contracted < values[-1]:
                simplex[-1], values[-1] = contracted, f_contracted
            else:
                for i in range(1, size + 1):
                    simplex[i] = [
                        simplex[0][j] + 0.5 * (simplex[i][j] - simplex[0][j])
                        for j in range(size)
                    ]
                    values[i] = function(simplex[i])
    best = min(range(size + 1), key=lambda i: values[i])
    return simplex[best], values[best]


def _pearson(xs, ys):
    mean_x = statistics.mean(xs)
    mean_y = statistics.mean(ys)
    cov = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys)) / len(xs)
    return cov / (statistics.pstdev(xs) * statistics.pstdev(ys))


def fit_censored(links, nonlinks, floor_db=FLOOR_DB):
    """Fit intercept, exponent and shadowing sigma to links plus left-censored non-links."""
    starts = [
        (0.0, 1.0, math.log(5.0)),
        (-5.0, 2.0, math.log(7.0)),
        (5.0, 0.7, math.log(5.0)),
        (-10.0, 3.0, math.log(9.0)),
        (-2.0, 1.5, math.log(8.0)),
        (10.0, 2.5, math.log(6.0)),
    ]
    best_params, best_nll = None, None
    for start in starts:
        params, nll = _nelder_mead(
            lambda p: _censored_nll(p, links, nonlinks, floor_db), start
        )
        if best_nll is None or nll < best_nll:
            best_params, best_nll = params, nll
    intercept, exponent, log_sigma = best_params
    sigma = math.exp(log_sigma)

    predicted = [intercept - 10.0 * exponent * _log_distance(d) for d, _ in links]
    measured = [snr for _, snr in links]
    residuals = [actual - model for actual, model in zip(measured, predicted)]
    report = {
        "exponent": round(exponent, 4),
        "intercept_1km_db": round(intercept, 4),
        "sigma_db": round(sigma, 4),
        "decode_floor_db": round(float(floor_db), 4),
        "links": len(links),
        "non_links": len(nonlinks),
        "correlation": round(_pearson(predicted, measured), 4),
        "residual_mean_db": round(statistics.mean(residuals), 4),
        "residual_rms_db": round(
            math.sqrt(sum(r * r for r in residuals) / len(residuals)), 4
        ),
        "residual_median_abs_db": round(
            statistics.median(abs(r) for r in residuals), 4
        ),
        "nll": round(best_nll, 4),
    }
    return {"intercept_1km_db": intercept, "exponent": exponent, "sigma_db": sigma}, report


def _shadow_draw(i, j, sigma):
    """Lognormal shadowing seeded by the pair's indices alone, so runs and seeds agree."""
    lo, hi = sorted((int(i), int(j)))
    seed = (lo * 0x9E3779B1) ^ (hi * 0x85EBCA6B) ^ 0x51ED2701
    return random.Random(seed).gauss(0.0, sigma)


def build_topology(links, core, floor_db=FLOOR_DB, correction_db=CODING_CORRECTION_DB,
                   radius_m=RADIUS_M):
    nodes_by_key = _collect_nodes(links, core)
    _project(nodes_by_key)
    keys = sorted(nodes_by_key)
    index_of = {key: index for index, key in enumerate(keys)}
    ordered = [nodes_by_key[key] for key in keys]

    measured_directed = {}
    measured_pairs = set()
    for link in links.get("links", []):
        a = str(link.get("node_a_id", "")).lower()
        b = str(link.get("node_b_id", "")).lower()
        if a not in index_of or b not in index_of:
            continue
        i, j = index_of[a], index_of[b]
        measured_directed[(i, j)] = float(link["snr"]) - float(correction_db)
        measured_pairs.add(frozenset((i, j)))

    link_observations = []
    for link in links.get("links", []):
        a = str(link.get("node_a_id", "")).lower()
        b = str(link.get("node_b_id", "")).lower()
        if a not in index_of or b not in index_of:
            continue
        link_observations.append(
            (
                _distance_m(nodes_by_key[a], nodes_by_key[b]),
                float(link["snr"]),
            )
        )

    observers = [
        _key(record)
        for record in links.get("observers", [])
        if _key(record) in index_of
    ]
    known = sorted(
        {
            _key(record)
            for record in links.get("observers", []) + links.get("lastHopNodes", [])
            if _key(record) in index_of
        }
    )
    nonlink_distances = []
    for observer in observers:
        for node in known:
            if observer == node:
                continue
            i, j = index_of[observer], index_of[node]
            if frozenset((i, j)) in measured_pairs:
                continue
            distance = _distance_m(nodes_by_key[observer], nodes_by_key[node])
            if distance <= radius_m:
                nonlink_distances.append(distance)

    model, report = fit_censored(link_observations, nonlink_distances, floor_db)
    intercept = model["intercept_1km_db"] - float(correction_db)
    exponent = model["exponent"]
    sigma = model["sigma_db"]

    directed = {}
    for (i, j), snr in measured_directed.items():
        directed[(i, j)] = snr
        directed.setdefault((j, i), snr)

    for i in range(len(ordered)):
        for j in range(i + 1, len(ordered)):
            if frozenset((i, j)) in measured_pairs:
                continue
            distance = _distance_m(ordered[i], ordered[j])
            if distance > radius_m:
                continue
            snr = (
                intercept
                - 10.0 * exponent * _log_distance(distance)
                + _shadow_draw(i, j, sigma)
            )
            directed[(i, j)] = snr
            directed[(j, i)] = snr

    archives = [index for index, node in enumerate(ordered) if node["archive"]]
    return {
        "ordered": ordered,
        "archives": archives,
        "measured_directed": measured_directed,
        "directed": directed,
        "report": report,
        "model": model,
        "correction_db": float(correction_db),
    }


def write_topology(path, built, floor_db=FLOOR_DB, correction_db=CODING_CORRECTION_DB,
                   radius_m=RADIUS_M):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    ordered = built["ordered"]
    archives = set(built["archives"])
    measured = built["measured_directed"]
    payload = {
        "schema": "sfpp-topology-v1",
        "preset": "NARROW_SLOW",
        "region": "EU_N_868",
        "node_count": len(ordered),
        "archive_count": len(archives),
        "radius_m": float(radius_m),
        "coding_correction_db": float(correction_db),
        "fit": built["report"],
        "nodes": [
            {
                "index": index,
                "x": round(node["x"], 2),
                "y": round(node["y"], 2),
                "role": node["role"],
                "archive": index in archives,
            }
            for index, node in enumerate(ordered)
        ],
        "links": [
            {
                "a": int(a),
                "b": int(b),
                "snr": round(float(snr), 3),
                "measured": (a, b) in measured,
            }
            for (a, b), snr in sorted(built["directed"].items())
        ],
    }
    text = json.dumps(payload, indent=1, sort_keys=False) + "\n"
    path.write_text(text, encoding="utf-8")
    return path


_NODE_STYLE = {
    "observer": ("#111111", 5.0),
    "repeater": ("#2c7fb8", 4.0),
    "room": ("#7b3294", 4.0),
    "companion": ("#8c8c8c", 3.5),
}


def _snr_colour(snr):
    """A blue-to-red ramp over the range the measured links occupy."""
    t = min(1.0, max(0.0, (float(snr) + 15.0) / 25.0))
    red = int(round(33.0 + (215.0 - 33.0) * t))
    green = int(round(102.0 + (48.0 - 102.0) * t))
    blue = int(round(172.0 + (39.0 - 172.0) * t))
    return f"#{red:02x}{green:02x}{blue:02x}"


def write_svg(path, built, radius_m=RADIUS_M, width=1100.0, mode="sim"):
    """A plain SVG map: projected metres, anonymised indices, roles and link evidence.

    `mode="sim"` draws the links the simulator actually uses: every unordered pair whose own SNR
    clears the decode floor in at least one direction, whether measured or modelled. `mode="mean"`
    keeps the older view, where a modelled pair is drawn when the fit's mean prediction clears the
    floor.
    """
    if mode not in ("sim", "mean"):
        raise ValueError(f"unknown SVG mode {mode!r}; expected 'sim' or 'mean'")
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    ordered = built["ordered"]
    report = built["report"]
    model = built["model"]
    correction = built["correction_db"]
    floor = report["decode_floor_db"]

    measured_snr = {}
    for (i, j), snr in built["measured_directed"].items():
        measured_snr.setdefault(frozenset((i, j)), []).append(float(snr))
    pair_snr = {}
    for (i, j), snr in built["directed"].items():
        pair_snr.setdefault(frozenset((i, j)), []).append(float(snr))

    xs = [node["x"] for node in ordered]
    ys = [node["y"] for node in ordered]
    min_x, max_x = min(xs), max(xs)
    min_y, max_y = min(ys), max(ys)
    span_x = max(max_x - min_x, 1.0)
    span_y = max(max_y - min_y, 1.0)
    margin = 55.0
    top = 105.0
    bottom = 145.0
    scale = (width - 2.0 * margin) / span_x
    map_w = span_x * scale
    map_h = span_y * scale
    height = top + map_h + bottom

    def sx(x):
        return margin + (float(x) - min_x) * scale

    def sy(y):
        return top + (max_y - float(y)) * scale

    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width:.0f}" '
        f'height="{height:.0f}" viewBox="0 0 {width:.0f} {height:.0f}">',
        '<rect width="100%" height="100%" fill="#ffffff"/>',
        '<defs><linearGradient id="snr" x1="0" x2="1" y1="0" y2="0">'
        '<stop offset="0" stop-color="#2166ac"/>'
        '<stop offset="0.5" stop-color="#7f8c8d"/>'
        '<stop offset="1" stop-color="#d73027"/>'
        "</linearGradient></defs>",
        f'<rect x="{margin:.1f}" y="{top:.1f}" width="{map_w:.1f}" '
        f'height="{map_h:.1f}" fill="#fcfcfc" stroke="#dddddd" stroke-width="1"/>',
    ]

    # Modelled links first, so the measured evidence sits on top of them.
    intercept = model["intercept_1km_db"] - correction
    exponent = model["exponent"]
    sigma = model["sigma_db"]
    modelled_count = 0
    for pair in sorted(pair_snr, key=lambda p: sorted(p)):
        if pair in measured_snr:
            continue
        i, j = sorted(pair)
        values = pair_snr[pair]
        if mode == "sim":
            # The simulator keeps a pair when either direction clears the floor.
            if max(values) < floor:
                continue
            occupancy = _snr_colour(max(values))
            stroke_width = 0.55
            opacity = 0.38
        else:
            distance = _distance_m(ordered[i], ordered[j])
            if distance > radius_m:
                continue
            mu = intercept - 10.0 * exponent * _log_distance(distance)
            p_receive = 0.5 * math.erfc(
                -(mu - floor) / (sigma * math.sqrt(2.0))
            )
            if p_receive < 0.5:
                continue
            occupancy = "#9aa4ad"
            stroke_width = 0.45
            opacity = 0.32
        parts.append(
            f'<line x1="{sx(ordered[i]["x"]):.2f}" y1="{sy(ordered[i]["y"]):.2f}" '
            f'x2="{sx(ordered[j]["x"]):.2f}" y2="{sy(ordered[j]["y"]):.2f}" '
            f'stroke="{occupancy}" stroke-width="{stroke_width:.2f}" '
            f'opacity="{opacity:.2f}"/>'
        )
        modelled_count += 1

    # Measured links, one line per unordered pair, coloured by their mean SNR.
    measured_count = 0
    for pair in sorted(measured_snr, key=lambda p: sorted(p)):
        values = pair_snr.get(pair, measured_snr[pair])
        if mode == "sim" and max(values) < floor:
            continue
        i, j = sorted(pair)
        snr = statistics.mean(measured_snr[pair])
        parts.append(
            f'<line x1="{sx(ordered[i]["x"]):.2f}" y1="{sy(ordered[i]["y"]):.2f}" '
            f'x2="{sx(ordered[j]["x"]):.2f}" y2="{sy(ordered[j]["y"]):.2f}" '
            f'stroke="{_snr_colour(snr)}" stroke-width="1.7" opacity="0.9"/>'
        )
        measured_count += 1

    for index, node in enumerate(ordered):
        kind = node.get("kind") or ("observer" if node.get("archive") else "repeater")
        colour, radius = _NODE_STYLE.get(kind, _NODE_STYLE["repeater"])
        parts.append(
            f'<circle cx="{sx(node["x"]):.2f}" cy="{sy(node["y"]):.2f}" '
            f'r="{radius:.1f}" fill="{colour}" stroke="#ffffff" stroke-width="0.7"/>'
        )
        parts.append(
            f'<text x="{sx(node["x"]) + radius + 1.5:.2f}" '
            f'y="{sy(node["y"]) - radius - 1.0:.2f}" font-size="8" '
            f'font-family="sans-serif" fill="#333333">{index}</text>'
        )

    # Title and subtitle.
    if mode == "sim":
        title = (
            f"uk-mesh-region topology - {measured_count} measured links, "
            f"{modelled_count} modelled-usable links, {len(ordered)} nodes, "
            f"{len(built['archives'])} archives"
        )
        note = (
            "node labels are anonymised indices; links are the ones the run uses, "
            f"SNR >= {floor:.1f} dB in either direction"
        )
    else:
        title = (
            f"uk-mesh-region topology - {measured_count} measured links, "
            f"{modelled_count} modelled links (mean), {len(ordered)} nodes, "
            f"{len(built['archives'])} archives"
        )
        note = (
            "node labels are anonymised indices; modelled links are "
            "P(receive) >= 0.5"
        )
    subtitle = (
        f"log-distance fit: exponent {report['exponent']:.2f}, "
        f"sigma {report['sigma_db']:.1f} dB; model radius {radius_m / 1000.0:.0f} km"
    )
    parts.append(
        f'<text x="{margin:.1f}" y="34" font-size="21" font-family="sans-serif" '
        f'font-weight="bold" fill="#111111">{escape(title)}</text>'
    )
    parts.append(
        f'<text x="{margin:.1f}" y="58" font-size="13" font-family="sans-serif" '
        f'fill="#444444">{escape(subtitle)}</text>'
    )
    parts.append(
        f'<text x="{margin:.1f}" y="80" font-size="11" font-family="sans-serif" '
        f'fill="#666666">{escape(note)}</text>'
    )

    # Scale bar: the largest round length under a quarter of the map width.
    bar_m = 1000.0
    for candidate in (1000.0, 2000.0, 5000.0, 10000.0, 20000.0, 50000.0):
        if candidate * scale <= map_w * 0.25:
            bar_m = candidate
    bar_px = bar_m * scale
    bar_x = margin + 12.0
    bar_y = height - 34.0
    parts.append(
        f'<line x1="{bar_x:.1f}" y1="{bar_y:.1f}" x2="{bar_x + bar_px:.1f}" '
        f'y2="{bar_y:.1f}" stroke="#222222" stroke-width="2"/>'
    )
    parts.append(
        f'<line x1="{bar_x:.1f}" y1="{bar_y - 5:.1f}" x2="{bar_x:.1f}" '
        f'y2="{bar_y + 5:.1f}" stroke="#222222" stroke-width="2"/>'
    )
    parts.append(
        f'<line x1="{bar_x + bar_px:.1f}" y1="{bar_y - 5:.1f}" '
        f'x2="{bar_x + bar_px:.1f}" y2="{bar_y + 5:.1f}" '
        'stroke="#222222" stroke-width="2"/>'
    )
    parts.append(
        f'<text x="{bar_x:.1f}" y="{bar_y - 10:.1f}" font-size="11" '
        f'font-family="sans-serif" fill="#222222">{bar_m / 1000.0:.0f} km</text>'
    )

    # Legend across the bottom, with the SNR ramp both link kinds use.
    legend_y = height - 74.0
    items = [
        ("observer", "archive / observer"),
        ("repeater", "repeater"),
        ("room", "room"),
        ("companion", "companion"),
    ]
    x = margin
    for kind, label in items:
        colour, radius = _NODE_STYLE[kind]
        parts.append(
            f'<circle cx="{x + 6:.1f}" cy="{legend_y:.1f}" r="{radius:.1f}" '
            f'fill="{colour}" stroke="#ffffff" stroke-width="0.7"/>'
        )
        parts.append(
            f'<text x="{x + 16:.1f}" y="{legend_y + 4:.1f}" font-size="11" '
            f'font-family="sans-serif" fill="#333333">{escape(label)}</text>'
        )
        x += 145.0
    parts.append(
        f'<line x1="{x:.1f}" y1="{legend_y:.1f}" x2="{x + 30:.1f}" '
        f'y2="{legend_y:.1f}" stroke="#7f8c8d" stroke-width="1.7"/>'
    )
    parts.append(
        f'<text x="{x + 36:.1f}" y="{legend_y + 4:.1f}" font-size="11" '
        'font-family="sans-serif" fill="#333333">measured link</text>'
    )
    x += 120.0
    parts.append(
        f'<rect x="{x:.1f}" y="{legend_y - 4:.1f}" width="54" height="8" '
        'fill="url(#snr)" stroke="#bbbbbb" stroke-width="0.5"/>'
    )
    parts.append(
        f'<text x="{x:.1f}" y="{legend_y + 14:.1f}" font-size="9" '
        'font-family="sans-serif" fill="#555555">-15 dB</text>'
    )
    parts.append(
        f'<text x="{x + 32:.1f}" y="{legend_y + 14:.1f}" font-size="9" '
        'font-family="sans-serif" fill="#555555">+10 dB</text>'
    )
    x += 130.0
    parts.append(
        f'<line x1="{x:.1f}" y1="{legend_y:.1f}" x2="{x + 30:.1f}" '
        f'y2="{legend_y:.1f}" stroke="#7f8c8d" stroke-width="0.6" opacity="0.5"/>'
    )
    label = (
        "modelled link (usable)"
        if mode == "sim"
        else "modelled P(receive) &gt;= 0.5"
    )
    parts.append(
        f'<text x="{x + 36:.1f}" y="{legend_y + 4:.1f}" font-size="11" '
        f'font-family="sans-serif" fill="#333333">{label}</text>'
    )
    parts.append("</svg>")

    text = "\n".join(parts) + "\n"
    path.write_text(text, encoding="utf-8")
    return path


def load_topology(path):
    """A Scenario carrying the file's points, roles, archives and directed link SNRs."""
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    rows = sorted(payload["nodes"], key=lambda row: int(row["index"]))
    points = [(float(row["x"]), float(row["y"])) for row in rows]
    roles = [str(row.get("role") or "CLIENT") for row in rows]
    archives = [int(row["index"]) for row in rows if row.get("archive")]
    links = {
        (int(row["a"]), int(row["b"])): float(row["snr"])
        for row in payload.get("links", [])
    }
    return Scenario(
        name=f"topology:{Path(path).stem}",
        points=points,
        antenna_height=[],
        roles=roles,
        archives=archives,
        links=links,
        fixed_geometry=True,
    )


def _format_report(built, correction_db):
    report = built["report"]
    ordered = built["ordered"]
    roles = {}
    for node in ordered:
        roles[node["role"]] = roles.get(node["role"], 0) + 1
    role_text = ", ".join(f"{role}={count}" for role, count in sorted(roles.items()))
    return "\n".join(
        [
            "uk-mesh-region topology",
            f"  nodes: {len(ordered)}",
            f"  archives: {len(built['archives'])}",
            f"  roles: {role_text}",
            f"  measured links: {report['links']}",
            f"  non-links in fit: {report['non_links']}",
            f"  directed links written: {len(built['directed'])}",
            f"  path-loss fit (left-censored at {report['decode_floor_db']:.1f} dB SNR):",
            f"    exponent: {report['exponent']:.3f}",
            f"    intercept at 1 km: {report['intercept_1km_db']:.2f} dB",
            f"    sigma: {report['sigma_db']:.2f} dB",
            f"    correlation: {report['correlation']:.3f}",
            (
                "    residuals: mean "
                f"{report['residual_mean_db']:.2f} dB, RMS {report['residual_rms_db']:.2f} dB, "
                f"median |e| {report['residual_median_abs_db']:.2f} dB"
            ),
            (
                f"  coding correction: -{correction_db:.1f} dB "
                "(MeshCore CR4/8 -> NARROW_SLOW CR4/6)"
            ),
        ]
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--links",
        default="/home/user/mesh-corpus/uk-mesh-region/network-links-uk-mesh-region.json",
    )
    parser.add_argument(
        "--corescope",
        default="/home/user/mesh-corpus/uk-mesh-region/corescope-nodes-20261126.json",
    )
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    parser.add_argument("--svg", default=str(DEFAULT_SVG))
    parser.add_argument(
        "--svg-mode",
        choices=("sim", "mean"),
        default="sim",
        help="'sim' draws the links the simulator uses; 'mean' keeps the old mean-prediction view",
    )
    parser.add_argument("--floor-db", type=float, default=FLOOR_DB)
    parser.add_argument(
        "--coding-correction-db", type=float, default=CODING_CORRECTION_DB
    )
    parser.add_argument("--radius-km", type=float, default=RADIUS_M / 1000.0)
    args = parser.parse_args(argv)

    links = json.loads(Path(args.links).read_text(encoding="utf-8"))
    core = json.loads(Path(args.corescope).read_text(encoding="utf-8"))
    built = build_topology(
        links,
        core,
        floor_db=args.floor_db,
        correction_db=args.coding_correction_db,
        radius_m=args.radius_km * 1000.0,
    )
    path = write_topology(
        args.out,
        built,
        floor_db=args.floor_db,
        correction_db=args.coding_correction_db,
        radius_m=args.radius_km * 1000.0,
    )
    svg_path = write_svg(
        args.svg, built, radius_m=args.radius_km * 1000.0, mode=args.svg_mode
    )
    print(_format_report(built, args.coding_correction_db))
    print(f"  wrote: {path}")
    print(f"  wrote: {svg_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
