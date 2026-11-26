"""Anonymised simulator topology from the uk-mesh-region mesh observatory.

The link file holds observer-to-node links with a measured median SNR, and a set of positioned
nodes. The CoreScope snapshot fills in nodes the observers did not report. Recorded multi-byte
paths add hop segments: their ends are matched to positioned nodes, and ends with no match become
their own nodes. Everything derived from them is written as indices, local metres and statistics -
never a name, a key or a latitude.

Two fits live here. The SNR fit is a left-censored log-distance model: a measured link contributes
its SNR; a node the observers know about but did not hear contributes only the fact that its SNR is
under the decode floor. Censoring uses the link file's last-hop nodes rather than every CoreScope
infill node: a node that never appears in the link file may simply not have transmitted, so its
absence is not evidence that an observer failed to hear it. The range model is fitted on link
existence instead: recorded hops are positives, and active node pairs in the same distance range
that were never seen are negatives. That answers how far links actually reach, which the observer
SNR fit under-predicts because most of its evidence is short observer links.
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
MATCH_RADIUS_M = 50.0
MERGE_RADIUS_M = 100.0
MIN_HOP_COUNT = 5
LONG_HOP_M = 60000.0
LONG_HOP_MIN_COUNT = 50
EXISTENCE_SALT = 0x51ED2701
SNR_SALT = 0x2545F491
DEFAULT_LINKS = Path("/home/user/mesh-corpus/uk-mesh-region/network-links-uk-mesh-region.json")
DEFAULT_CORESCOPE = Path("/home/user/mesh-corpus/uk-mesh-region/corescope-nodes-20261126.json")
DEFAULT_SEGMENTS = Path("/home/user/mesh-corpus/uk-mesh-region/multihop-paths-uk-mesh-region.json")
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


def _haversine_m(lat_a, lon_a, lat_b, lon_b):
    lat_a, lon_a, lat_b, lon_b = map(
        math.radians, (lat_a, lon_a, lat_b, lon_b)
    )
    dlat = lat_b - lat_a
    dlon = lon_b - lon_a
    h = (
        math.sin(dlat / 2.0) ** 2
        + math.cos(lat_a) * math.cos(lat_b) * math.sin(dlon / 2.0) ** 2
    )
    return 2.0 * EARTH_RADIUS_M * math.asin(min(1.0, math.sqrt(h)))


def _nearest_node(nodes, lat, lon):
    best_key, best_distance = None, math.inf
    for key, node in nodes.items():
        distance = _haversine_m(lat, lon, node["lat"], node["lon"])
        if distance < best_distance:
            best_key, best_distance = key, distance
    return best_key, best_distance


def _add_hop_node(nodes, lat, lon):
    base = f"hop:{lat:.7f},{lon:.7f}"
    key, suffix = base, 0
    while key in nodes:
        suffix += 1
        key = f"{base}#{suffix}"
    nodes[key] = {
        "lat": float(lat),
        "lon": float(lon),
        "role": "REPEATER",
        "kind": "repeater",
        "archive": False,
    }
    return key


def _match_segments(segments, nodes):
    """Resolve each segment's ends to node keys, adding unmatched ends as repeater nodes."""
    pairs = []
    for segment in segments or []:
        positions = segment.get("positions") or []
        if len(positions) != 2:
            continue
        try:
            count = int(segment.get("count", 0))
        except (TypeError, ValueError):
            continue
        keys = []
        for position in positions:
            try:
                lat, lon = float(position[0]), float(position[1])
            except (TypeError, ValueError, IndexError):
                keys = []
                break
            key, distance = _nearest_node(nodes, lat, lon)
            if key is None or distance > MATCH_RADIUS_M:
                key = _add_hop_node(nodes, lat, lon)
            keys.append(key)
        if len(keys) == 2:
            pairs.append((keys[0], keys[1], count))
    return pairs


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


def _softplus(x):
    if x > 0.0:
        return x + math.log1p(math.exp(-x))
    return math.log1p(math.exp(x))


def _sigmoid(z):
    if z >= 0.0:
        return 1.0 / (1.0 + math.exp(-z))
    e = math.exp(z)
    return e / (1.0 + e)


def _existence_nll(intercept, slope, positives, negatives):
    total = 0.0
    for distance in positives:
        total += _softplus(-(intercept + slope * _log_distance(distance)))
    for distance in negatives:
        total += _softplus(intercept + slope * _log_distance(distance))
    return total


def fit_existence(positives, negatives):
    """Fit P(link | log-distance) by logistic regression on existence evidence.

    Positives are recorded hop distances, negatives are active pairs in the same distance range
    that were never seen. The slope is constrained to be negative: links get rarer with distance.
    """
    xs = [_log_distance(distance) for distance in positives]
    xn = [_log_distance(distance) for distance in negatives]
    intercept, slope = -1.0, -1.0
    current = _existence_nll(intercept, slope, positives, negatives)
    for _ in range(200):
        g0 = g1 = h00 = h01 = h11 = 0.0
        for x in xs:
            p = _sigmoid(intercept + slope * x)
            weight = p * (1.0 - p)
            g0 += p - 1.0
            g1 += (p - 1.0) * x
            h00 += weight
            h01 += weight * x
            h11 += weight * x * x
        for x in xn:
            p = _sigmoid(intercept + slope * x)
            weight = p * (1.0 - p)
            g0 += p
            g1 += p * x
            h00 += weight
            h01 += weight * x
            h11 += weight * x * x
        determinant = h00 * h11 - h01 * h01
        if determinant <= 1e-12:
            break
        step_a = (h11 * g0 - h01 * g1) / determinant
        step_b = (-h01 * g0 + h00 * g1) / determinant
        scale = 1.0
        while scale > 1e-6:
            trial_a = intercept - scale * step_a
            trial_b = slope - scale * step_b
            if trial_b < 0.0 and trial_b > -50.0 and abs(trial_a) < 200.0:
                trial = _existence_nll(trial_a, trial_b, positives, negatives)
                if trial <= current + 1e-12:
                    intercept, slope = trial_a, trial_b
                    current = trial
                    break
            scale *= 0.5
        if abs(step_a) + abs(step_b) < 1e-10:
            break

    model = {
        "intercept": intercept,
        "slope": slope,
    }
    probabilities = {
        f"p_link_{km}km": round(
            _sigmoid(intercept + slope * _log_distance(km * 1000.0)), 4
        )
        for km in (5, 10, 20, 40)
    }
    report = {
        "form": "logistic in log10(distance_km)",
        "intercept": round(intercept, 4),
        "slope_per_decade": round(slope, 4),
        "positives": len(positives),
        "negatives": len(negatives),
        "distance_min_km": round(min(positives) / 1000.0, 4),
        "distance_max_km": round(max(positives) / 1000.0, 4),
        "nll": round(current, 4),
    }
    report.update(probabilities)
    return model, report


def _pair_uniform(i, j, salt):
    lo, hi = sorted((int(i), int(j)))
    seed = (lo * 0x9E3779B1) ^ (hi * 0x85EBCA6B) ^ int(salt)
    return random.Random(seed).random()


def _pair_probability(model, distance):
    return _sigmoid(
        model["intercept"] + model["slope"] * _log_distance(distance)
    )


def _normal_isf(q):
    """Inverse survival function of the standard normal, stable in the far tail."""
    q = min(max(float(q), 1e-300), 1.0)
    if q >= 1e-12:
        return statistics.NormalDist().inv_cdf(1.0 - q)
    z = math.sqrt(max(2.0 * math.log(1.0 / (q * math.sqrt(2.0 * math.pi))), 1e-12))
    for _ in range(8):
        survival = 0.5 * math.erfc(z / _SQRT2)
        density = math.exp(-0.5 * z * z) / math.sqrt(2.0 * math.pi)
        z += (survival - q) / max(density, 1e-300)
    return z


def _conditional_snr(i, j, mean_db, sigma_db, floor_db):
    """A deterministic shadow draw conditioned on the link clearing the decode floor."""
    if sigma_db <= 0.0:
        return max(float(floor_db), float(mean_db))
    lower = (float(floor_db) - float(mean_db)) / sigma_db
    u = _pair_uniform(i, j, SNR_SALT)
    if lower <= -8.0:
        z = max(lower, statistics.NormalDist().inv_cdf(u))
    elif lower <= 0.0:
        cdf_lower = 0.5 * math.erfc(-lower / _SQRT2)
        probability = cdf_lower + u * (1.0 - cdf_lower)
        z = max(lower, statistics.NormalDist().inv_cdf(min(probability, 1.0 - 1e-15)))
    else:
        survival_lower = 0.5 * math.erfc(lower / _SQRT2)
        z = max(lower, _normal_isf(survival_lower * (1.0 - u)))
    return max(float(floor_db), float(mean_db) + sigma_db * z)


def _shadow_draw(i, j, sigma):
    """Lognormal shadowing seeded by the pair's indices alone, so runs and seeds agree."""
    lo, hi = sorted((int(i), int(j)))
    seed = (lo * 0x9E3779B1) ^ (hi * 0x85EBCA6B) ^ EXISTENCE_SALT
    return random.Random(seed).gauss(0.0, sigma)


def build_topology(links, core, floor_db=FLOOR_DB, correction_db=CODING_CORRECTION_DB,
                   radius_m=RADIUS_M, segments=None):
    nodes_by_key = _collect_nodes(links, core)
    raw_segments = (
        segments.get("segments", []) if isinstance(segments, dict) else (segments or [])
    )
    segment_pairs = _match_segments(raw_segments, nodes_by_key)
    _project(nodes_by_key)
    keys = sorted(nodes_by_key)
    index_of = {key: index for index, key in enumerate(keys)}
    ordered = [nodes_by_key[key] for key in keys]

    measured_directed = {}
    measured_series = {}
    measured_pairs = set()
    for link in links.get("links", []):
        a = str(link.get("node_a_id", "")).lower()
        b = str(link.get("node_b_id", "")).lower()
        if a not in index_of or b not in index_of:
            continue
        i, j = index_of[a], index_of[b]
        snr = float(link["snr"]) - float(correction_db)
        measured_directed[(i, j)] = snr
        measured_series.setdefault(frozenset((i, j)), []).append(snr)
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

    measured_pair_snr = {
        pair: statistics.median(values) for pair, values in measured_series.items()
    }

    recorded_pairs = set()
    recorded_counts = {}
    long_dropped = []
    self_dropped = 0
    below_count = 0
    for a, b, count in segment_pairs:
        if a not in index_of or b not in index_of:
            continue
        i, j = index_of[a], index_of[b]
        if i == j:
            self_dropped += 1
            continue
        if count < MIN_HOP_COUNT:
            below_count += 1
            continue
        distance = _distance_m(ordered[i], ordered[j])
        if distance > LONG_HOP_M and count < LONG_HOP_MIN_COUNT:
            long_dropped.append(
                {"distance_m": round(distance, 1), "count": int(count)}
            )
            continue
        pair = frozenset((i, j))
        recorded_pairs.add(pair)
        recorded_counts[pair] = max(recorded_counts.get(pair, 0), int(count))

    active_keys = {
        _key(record)
        for record in links.get("observers", []) + links.get("lastHopNodes", [])
        if _key(record) in index_of
    }
    for a, b, _ in segment_pairs:
        if a in index_of:
            active_keys.add(a)
        if b in index_of:
            active_keys.add(b)

    existence_model = None
    existence_report = None
    if recorded_pairs:
        positives = []
        for pair in recorded_pairs:
            i, j = sorted(pair)
            positives.append(_distance_m(ordered[i], ordered[j]))
        seen = set(recorded_pairs) | set(measured_pairs)
        active = sorted(index_of[key] for key in active_keys if key in index_of)
        low, high = min(positives), max(positives)
        negatives = []
        for x in range(len(active)):
            for y in range(x + 1, len(active)):
                i, j = active[x], active[y]
                if frozenset((i, j)) in seen:
                    continue
                distance = _distance_m(ordered[i], ordered[j])
                if low <= distance <= high:
                    negatives.append(distance)
        if negatives:
            existence_model, existence_report = fit_existence(positives, negatives)
            existence_report["active_nodes"] = len(active)

    directed = {}
    for pair, snr in measured_pair_snr.items():
        i, j = sorted(pair)
        directed[(i, j)] = snr
        directed[(j, i)] = snr

    for pair in sorted(recorded_pairs, key=lambda p: sorted(p)):
        if pair in measured_pair_snr:
            continue
        i, j = sorted(pair)
        distance = _distance_m(ordered[i], ordered[j])
        mean = intercept - 10.0 * exponent * _log_distance(distance)
        if existence_model is not None:
            snr = _conditional_snr(i, j, mean, sigma, floor_db)
        else:
            snr = mean + _shadow_draw(i, j, sigma)
        directed[(i, j)] = snr
        directed[(j, i)] = snr

    pair_probability = {}
    for i in range(len(ordered)):
        for j in range(i + 1, len(ordered)):
            pair = frozenset((i, j))
            if pair in measured_pair_snr or pair in recorded_pairs:
                continue
            distance = _distance_m(ordered[i], ordered[j])
            if distance > radius_m:
                continue
            if existence_model is None:
                snr = (
                    intercept
                    - 10.0 * exponent * _log_distance(distance)
                    + _shadow_draw(i, j, sigma)
                )
                directed[(i, j)] = snr
                directed[(j, i)] = snr
                continue
            probability = _pair_probability(existence_model, distance)
            pair_probability[pair] = probability
            if _pair_uniform(i, j, EXISTENCE_SALT) >= probability:
                continue
            mean = intercept - 10.0 * exponent * _log_distance(distance)
            snr = _conditional_snr(i, j, mean, sigma, floor_db)
            directed[(i, j)] = snr
            directed[(j, i)] = snr

    archives = [index for index, node in enumerate(ordered) if node["archive"]]
    hop_report = {
        "segments_total": len(raw_segments),
        "segments_below_min_count": below_count,
        "segments_self": self_dropped,
        "dropped_long_hops": long_dropped,
        "recorded_links": len(recorded_pairs),
        "nodes_added": sum(1 for key in index_of if key.startswith("hop:")),
    }
    return {
        "ordered": ordered,
        "archives": archives,
        "measured_directed": measured_directed,
        "measured_pair_snr": measured_pair_snr,
        "measured_pairs": measured_pairs,
        "recorded_pairs": recorded_pairs,
        "recorded_counts": recorded_counts,
        "pair_probability": pair_probability,
        "existence": existence_model,
        "existence_report": existence_report,
        "hop_report": hop_report,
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
    measured = built.get("measured_pair_snr", {})
    recorded = built.get("recorded_pairs", set())
    payload = {
        "schema": "sfpp-topology-v2",
        "preset": "NARROW_SLOW",
        "region": "EU_N_868",
        "node_count": len(ordered),
        "archive_count": len(archives),
        "radius_m": float(radius_m),
        "coding_correction_db": float(correction_db),
        "fit": built["report"],
        "existence_fit": built.get("existence_report"),
        "hop_evidence": built.get("hop_report"),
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
                "measured": frozenset((a, b)) in measured,
                "recorded": frozenset((a, b)) in recorded,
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
_KIND_ORDER = ("observer", "repeater", "room", "companion")


def _snr_colour(snr):
    """A sequential scale: weak orange/red, strong dark green."""
    t = min(1.0, max(0.0, (float(snr) + 15.0) / 25.0))
    if t <= 0.5:
        weak = (217.0, 95.0, 14.0)
        mid = (254.0, 224.0, 139.0)
        f = t / 0.5
        rgb = tuple(weak[k] + (mid[k] - weak[k]) * f for k in range(3))
    else:
        mid = (254.0, 224.0, 139.0)
        strong = (26.0, 127.0, 55.0)
        f = (t - 0.5) / 0.5
        rgb = tuple(mid[k] + (strong[k] - mid[k]) * f for k in range(3))
    return "#" + "".join(f"{int(round(c)):02x}" for c in rgb)


def _nice_step(span):
    raw = max(float(span) / 6.0, 1.0)
    power = 10.0 ** math.floor(math.log10(raw))
    for multiplier in (1.0, 2.0, 5.0, 10.0):
        if power * multiplier >= raw:
            return power * multiplier
    return power * 10.0


def _cluster_nodes(ordered, archives, threshold=MERGE_RADIUS_M):
    """Merge nodes within `threshold` metres into one map marker, preserving indices."""
    count = len(ordered)
    parent = list(range(count))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(x, y):
        root_x, root_y = find(x), find(y)
        if root_x != root_y:
            parent[max(root_x, root_y)] = min(root_x, root_y)

    for i in range(count):
        for j in range(i + 1, count):
            if _distance_m(ordered[i], ordered[j]) <= threshold:
                union(i, j)

    groups = {}
    for index in range(count):
        groups.setdefault(find(index), []).append(index)

    archive_set = set(archives)
    clusters = []
    for members in groups.values():
        members.sort()
        kinds = {}
        for index in members:
            node = ordered[index]
            kind = node.get("kind") or (
                "observer" if node.get("archive") else "repeater"
            )
            kinds[kind] = kinds.get(kind, 0) + 1
        archive_members = [index for index in members if index in archive_set]
        if archive_members:
            kind = "observer"
        else:
            kind = max(_KIND_ORDER, key=lambda name: (kinds.get(name, 0), -_KIND_ORDER.index(name)))
        clusters.append(
            {
                "members": members,
                "x": sum(ordered[i]["x"] for i in members) / len(members),
                "y": sum(ordered[i]["y"] for i in members) / len(members),
                "kind": kind,
                "archives": archive_members,
                "count": len(members),
            }
        )
    clusters.sort(key=lambda cluster: cluster["members"][0])
    return clusters


def write_svg(path, built, radius_m=RADIUS_M, width=1100.0, mode="sim",
              labels="archives"):
    """A plain SVG map: projected metres, anonymised indices, roles and link evidence.

    Modelled pairs are faint and scaled by their existence probability; recorded hops are the
    main network layer, with line width set by log(count); measured links are coloured by SNR.
    Nodes within 100 m share a marker. Only archive indices are labelled unless `labels="all"`.
    """
    if mode not in ("sim", "mean"):
        raise ValueError(f"unknown SVG mode {mode!r}; expected 'sim' or 'mean'")
    if labels not in ("archives", "all", "none"):
        raise ValueError(f"unknown label mode {labels!r}; expected 'archives', 'all' or 'none'")
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    ordered = built["ordered"]
    report = built["report"]
    model = built["model"]
    correction = built["correction_db"]
    floor = report["decode_floor_db"]

    measured_snr = dict(built.get("measured_pair_snr") or {})
    if not measured_snr:
        for (i, j), snr in built["measured_directed"].items():
            measured_snr.setdefault(frozenset((i, j)), []).append(float(snr))
        measured_snr = {
            pair: statistics.median(values) for pair, values in measured_snr.items()
        }
    pair_snr = {}
    for (i, j), snr in built["directed"].items():
        pair_snr.setdefault(frozenset((i, j)), []).append(float(snr))
    recorded_pairs = set(built.get("recorded_pairs") or set())
    recorded_counts = built.get("recorded_counts") or {}
    pair_probability = built.get("pair_probability") or {}
    existence = built.get("existence")
    existence_report = built.get("existence_report")

    clusters = _cluster_nodes(ordered, built["archives"])

    xs = [node["x"] for node in ordered]
    ys = [node["y"] for node in ordered]
    min_x, max_x = min(xs), max(xs)
    min_y, max_y = min(ys), max(ys)
    span_x = max(max_x - min_x, 1.0)
    span_y = max(max_y - min_y, 1.0)
    margin = 55.0
    top = 112.0
    bottom = 175.0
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
        '<stop offset="0" stop-color="#d95f0e"/>'
        '<stop offset="0.5" stop-color="#fee08b"/>'
        '<stop offset="1" stop-color="#1a7f37"/>'
        "</linearGradient></defs>",
        f'<rect x="{margin:.1f}" y="{top:.1f}" width="{map_w:.1f}" '
        f'height="{map_h:.1f}" fill="#fcfcfc" stroke="#dddddd" stroke-width="1"/>',
    ]

    # A light relative km grid. Labels count from the map's lower-left corner, not from lat/lon.
    step = _nice_step(max(span_x, span_y))
    grid_labels = []
    k = 0
    while k * step <= span_x + 1e-6:
        x = margin + k * step * scale
        parts.append(
            f'<line x1="{x:.2f}" y1="{top:.1f}" x2="{x:.2f}" '
            f'y2="{top + map_h:.1f}" stroke="#eeeeee" stroke-width="0.7"/>'
        )
        if k > 0:
            grid_labels.append(
                f'<text x="{x:.2f}" y="{top + map_h + 13:.1f}" font-size="9" '
                f'font-family="sans-serif" fill="#999999" text-anchor="middle">'
                f"{k * step / 1000.0:.0f}</text>"
            )
        k += 1
    k = 0
    while k * step <= span_y + 1e-6:
        y = top + map_h - k * step * scale
        parts.append(
            f'<line x1="{margin:.1f}" y1="{y:.2f}" '
            f'x2="{margin + map_w:.1f}" y2="{y:.2f}" '
            f'stroke="#eeeeee" stroke-width="0.7"/>'
        )
        if k > 0:
            grid_labels.append(
                f'<text x="{margin + 3:.1f}" y="{y + 3:.1f}" font-size="9" '
                f'font-family="sans-serif" fill="#999999">'
                f"{k * step / 1000.0:.0f}</text>"
            )
        k += 1
    grid_labels.append(
        f'<text x="{margin + map_w - 2:.1f}" y="{top + map_h + 13:.1f}" '
        'font-size="9" font-family="sans-serif" fill="#999999" '
        'text-anchor="end">km</text>'
    )
    parts.extend(grid_labels)

    def line(i, j, stroke, width, opacity):
        parts.append(
            f'<line x1="{sx(ordered[i]["x"]):.2f}" y1="{sy(ordered[i]["y"]):.2f}" '
            f'x2="{sx(ordered[j]["x"]):.2f}" y2="{sy(ordered[j]["y"]):.2f}" '
            f'stroke="{stroke}" stroke-width="{width:.2f}" '
            f'opacity="{opacity:.2f}"/>'
        )

    # Modelled pairs: faint, and only their upper probability band.
    modelled_count = 0
    if existence is not None and pair_probability:
        for pair in sorted(pair_probability, key=lambda p: sorted(p)):
            probability = float(pair_probability[pair])
            if probability < 0.5:
                continue
            if probability >= 0.8:
                stroke, stroke_width, opacity = "#8a969f", 1.0, 0.42
            else:
                stroke, stroke_width, opacity = "#9aa4ad", 0.55, 0.16
            i, j = sorted(pair)
            line(i, j, stroke, stroke_width, opacity)
            modelled_count += 1
    else:
        for pair in sorted(pair_snr, key=lambda p: sorted(p)):
            if pair in measured_snr or pair in recorded_pairs:
                continue
            values = pair_snr[pair]
            if mode == "sim" and max(values) < floor:
                continue
            i, j = sorted(pair)
            line(i, j, "#9aa4ad", 0.55, 0.32)
            modelled_count += 1

    # Recorded hops: the main network layer, width set by log(count).
    recorded_count = 0
    for pair in sorted(recorded_pairs, key=lambda p: sorted(p)):
        i, j = sorted(pair)
        count = max(int(recorded_counts.get(pair, MIN_HOP_COUNT)), MIN_HOP_COUNT)
        stroke_width = 0.7 + 0.8 * math.log10(count / MIN_HOP_COUNT)
        line(i, j, "#2f4b7c", stroke_width, 0.82)
        recorded_count += 1

    # Measured links on top, coloured by their median SNR.
    measured_count = 0
    for pair in sorted(measured_snr, key=lambda p: sorted(p)):
        values = pair_snr.get(pair, [measured_snr[pair]])
        if mode == "sim" and max(values) < floor:
            continue
        i, j = sorted(pair)
        line(i, j, _snr_colour(measured_snr[pair]), 1.9, 0.95)
        measured_count += 1

    # Merged node markers, with only archive indices labelled by default.
    for cluster in clusters:
        kind = cluster["kind"]
        colour, base_radius = _NODE_STYLE.get(kind, _NODE_STYLE["repeater"])
        radius = base_radius * min(1.8, 1.0 + 0.35 * math.log2(max(cluster["count"], 1)))
        cx, cy = sx(cluster["x"]), sy(cluster["y"])
        if kind == "observer":
            parts.append(
                f'<circle cx="{cx:.2f}" cy="{cy:.2f}" r="7.0" fill="#ffffff" '
                'stroke="#111111" stroke-width="2.4"/>'
            )
        else:
            parts.append(
                f'<circle cx="{cx:.2f}" cy="{cy:.2f}" r="{radius:.1f}" '
                f'fill="{colour}" stroke="#ffffff" stroke-width="0.7"/>'
            )
        if cluster["count"] > 1:
            parts.append(
                f'<text x="{cx:.2f}" y="{cy + 2.4:.2f}" font-size="7" '
                'font-family="sans-serif" text-anchor="middle" '
                f'fill="{"#111111" if kind == "observer" else "#ffffff"}">'
                f'{cluster["count"]}</text>'
            )
        if labels == "none":
            label_indices = []
        elif labels == "all":
            label_indices = cluster["members"]
        else:
            label_indices = cluster["archives"]
        if label_indices:
            label = ",".join(str(index) for index in sorted(label_indices))
            bold = "bold" if cluster["archives"] else "normal"
            parts.append(
                f'<text x="{cx + 9.0:.2f}" y="{cy - 7.0:.2f}" font-size="9" '
                f'font-family="sans-serif" font-weight="{bold}" fill="#222222">'
                f"{label}</text>"
            )

    # Title and subtitle, split so the counts never run past the sheet.
    title = (
        f"uk-mesh-region topology - {measured_count} measured links, "
        f"{recorded_count} recorded hops, {modelled_count} modelled links"
    )
    counts = (
        f"{len(ordered)} nodes, {len(built['archives'])} archives, "
        f"{len(clusters)} markers"
    )
    subtitle = (
        f"log-distance fit: exponent {report['exponent']:.2f}, "
        f"sigma {report['sigma_db']:.1f} dB; model radius {radius_m / 1000.0:.0f} km"
    )
    if existence_report:
        note = (
            "existence P(link): "
            f"5 km {existence_report['p_link_5km']:.2f}, "
            f"10 km {existence_report['p_link_10km']:.2f}, "
            f"20 km {existence_report['p_link_20km']:.2f}, "
            f"40 km {existence_report['p_link_40km']:.2f}; "
            "labels: archives" if labels == "archives" else
            "existence P(link): "
            f"5 km {existence_report['p_link_5km']:.2f}, "
            f"10 km {existence_report['p_link_10km']:.2f}, "
            f"20 km {existence_report['p_link_20km']:.2f}, "
            f"40 km {existence_report['p_link_40km']:.2f}; "
            f"labels: {labels}"
        )
    else:
        note = (
            "node labels are anonymised indices; modelled links are the ones the run uses, "
            f"SNR >= {floor:.1f} dB in either direction"
        )
    parts.append(
        f'<text x="{margin:.1f}" y="30" font-size="20" font-family="sans-serif" '
        f'font-weight="bold" fill="#111111">{escape(title)}</text>'
    )
    parts.append(
        f'<text x="{margin:.1f}" y="52" font-size="14" font-family="sans-serif" '
        f'fill="#333333">{escape(counts)}</text>'
    )
    parts.append(
        f'<text x="{margin:.1f}" y="74" font-size="12" font-family="sans-serif" '
        f'fill="#444444">{escape(subtitle)}</text>'
    )
    parts.append(
        f'<text x="{margin:.1f}" y="94" font-size="10" font-family="sans-serif" '
        f'fill="#666666">{escape(note)}</text>'
    )

    # Scale bar: the largest round length under a quarter of the map width.
    bar_m = 1000.0
    for candidate in (1000.0, 2000.0, 5000.0, 10000.0, 20000.0, 50000.0):
        if candidate * scale <= map_w * 0.25:
            bar_m = candidate
    bar_px = bar_m * scale
    bar_x = margin + 12.0
    bar_y = height - 30.0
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

    # Two legend rows: markers and measured links above, recorded and modelled below.
    legend_y1 = height - 124.0
    legend_y2 = height - 88.0
    items = [
        ("observer", "archive / observer"),
        ("repeater", "repeater"),
        ("room", "room"),
        ("companion", "companion"),
    ]
    x = margin
    for kind, label in items:
        colour, radius = _NODE_STYLE[kind]
        if kind == "observer":
            parts.append(
                f'<circle cx="{x + 6:.1f}" cy="{legend_y1:.1f}" r="6.0" '
                'fill="#ffffff" stroke="#111111" stroke-width="2.2"/>'
            )
        else:
            parts.append(
                f'<circle cx="{x + 6:.1f}" cy="{legend_y1:.1f}" r="{radius:.1f}" '
                f'fill="{colour}" stroke="#ffffff" stroke-width="0.7"/>'
            )
        parts.append(
            f'<text x="{x + 16:.1f}" y="{legend_y1 + 4:.1f}" font-size="11" '
            f'font-family="sans-serif" fill="#333333">{escape(label)}</text>'
        )
        x += 140.0
    parts.append(
        f'<line x1="{x:.1f}" y1="{legend_y1:.1f}" x2="{x + 30:.1f}" '
        f'y2="{legend_y1:.1f}" stroke="#1a7f37" stroke-width="1.9"/>'
    )
    parts.append(
        f'<text x="{x + 36:.1f}" y="{legend_y1 + 4:.1f}" font-size="11" '
        'font-family="sans-serif" fill="#333333">measured (SNR)</text>'
    )
    bar_x = x + 190.0
    parts.append(
        f'<text x="{bar_x:.1f}" y="{legend_y1 - 8:.1f}" font-size="9" '
        'font-family="sans-serif" fill="#555555">SNR dB</text>'
    )
    parts.append(
        f'<rect x="{bar_x:.1f}" y="{legend_y1 - 4:.1f}" width="80" height="8" '
        'fill="url(#snr)" stroke="#bbbbbb" stroke-width="0.5"/>'
    )
    parts.append(
        f'<text x="{bar_x:.1f}" y="{legend_y1 + 15:.1f}" font-size="9" '
        'font-family="sans-serif" fill="#555555">-15</text>'
    )
    parts.append(
        f'<text x="{bar_x + 34:.1f}" y="{legend_y1 + 15:.1f}" font-size="9" '
        'font-family="sans-serif" fill="#555555">-2.5</text>'
    )
    parts.append(
        f'<text x="{bar_x + 68:.1f}" y="{legend_y1 + 15:.1f}" font-size="9" '
        'font-family="sans-serif" fill="#555555">+10</text>'
    )

    x = margin
    parts.append(
        f'<line x1="{x:.1f}" y1="{legend_y2:.1f}" x2="{x + 34:.1f}" '
        f'y2="{legend_y2:.1f}" stroke="#2f4b7c" stroke-width="3.0" opacity="0.82"/>'
    )
    parts.append(
        f'<text x="{x + 40:.1f}" y="{legend_y2 + 4:.1f}" font-size="11" '
        'font-family="sans-serif" fill="#333333">recorded hop (width = log count)</text>'
    )
    x += 300.0
    parts.append(
        f'<line x1="{x:.1f}" y1="{legend_y2:.1f}" x2="{x + 30:.1f}" '
        f'y2="{legend_y2:.1f}" stroke="#8a969f" stroke-width="1.0" opacity="0.42"/>'
    )
    parts.append(
        f'<text x="{x + 36:.1f}" y="{legend_y2 + 4:.1f}" font-size="11" '
        'font-family="sans-serif" fill="#333333">modelled P(link) &gt;= 0.5</text>'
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
    hops = built.get("hop_report") or {}
    existence = built.get("existence_report")
    roles = {}
    for node in ordered:
        roles[node["role"]] = roles.get(node["role"], 0) + 1
    role_text = ", ".join(f"{role}={count}" for role, count in sorted(roles.items()))
    lines = [
        "uk-mesh-region topology",
        f"  nodes: {len(ordered)} ({hops.get('nodes_added', 0)} added from hops)",
        f"  archives: {len(built['archives'])}",
        f"  roles: {role_text}",
        f"  measured links: {report['links']}",
        f"  non-links in fit: {report['non_links']}",
        f"  recorded hop segments: {hops.get('segments_total', 0)}",
        f"  recorded links: {hops.get('recorded_links', 0)}",
        (
            "  dropped recorded segments: "
            f"{hops.get('segments_below_min_count', 0)} under {MIN_HOP_COUNT}, "
            f"{hops.get('segments_self', 0)} self, "
            f"{len(hops.get('dropped_long_hops') or [])} long {LONG_HOP_M / 1000.0:.0f} km "
            f"with count under {LONG_HOP_MIN_COUNT}"
        ),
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
    if existence:
        lines.extend(
            [
                (
                    "  existence fit: "
                    f"logistic intercept {existence['intercept']:.3f}, "
                    f"slope {existence['slope_per_decade']:.3f} log-odds per decade, "
                    f"{existence['positives']} positives, "
                    f"{existence['negatives']} negatives"
                ),
                (
                    "    P(link): "
                    f"5 km {existence['p_link_5km']:.3f}, "
                    f"10 km {existence['p_link_10km']:.3f}, "
                    f"20 km {existence['p_link_20km']:.3f}, "
                    f"40 km {existence['p_link_40km']:.3f}"
                ),
            ]
        )
    if hops.get("dropped_long_hops"):
        dropped = ", ".join(
            f"{item['distance_m'] / 1000.0:.1f} km (count {item['count']})"
            for item in hops["dropped_long_hops"]
        )
        lines.append(f"    dropped long hops: {dropped}")
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--links", default=str(DEFAULT_LINKS))
    parser.add_argument("--corescope", default=str(DEFAULT_CORESCOPE))
    parser.add_argument("--segments", default=str(DEFAULT_SEGMENTS))
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    parser.add_argument("--svg", default=str(DEFAULT_SVG))
    parser.add_argument(
        "--svg-mode",
        choices=("sim", "mean"),
        default="sim",
        help="'sim' draws the links the simulator uses; 'mean' keeps the old mean-prediction view",
    )
    parser.add_argument(
        "--svg-labels",
        choices=("archives", "all", "none"),
        default="archives",
        help="which node indices to label on the map",
    )
    parser.add_argument("--floor-db", type=float, default=FLOOR_DB)
    parser.add_argument(
        "--coding-correction-db", type=float, default=CODING_CORRECTION_DB
    )
    parser.add_argument("--radius-km", type=float, default=RADIUS_M / 1000.0)
    args = parser.parse_args(argv)

    links = json.loads(Path(args.links).read_text(encoding="utf-8"))
    core = json.loads(Path(args.corescope).read_text(encoding="utf-8"))
    segments_path = Path(args.segments)
    segments = (
        json.loads(segments_path.read_text(encoding="utf-8"))
        if segments_path.exists()
        else {"segments": []}
    )
    built = build_topology(
        links,
        core,
        floor_db=args.floor_db,
        correction_db=args.coding_correction_db,
        radius_m=args.radius_km * 1000.0,
        segments=segments,
    )
    path = write_topology(
        args.out,
        built,
        floor_db=args.floor_db,
        correction_db=args.coding_correction_db,
        radius_m=args.radius_km * 1000.0,
    )
    svg_path = write_svg(
        args.svg,
        built,
        radius_m=args.radius_km * 1000.0,
        mode=args.svg_mode,
        labels=args.svg_labels,
    )
    print(_format_report(built, args.coding_correction_db))
    print(f"  wrote: {path}")
    print(f"  wrote: {svg_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
