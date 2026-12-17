"""Anonymised simulator topology from the uk-mesh-region mesh observatory.

The link file holds observer-to-node links with a measured median SNR, and a set of positioned
nodes. The CoreScope snapshot fills in nodes the observers did not report. Recorded multi-byte
paths add hop segments: their ends are matched to positioned nodes, and ends with no match become
their own nodes. Everything derived from them is written as indices, local metres and statistics -
never a name, a key or a latitude.

The radio model has two parts. The SNR shape - n, the excess level and the shadowing sigma - is
fitted by regression on the measured observer links alone, so the residual mean is zero and the
fit cannot be pulled by a different population. Recorded hops and observer non-links then test or
tune the decode margin: a hop is a link that was decoded, and a positioned, active node within
range that an observer never measured and no hop touched is evidence of a link below the floor.
Only observer pairs give those non-links; a silent repeater pair may simply have had no traffic.
Five candidates are compared by five-fold held-out validation: free space plus an excess slope and
level, a two-slope breakpoint, a two-ray model on real site heights, and the simulator's
3GPP-suburban and Hata-rural models. A sixth candidate adds a terrain-obstruction term, built from
the SRTM elevation profile along each path (first-Fresnel-zone clearance and ITU single knife-edge
diffraction), with the antenna height above ground fitted over a candidate list. Each candidate's
margin is tuned on training hops and non-links, then held-out hops and non-links are scored
alongside the link RMS. The winner is the lowest-RMS candidate whose link residuals are unbiased
and whose hops and non-links are both at least 80% right. The terrain candidate is only kept if it
raises held-out hop decodability or the non-link share without a worse link RMS or mean residual.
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
# The radio the calibration fits: the uk-mesh-region's own 869.618 MHz, 22 dBm and 3 dBi at each end.
# The link file reports SNR against each observer's band, so a site's floor enters the budget
# directly. Where a record has no `noise_floor`, each site gets a stable value inside the
# -110..-89 dBm band the brief allows: observer sites sit a few dB above the repeater sites.
FREQ_HZ = 869.617981e6
PTX_DBM = 22.0
ANTENNA_GAIN_DBI = 3.0
DEFAULT_NOISE_DBM = -100.0
OBSERVER_NOISE_MIN_DBM = -107.0
OBSERVER_NOISE_MAX_DBM = -105.0
SITE_NOISE_MIN_DBM = -110.0
SITE_NOISE_MAX_DBM = -109.0
# Reported SNR saturates near +12.5 dB on these radios. Treat stronger readings as a lower bound
# rather than a precise measurement, so seven very short links cannot flatten the fitted slope.
SNR_CAP_DB = 12.5
REPEATER_MAST_DEFAULT_M = 10.0
COMPANION_HEIGHT_M = 1.5
COMPANION_GAIN_DBI = 0.0
CV_FOLDS = 5
MIN_DECODABLE_SHARE = 0.8
MAX_MEAN_RESIDUAL_DB = 1.0
MARGIN_MIN_DB = 0.0
MARGIN_MAX_DB = 12.0
MODELLED_LINK_PROBABILITY = 0.8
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
DEFAULT_TERRAIN_DIR = Path("/home/user/mesh-corpus/uk-mesh-region/terrain")
DEFAULT_OUT = Path("/home/user/mesh-corpus/uk-mesh-region/derived/topology-ne-narrow-slow-cal3.json")
DEFAULT_SVG = Path("/home/user/mesh-corpus/uk-mesh-region/derived/ne-topology-cal3.svg")
# Terrain obstruction: the elevation profile along each path, sampled at this many points, with
# a first-Fresnel-zone clearance and the ITU single knife-edge approximation at the worst sample.
# The antenna height above ground is the physical knob the fit is allowed to move; the candidate
# list is the (coarse) search space, since a path's obstruction is not smooth in that height.
TERRAIN_MODEL = "fspl-excess+terrain"
TERRAIN_PROFILE_SAMPLES = 32
TERRAIN_ANTENNA_HEIGHTS_M = (2.0, 3.0, 5.0, 8.0, 12.0, 20.0, 30.0)
TERRAIN_DEFAULT_ANTENNA_HEIGHT_M = 5.0
TERRAIN_MAX_LOSS_DB = 35.0
TERRAIN_EFFECTIVE_EARTH_RADIUS_MULTIPLIER = 4.0 / 3.0
TERRAIN_FRESNEL_CLEARANCE = 0.6
# Per-packet SNR jitter: a link with at least this many observations gets the spread its min and
# max show, estimated as range / 4; a recorded hop or a sparse link gets the run's stated default.
JITTER_MIN_SAMPLES = 3
JITTER_RANGE_TO_SD = 4.0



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


def _is_active(record):
    """Whether the snapshot saw this node relay anything in the last hour or day."""
    for field in ("relay_count_1h", "relay_count_24h"):
        value = record.get(field)
        if isinstance(value, (int, float)) and value > 0:
            return True
    return False


def _fallback_noise(key, low, high):
    """A stable per-site floor inside the allowed band when no snapshot value exists."""
    fraction = random.Random(str(key)).random()
    return round(low + (high - low) * fraction, 3)


def _collect_nodes(links, core):
    nodes = {}

    def add(record, archive=False):
        key = _key(record)
        if not _positioned(record):
            return
        lat, lon = float(record["lat"]), float(record["lon"])
        if not _in_box(lat, lon):
            return
        elevation = record.get("elevation_m")
        elevation = float(elevation) if isinstance(elevation, (int, float)) else None
        noise = record.get("noise_floor")
        noise = float(noise) if isinstance(noise, (int, float)) else None
        active = _is_active(record)
        if key not in nodes:
            nodes[key] = {
                "lat": lat,
                "lon": lon,
                "role": _role(record),
                "kind": "observer" if archive else _kind(record),
                "archive": bool(archive),
                "elevation_m": elevation,
                "noise_dbm": noise,
                "noise_known": noise is not None,
                "active": active,
            }
        else:
            existing_elevation = nodes[key].get("elevation_m")
            if existing_elevation is not None:
                elevation = existing_elevation
            if elevation is not None:
                nodes[key]["elevation_m"] = elevation
            if nodes[key].get("noise_dbm") is None and noise is not None:
                nodes[key]["noise_dbm"] = noise
                nodes[key]["noise_known"] = True
            if active:
                nodes[key]["active"] = True
            if archive:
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
        "elevation_m": None,
        "noise_dbm": None,
        "noise_known": False,
        "active": False,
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


# ---- the radio model: candidates, fitting and held-out validation --------------------------


def _free_space(distance_m):
    from lib.phy import free_space_path_loss

    return free_space_path_loss(max(float(distance_m), 1e-3), FREQ_HZ)


def _baseline_loss(distance_m, model_id):
    """The simulator's own path-loss function, with its default 1 m antennas."""
    from lib.phy import estimate_path_loss

    class _Conf:
        PATH_LOSS_DISTANCE_FLOOR_M = 0.001
        HM = 1.0

    return estimate_path_loss(_Conf, max(float(distance_m), 0.001), FREQ_HZ,
                              1.0, 1.0, model=model_id)


def _model_loss(name, params, distance_m, heights):
    distance_m = max(float(distance_m), 1e-3)
    if name in ("fspl-excess", TERRAIN_MODEL):
        return (
            _free_space(1000.0)
            + 10.0 * float(params["n"]) * math.log10(distance_m / 1000.0)
            + float(params["excess_db"])
        )
    if name == "two-slope":
        n_close = float(params["n_close"])
        n_far = float(params["n_far"])
        log_break = math.log10(max(float(params["breakpoint_km"]), 1e-3))
        log_distance = _log_distance(distance_m)
        base = _free_space(1000.0) + float(params["excess_db"])
        if log_distance <= log_break:
            return base + 10.0 * n_close * log_distance
        return (
            base
            + 10.0 * n_close * log_break
            + 10.0 * n_far * (log_distance - log_break)
        )
    if name == "two-ray":
        mast = float(params.get("mast_height_m", REPEATER_MAST_DEFAULT_M))
        h_t = float(heights[0]) if heights[0] is not None else mast
        h_r = float(heights[1]) if heights[1] is not None else mast
        two_ray = (
            40.0 * math.log10(distance_m)
            - 20.0 * math.log10(max(h_t, 0.5))
            - 20.0 * math.log10(max(h_r, 0.5))
        )
        return max(_free_space(distance_m), two_ray) + float(params["excess_db"])
    if name == "3gpp-suburban":
        return _baseline_loss(distance_m, 5)
    if name == "hata-rural":
        return _baseline_loss(distance_m, 4)
    raise ValueError(f"unknown radio model {name!r}")


def _predict_mean(name, params, sample):
    loss = _model_loss(name, params, sample["distance_m"], sample["heights"])
    mean = PTX_DBM + 2.0 * ANTENNA_GAIN_DBI - loss - sample["noise_dbm"]
    if name == TERRAIN_MODEL:
        mean -= _terrain_loss(
            sample,
            params.get("antenna_height_m", TERRAIN_DEFAULT_ANTENNA_HEIGHT_M),
        )
    return mean


def _decode_probability(name, params, sample, floor_db=FLOOR_DB):
    """P(the shadowed SNR clears the decode floor), from the model's mean and spread."""
    sigma = float(params.get("sigma_db", 0.0))
    margin = _predict_mean(name, params, sample) - float(floor_db)
    if sigma <= 0.0:
        return 1.0 if margin >= 0.0 else 0.0
    return 0.5 * math.erfc(-(margin / sigma) / _SQRT2)


def _radio_parameters(name, params):
    """Validate a parameter vector and name the fitted parameters it describes."""
    if name == "fspl-excess":
        n, excess, log_sigma = params
        if not (0.05 <= n <= 8.0 and -30.0 <= excess <= 90.0):
            return None, None
        fitted = {"n": n, "excess_db": excess, "sigma_db": math.exp(log_sigma)}
    elif name == "two-slope":
        n_close, n_far, log_break, excess, log_sigma = params
        break_km = math.exp(log_break)
        if not (
            0.05 <= n_close <= 8.0
            and 0.05 <= n_far <= 8.0
            and 1.0 <= break_km <= 80.0
            and -30.0 <= excess <= 90.0
        ):
            return None, None
        fitted = {
            "n_close": n_close,
            "n_far": n_far,
            "breakpoint_km": break_km,
            "excess_db": excess,
            "sigma_db": math.exp(log_sigma),
        }
    elif name == "two-ray":
        mast, excess, log_sigma = params
        if not (0.5 <= mast <= 150.0 and -30.0 <= excess <= 90.0):
            return None, None
        fitted = {
            "mast_height_m": mast,
            "excess_db": excess,
            "sigma_db": math.exp(log_sigma),
        }
    else:
        raise ValueError(f"no free parameters for {name!r}")
    sigma = math.exp(log_sigma)
    if not (0.2 <= sigma <= 50.0):
        return None, None
    return fitted, log_sigma


def _radio_nll(name, params, samples):
    fitted, log_sigma = _radio_parameters(name, params)
    if fitted is None:
        return 1e300
    sigma = math.exp(log_sigma)
    total = 0.0
    for sample in samples:
        mu = _predict_mean(name, fitted, sample)
        cap = float(sample.get("snr_cap_db", SNR_CAP_DB))
        if sample["snr_db"] >= cap:
            z = (cap - mu) / sigma
            total -= _log_phi(z)
        else:
            z = (sample["snr_db"] - mu) / sigma
            total += 0.5 * z * z + log_sigma + _LOG_SQRT_2PI
    return total


def _fit_model(name, samples):
    """Fit a candidate by regression on the measured links alone.

    The free level is shifted after the fit so the residual mean is exactly zero; sigma is then
    the residual RMS. Baselines keep their own absolute level and only estimate their spread.
    The terrain candidate also chooses its antenna height, then fits the same form on the
    terrain-adjusted SNRs.
    """
    if name == TERRAIN_MODEL:
        return _fit_terrain_model(samples)
    if name in ("3gpp-suburban", "hata-rural"):
        residuals = [
            sample["snr_db"] - _predict_mean(name, {}, sample) for sample in samples
        ]
        sigma = math.sqrt(sum(r * r for r in residuals) / max(len(residuals), 1))
        return {"sigma_db": sigma, "height_m": 1.0}
    if name == "fspl-excess":
        starts = [
            (0.7, 34.0, math.log(5.0)),
            (1.0, 32.0, math.log(6.0)),
            (2.0, 25.0, math.log(6.0)),
            (3.0, 18.0, math.log(8.0)),
        ]
    elif name == "two-slope":
        starts = [
            (3.0, 1.5, math.log(5.0), 20.0, math.log(6.0)),
            (4.0, 2.0, math.log(3.0), 15.0, math.log(6.0)),
            (2.0, 1.0, math.log(10.0), 25.0, math.log(7.0)),
            (5.0, 2.0, math.log(2.0), 10.0, math.log(8.0)),
        ]
    else:
        starts = [
            (10.0, 20.0, math.log(6.0)),
            (5.0, 25.0, math.log(8.0)),
            (30.0, 12.0, math.log(6.0)),
            (2.0, 28.0, math.log(10.0)),
        ]
    best_params, best_nll = None, None
    for start in starts:
        params, nll = _nelder_mead(
            lambda p: _radio_nll(name, p, samples), start
        )
        if best_nll is None or nll < best_nll:
            best_params, best_nll = params, nll
    fitted, _ = _radio_parameters(name, best_params)
    residuals = [
        sample["snr_db"] - _predict_mean(name, fitted, sample) for sample in samples
    ]
    if residuals:
        fitted = dict(fitted)
        fitted["excess_db"] -= statistics.mean(residuals)
        fitted["sigma_db"] = math.sqrt(
            sum(residual * residual for residual in residuals) / len(residuals)
        )
    return fitted


def _fold_indices(items, folds=CV_FOLDS):
    order = sorted(
        range(len(items)),
        key=lambda i: (items[i]["distance_m"], items[i].get("label", "")),
    )
    out = [[] for _ in range(folds)]
    for rank, index in enumerate(order):
        out[rank % folds].append(index)
    return out


def _tune_decode_margin(name, params, hops, negatives, floor_db=FLOOR_DB):
    """Pick the decode threshold that best balances hop positives and observer non-links."""
    hop_means = [_predict_mean(name, params, hop) for hop in hops]
    negative_means = [
        _predict_mean(name, params, sample) for sample in negatives
    ]
    best = None
    for threshold in sorted(set(hop_means + negative_means)):
        margin = threshold - floor_db
        if not (MARGIN_MIN_DB <= margin <= MARGIN_MAX_DB):
            continue
        hop_share = (
            sum(1 for mean in hop_means if mean >= threshold) / len(hop_means)
            if hop_means
            else 0.0
        )
        negative_share = (
            sum(1 for mean in negative_means if mean < threshold)
            / len(negative_means)
            if negative_means
            else 0.0
        )
        score = min(hop_share, negative_share)
        candidate = (score, hop_share + negative_share, -abs(margin))
        if best is None or candidate > best[0]:
            best = (candidate, threshold, hop_share, negative_share)
    if best is None:
        threshold = floor_db
        hop_share = (
            sum(1 for mean in hop_means if mean >= threshold) / len(hop_means)
            if hop_means
            else 0.0
        )
        negative_share = (
            sum(1 for mean in negative_means if mean < threshold)
            / len(negative_means)
            if negative_means
            else 0.0
        )
        return threshold, hop_share, negative_share
    _, threshold, hop_share, negative_share = best
    return threshold, hop_share, negative_share


def _cross_validate(samples, hops, negatives=(), folds=CV_FOLDS,
                    floor_db=FLOOR_DB):
    """Held-out link RMS and bias, with a margin tuned on training hops and non-links."""
    link_folds = _fold_indices(samples, folds)
    hop_folds = _fold_indices(hops, folds)
    negative_folds = _fold_indices(list(negatives), folds)
    models = ["fspl-excess", "two-slope", "two-ray", "3gpp-suburban", "hata-rural"]
    if any(sample.get("terrain_loss_by_height") for sample in samples):
        models.append(TERRAIN_MODEL)
    rows = []
    for name in models:
        errors = []
        decodable = 0
        hop_total = 0
        not_decodable = 0
        negative_total = 0
        margins = []
        heights = []
        for fold in range(folds):
            held_links = set(link_folds[fold])
            held_hops = set(hop_folds[fold])
            held_negatives = set(negative_folds[fold])
            train = [
                sample for index, sample in enumerate(samples)
                if index not in held_links
            ]
            train_hops = [
                hop for index, hop in enumerate(hops)
                if index not in held_hops
            ]
            train_negatives = [
                sample for index, sample in enumerate(negatives)
                if index not in held_negatives
            ]
            params = _fit_model(name, train)
            threshold, _, _ = _tune_decode_margin(
                name, params, train_hops, train_negatives, floor_db
            )
            margins.append(threshold - floor_db)
            if "antenna_height_m" in params:
                heights.append(float(params["antenna_height_m"]))
            for index in link_folds[fold]:
                sample = samples[index]
                errors.append(sample["snr_db"] - _predict_mean(name, params, sample))
            fold_hops = [hops[index] for index in hop_folds[fold]]
            hop_total += len(fold_hops)
            decodable += sum(
                1 for hop in fold_hops
                if _predict_mean(name, params, hop) >= threshold
            )
            fold_negatives = [negatives[index] for index in negative_folds[fold]]
            negative_total += len(fold_negatives)
            not_decodable += sum(
                1 for sample in fold_negatives
                if _predict_mean(name, params, sample) < threshold
            )
        rows.append(
            {
                "model": name,
                "rms_db": round(
                    math.sqrt(sum(e * e for e in errors) / max(len(errors), 1)), 4
                ),
                "residual_mean_db": round(statistics.mean(errors), 4),
                "median_abs_db": round(
                    statistics.median(abs(e) for e in errors), 4
                ),
                "decode_margin_db": round(statistics.mean(margins), 4),
                "hop_decodable_share": round(decodable / max(hop_total, 1), 4),
                "negative_not_decodable_share": (
                    round(not_decodable / negative_total, 4)
                    if negative_total
                    else None
                ),
                "held_out_links": len(errors),
                "held_out_hops": hop_total,
                "held_out_negatives": negative_total,
                **(
                    {"antenna_height_m": round(statistics.mean(heights), 4)}
                    if heights
                    else {}
                ),
            }
        )
    return rows


def _terrain_improves(terrain_row, base_row):
    """Whether the terrain model earns its place against the best terrain-free candidate.

    It must move at least one of the two decode measures up, and neither the link RMS nor the
    size of the mean residual down.
    """
    if base_row is None:
        return False
    improved = (
        terrain_row["hop_decodable_share"] > base_row["hop_decodable_share"] + 1e-12
        or (terrain_row.get("negative_not_decodable_share") or 0.0)
        > (base_row.get("negative_not_decodable_share") or 0.0) + 1e-12
    )
    not_worse = (
        terrain_row["rms_db"] <= base_row["rms_db"] + 1e-9
        and abs(terrain_row["residual_mean_db"])
        <= abs(base_row["residual_mean_db"]) + 1e-9
    )
    return improved and not_worse


def _hop_receiver_noise(node_a, node_b):
    """The worse of the two floors: a hop must clear the decode floor in both directions."""
    values = [
        node.get("noise_dbm")
        for node in (node_a, node_b)
        if node.get("noise_dbm") is not None
    ]
    return max(values) if values else DEFAULT_NOISE_DBM


# ---- terrain obstruction ------------------------------------------------------------------


class TerrainTiles:
    """SRTM HGT tiles keyed by their one-degree name, read from a local directory.

    The calibration only needs elevation on demand, so the tiles are loaded as they are asked
    for rather than rasterised into a grid. Nothing here knows a node's identity.
    """

    def __init__(self, directory):
        self.directory = Path(directory)
        self._tiles = {}

    def _tile_for(self, lat, lon):
        from lib.srtm import SrtmTile, srtm_tile_name

        name = srtm_tile_name(float(lat), float(lon))
        tile = self._tiles.get(name)
        if tile is None:
            path = self.directory / f"{name}.hgt"
            if not path.exists():
                raise FileNotFoundError(
                    f"missing SRTM tile {name} at {path}; see the terrain README"
                )
            tile = SrtmTile.from_hgt(path, name)
            self._tiles[name] = tile
        return tile

    @property
    def tile_names(self):
        return sorted(self._tiles)

    def elevation_at(self, lat, lon):
        return self._tile_for(lat, lon).elevation_at(float(lat), float(lon))


def knife_edge_loss_db(v):
    """ITU-R single knife-edge diffraction loss, shared with the simulator's terrain model."""
    from lib.terrain import knife_edge_loss_db as itu_knife_edge

    return itu_knife_edge(v)


def _ground_height(elevation_at, lat, lon):
    value = elevation_at(lat, lon)
    return 0.0 if value is None else float(value)


def terrain_path_loss(
    elevation_at,
    lat_a,
    lon_a,
    lat_b,
    lon_b,
    height_a_m,
    height_b_m,
    freq_hz=FREQ_HZ,
    profile_samples=TERRAIN_PROFILE_SAMPLES,
):
    """Terrain obstruction loss along one path from its elevation profile.

    The antenna line runs between each end's ground elevation plus its antenna height; the first
    Fresnel radius and the 4/3-earth bulge decide clearance at each interior sample, and the worst
    knife-edge loss is returned. A clear path costs nothing and a blocked one is capped.
    """
    distance = _haversine_m(lat_a, lon_a, lat_b, lon_b)
    if distance <= 0.0 or profile_samples < 2:
        return 0.0
    wavelength = 299792458.0 / float(freq_hz)
    ground_a = _ground_height(elevation_at, lat_a, lon_a)
    ground_b = _ground_height(elevation_at, lat_b, lon_b)
    tx_altitude = ground_a + float(height_a_m)
    rx_altitude = ground_b + float(height_b_m)
    effective_earth_radius = EARTH_RADIUS_M * TERRAIN_EFFECTIVE_EARTH_RADIUS_MULTIPLIER
    curvature = distance * distance / (2.0 * effective_earth_radius)

    worst = 0.0
    for i in range(1, profile_samples):
        fraction = i / profile_samples
        lat = lat_a + (lat_b - lat_a) * fraction
        lon = lon_a + (lon_b - lon_a) * fraction
        ground = _ground_height(elevation_at, lat, lon)
        line_height = tx_altitude + (rx_altitude - tx_altitude) * fraction
        d1 = distance * fraction
        d2 = distance - d1
        fresnel_radius = math.sqrt(wavelength * d1 * d2 / distance)
        bulge = curvature * fraction * (1.0 - fraction)
        clearance = line_height - (ground + bulge)
        if clearance >= TERRAIN_FRESNEL_CLEARANCE * fresnel_radius:
            continue
        v = -clearance * math.sqrt(2.0 * distance / (wavelength * d1 * d2))
        worst = max(worst, knife_edge_loss_db(v))
    return min(worst, TERRAIN_MAX_LOSS_DB)


def _terrain_losses(sample, terrain, heights):
    """The obstruction loss for one sample at every candidate antenna height."""
    if terrain is None:
        return {}
    (lat_a, lon_a), (lat_b, lon_b) = sample["endpoints"]
    return {
        float(height): terrain_path_loss(
            terrain.elevation_at, lat_a, lon_a, lat_b, lon_b, height, height
        )
        for height in heights
    }


def _attach_terrain(samples, terrain, heights=TERRAIN_ANTENNA_HEIGHTS_M):
    """Give each sample its obstruction table, so a fold can price any candidate height."""
    if terrain is None:
        return
    for sample in samples:
        sample["terrain_loss_by_height"] = _terrain_losses(sample, terrain, heights)


def antenna_height_m(node, mast_height):
    """Antenna height above ground: the companion height, else the fitted mast.

    A source record's `elevation_m` is the site's altitude above sea level, not the antenna's
    height above ground (2026-12-01: it matched the ground to a median 0.03 m), so it never
    becomes `height_m`; the builder keeps it as `site_elevation_m`. The mast is the two-ray
    fit's own value, already held to its 0.5-150 m range before it reaches here, so it is not
    capped again.
    """
    if node.get("kind") == "companion":
        return COMPANION_HEIGHT_M
    return float(mast_height)


def _terrain_loss(sample, height_m):
    table = sample.get("terrain_loss_by_height") or {}
    if not table:
        return 0.0
    if height_m in table:
        return table[height_m]
    nearest = min(table, key=lambda key: abs(key - float(height_m)))
    return table[nearest]


def _with_terrain(samples, height_m):
    """Samples with the obstruction loss folded into their measured SNR.

    Fitting the free-space-plus-excess part on these is the same regression as the no-terrain
    candidate, with the terrain term held at `height_m`; a path that is already capped keeps its
    lower-bound reading, shifted by the loss.
    """
    adjusted = []
    for sample in samples:
        loss = _terrain_loss(sample, height_m)
        copy = dict(sample)
        copy["snr_db"] = float(sample["snr_db"]) + loss
        if float(sample["snr_db"]) >= SNR_CAP_DB:
            copy["snr_cap_db"] = SNR_CAP_DB + loss
        adjusted.append(copy)
    return adjusted


def _fitted_nll(name, fitted, samples):
    """The Gaussian (with a left-censored cap) negative log-likelihood of a fitted model."""
    sigma = float(fitted.get("sigma_db", 0.0))
    if sigma <= 0.0:
        return 1e300
    log_sigma = math.log(sigma)
    total = 0.0
    for sample in samples:
        mu = _predict_mean(name, fitted, sample)
        cap = float(sample.get("snr_cap_db", SNR_CAP_DB))
        if sample["snr_db"] >= cap:
            total -= _log_phi((cap - mu) / sigma)
        else:
            z = (sample["snr_db"] - mu) / sigma
            total += 0.5 * z * z + log_sigma + _LOG_SQRT_2PI
    return total


def _fit_terrain_model(samples):
    """Fit the antenna height and the free-space-plus-excess part on the measured links.

    The height is chosen by likelihood over the candidate list, then n, excess and sigma are
    fitted on the terrain-adjusted SNRs so the residual mean is zero at that height.
    """
    best = None
    for height in TERRAIN_ANTENNA_HEIGHTS_M:
        adjusted = _with_terrain(samples, height)
        params = _fit_model("fspl-excess", adjusted)
        nll = _fitted_nll("fspl-excess", params, adjusted)
        if best is None or nll < best[0]:
            fitted = dict(params)
            fitted["antenna_height_m"] = float(height)
            best = (nll, fitted)
    return best[1]


def build_topology(links, core, floor_db=FLOOR_DB, correction_db=CODING_CORRECTION_DB,
                   radius_m=RADIUS_M, segments=None, terrain=None):
    nodes_by_key = _collect_nodes(links, core)
    raw_segments = (
        segments.get("segments", []) if isinstance(segments, dict) else (segments or [])
    )
    segment_pairs = _match_segments(raw_segments, nodes_by_key)
    _project(nodes_by_key)
    keys = sorted(nodes_by_key)
    index_of = {key: index for index, key in enumerate(keys)}
    ordered = [nodes_by_key[key] for key in keys]

    observer_indices = {
        index_of[_key(record)]
        for record in links.get("observers", [])
        if _key(record) in index_of
    }
    for index, node in enumerate(ordered):
        if node.get("noise_dbm") is not None:
            continue
        if index in observer_indices:
            node["noise_dbm"] = _fallback_noise(
                keys[index], OBSERVER_NOISE_MIN_DBM, OBSERVER_NOISE_MAX_DBM
            )
        else:
            node["noise_dbm"] = _fallback_noise(
                keys[index], SITE_NOISE_MIN_DBM, SITE_NOISE_MAX_DBM
            )

    measured_series = {}
    for link in links.get("links", []):
        a = str(link.get("node_a_id", "")).lower()
        b = str(link.get("node_b_id", "")).lower()
        if a not in index_of or b not in index_of:
            continue
        i, j = index_of[a], index_of[b]
        measured_series.setdefault(frozenset((i, j)), []).append(
            float(link["snr"]) - float(correction_db)
        )
    measured_pairs = set(measured_series)
    measured_pair_snr = {
        pair: statistics.median(values) for pair, values in measured_series.items()
    }
    measured_directed = {}
    for pair, snr in measured_pair_snr.items():
        i, j = sorted(pair)
        measured_directed[(i, j)] = snr
        measured_directed[(j, i)] = snr

    def link_noise(i, j):
        if i in observer_indices:
            return ordered[i]["noise_dbm"]
        if j in observer_indices:
            return ordered[j]["noise_dbm"]
        return DEFAULT_NOISE_DBM

    def sample(i, j, snr_db=0.0, noise=None):
        a, b = ordered[i], ordered[j]
        if noise is None:
            noise = max(a["noise_dbm"], b["noise_dbm"])
        return {
            "distance_m": _distance_m(a, b),
            "snr_db": float(snr_db),
            "noise_dbm": float(noise),
            "heights": (a.get("elevation_m"), b.get("elevation_m")),
            "endpoints": ((a["lat"], a["lon"]), (b["lat"], b["lon"])),
            "label": f"{i}:{j}",
        }

    link_samples = [
        sample(*sorted(pair), snr_db=snr, noise=link_noise(*sorted(pair)))
        for pair, snr in measured_pair_snr.items()
    ]

    recorded_pairs = set()
    touched_pairs = set()
    recorded_counts = {}
    recorded_hop_samples = []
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
        touched_pairs.add(frozenset((i, j)))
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

    for pair in sorted(recorded_pairs, key=lambda p: sorted(p)):
        i, j = sorted(pair)
        hop = sample(i, j)
        hop["count"] = int(recorded_counts[pair])
        recorded_hop_samples.append(hop)

    # A node an observer never heard is not a silent pair if the node was relaying: the
    # observer logs everything it decodes, so the absence is evidence of a sub-floor link.
    # Only observer pairs count; a repeater-repeater silence may just mean no traffic.
    negative_samples = []
    negative_keys = set()
    for oi in sorted(observer_indices):
        observer = ordered[oi]
        for ni, node in enumerate(ordered):
            if ni == oi or not node.get("active"):
                continue
            pair = frozenset((oi, ni))
            if pair in measured_pairs or pair in touched_pairs:
                continue
            if _distance_m(observer, node) > radius_m:
                continue
            key = (oi, ni)
            if key in negative_keys:
                continue
            negative_keys.add(key)
            negative = sample(oi, ni, noise=observer["noise_dbm"])
            negative["observer_index"] = oi
            negative["other_index"] = ni
            negative_samples.append(negative)

    _attach_terrain(link_samples, terrain)
    _attach_terrain(recorded_hop_samples, terrain)
    _attach_terrain(negative_samples, terrain)
    cross_validation = _cross_validate(
        link_samples, recorded_hop_samples, negative_samples, floor_db=floor_db
    )
    non_terrain_rows = [
        row for row in cross_validation if row["model"] != TERRAIN_MODEL
    ]
    eligible = [
        row for row in non_terrain_rows
        if abs(row["residual_mean_db"]) <= MAX_MEAN_RESIDUAL_DB
        and row["hop_decodable_share"] >= MIN_DECODABLE_SHARE
        and (row["negative_not_decodable_share"] or 0.0) >= MIN_DECODABLE_SHARE
    ]
    if eligible:
        base_row = min(eligible, key=lambda row: row["rms_db"])
        selected = base_row["model"]
        selected_by = (
            "lowest held-out RMS among candidates with an unbiased link residual and both "
            f"hops and non-links at least {MIN_DECODABLE_SHARE:.0%} right"
        )
    else:
        def _balance(row):
            negative = row["negative_not_decodable_share"] or 0.0
            return (min(row["hop_decodable_share"], negative), -row["rms_db"])

        base_row = max(non_terrain_rows, key=_balance)
        selected = base_row["model"]
        selected_by = (
            "best held-out balance of hops against non-links; no candidate cleared the "
            f"{MIN_DECODABLE_SHARE:.0%} gate on both"
        )
    terrain_row = next(
        (row for row in cross_validation if row["model"] == TERRAIN_MODEL), None
    )
    terrain_kept = terrain_row is not None and _terrain_improves(terrain_row, base_row)
    if terrain_kept:
        selected = TERRAIN_MODEL
        selected_by += (
            "; terrain kept because it improves held-out hop decodability or the non-link "
            "share without a worse link RMS or mean residual"
        )
    params = _fit_model(selected, link_samples)
    threshold, _, _ = _tune_decode_margin(
        selected, params, recorded_hop_samples, negative_samples, floor_db
    )

    residuals = [
        item["snr_db"] - _predict_mean(selected, params, item)
        for item in link_samples
    ]
    decodable = [
        _predict_mean(selected, params, hop) >= threshold
        for hop in recorded_hop_samples
    ]
    negative_not_decodable = [
        _predict_mean(selected, params, sample) < threshold
        for sample in negative_samples
    ]
    weighted_total = sum(hop["count"] for hop in recorded_hop_samples)
    weighted_decodable = sum(
        hop["count"] for hop, ok in zip(recorded_hop_samples, decodable) if ok
    )
    sigma = float(params.get("sigma_db", 0.0))
    # The mast is the two-ray candidate's own fitted value; the selected model may not use it,
    # but every node still carries a height and gain so a later terrain run can.
    mast_height = _fit_model("two-ray", link_samples).get(
        "mast_height_m", REPEATER_MAST_DEFAULT_M
    )
    if not math.isfinite(mast_height) or not 0.5 <= mast_height <= 150.0:
        mast_height = REPEATER_MAST_DEFAULT_M

    for node in ordered:
        node["height_m"] = antenna_height_m(node, mast_height)
        node["gain_db"] = (
            COMPANION_GAIN_DBI if node.get("kind") == "companion" else ANTENNA_GAIN_DBI
        )
        elevation = node.get("elevation_m")
        if isinstance(elevation, (int, float)):
            node["site_elevation_m"] = float(elevation)

    noise_values = [node["noise_dbm"] for node in ordered]
    known_noise = sum(
        1 for node in ordered if node.get("noise_known")
    )
    radio_report = {
        "selected": selected,
        "selected_by": selected_by,
        "gate_met": bool(eligible),
        "ptx_dbm": PTX_DBM,
        "gain_dbi_per_end": ANTENNA_GAIN_DBI,
        "frequency_hz": FREQ_HZ,
        "decode_floor_db": float(floor_db),
        "decode_margin_db": round(threshold - floor_db, 4),
        "noise_median_db": round(statistics.median(noise_values), 4),
        "noise_floor_min_db": round(min(noise_values), 4),
        "noise_floor_max_db": round(max(noise_values), 4),
        "noise_known": known_noise,
        "noise_sigma_db": round(statistics.pstdev(noise_values), 4),
        "params": {
            key: round(float(value), 4) for key, value in params.items()
        },
        "links": len(link_samples),
        "recorded_hops": len(recorded_hop_samples),
        "negative_samples": len(negative_samples),
        "negative_not_decodable_share": (
            round(sum(negative_not_decodable) / len(negative_not_decodable), 4)
            if negative_not_decodable
            else None
        ),
        "residual_mean_db": round(statistics.mean(residuals), 4),
        "residual_rms_db": round(
            math.sqrt(sum(r * r for r in residuals) / max(len(residuals), 1)), 4
        ),
        "residual_median_abs_db": round(
            statistics.median(abs(r) for r in residuals), 4
        ),
        "correlation": round(
            _pearson(
                [_predict_mean(selected, params, item) for item in link_samples],
                [item["snr_db"] for item in link_samples],
            ),
            4,
        ),
        "hop_decodable_share": round(
            sum(decodable) / max(len(decodable), 1), 4
        ),
        "hop_decodable_share_weighted": round(
            weighted_decodable / max(weighted_total, 1), 4
        ),
        "cross_validation": cross_validation,
        "mast_height_m": round(float(mast_height), 4),
    }

    directed = dict(measured_directed)
    modelled_pairs = set()
    pair_probability = {}

    def pair_sample(i, j):
        item = sample(i, j)
        if terrain is not None and selected == TERRAIN_MODEL:
            item["terrain_loss_by_height"] = _terrain_losses(
                item,
                terrain,
                [params.get("antenna_height_m", TERRAIN_DEFAULT_ANTENNA_HEIGHT_M)],
            )
        return item

    for pair in sorted(recorded_pairs, key=lambda p: sorted(p)):
        if pair in measured_pair_snr:
            continue
        i, j = sorted(pair)
        mean = _predict_mean(selected, params, pair_sample(i, j))
        snr = _conditional_snr(i, j, mean, sigma, floor_db)
        directed[(i, j)] = snr
        directed[(j, i)] = snr

    for i in range(len(ordered)):
        for j in range(i + 1, len(ordered)):
            pair = frozenset((i, j))
            if pair in measured_pair_snr or pair in recorded_pairs:
                continue
            distance = _distance_m(ordered[i], ordered[j])
            if distance > radius_m:
                continue
            item = pair_sample(i, j)
            probability = _decode_probability(selected, params, item, threshold)
            pair_probability[pair] = probability
            if probability < MODELLED_LINK_PROBABILITY:
                continue
            mean = _predict_mean(selected, params, item)
            snr = _conditional_snr(i, j, mean, sigma, threshold)
            directed[(i, j)] = snr
            directed[(j, i)] = snr
            modelled_pairs.add(pair)

    archives = [index for index, node in enumerate(ordered) if node["archive"]]
    hop_report = {
        "segments_total": len(raw_segments),
        "segments_below_min_count": below_count,
        "segments_self": self_dropped,
        "dropped_long_hops": long_dropped,
        "recorded_links": len(recorded_pairs),
        "nodes_added": sum(1 for key in index_of if key.startswith("hop:")),
    }
    terrain_report = None
    if terrain is not None:
        if selected == TERRAIN_MODEL:
            height = float(params.get("antenna_height_m", TERRAIN_DEFAULT_ANTENNA_HEIGHT_M))
        else:
            height = float(
                (terrain_row or {}).get(
                    "antenna_height_m", TERRAIN_DEFAULT_ANTENNA_HEIGHT_M
                )
            )
        hop_losses = [_terrain_loss(item, height) for item in recorded_hop_samples]
        link_losses = [_terrain_loss(item, height) for item in link_samples]
        terrain_report = {
            "applied": selected == TERRAIN_MODEL,
            "kept": terrain_kept,
            "antenna_height_m": round(height, 4),
            "applied_antenna_height_m": (
                round(float(params["antenna_height_m"]), 4)
                if selected == TERRAIN_MODEL and "antenna_height_m" in params
                else None
            ),
            "tiles": list(getattr(terrain, "tile_names", []) or []),
            "profile_samples": TERRAIN_PROFILE_SAMPLES,
            "measured_link_loss_mean_db": round(
                statistics.mean(link_losses), 4
            ) if link_losses else 0.0,
            "measured_link_loss_max_db": round(max(link_losses), 4)
            if link_losses
            else 0.0,
            "recorded_hop_loss_mean_db": round(
                statistics.mean(hop_losses), 4
            ) if hop_losses else 0.0,
            "recorded_hop_loss_max_db": round(max(hop_losses), 4)
            if hop_losses
            else 0.0,
        }
    return {
        "ordered": ordered,
        "archives": archives,
        "measured_directed": measured_directed,
        "measured_pair_snr": measured_pair_snr,
        "measured_pairs": measured_pairs,
        "recorded_pairs": recorded_pairs,
        "recorded_counts": recorded_counts,
        "modelled_pairs": modelled_pairs,
        "negative_samples": negative_samples,
        "pair_probability": pair_probability,
        "existence": None,
        "existence_report": None,
        "hop_report": hop_report,
        "terrain": terrain_report,
        "directed": directed,
        "radio": radio_report,
        "report": {
            "links": len(link_samples),
            "decode_floor_db": float(floor_db),
            "sigma_db": sigma,
            "model": selected,
        },
        "model": params,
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
    modelled = built.get("modelled_pairs", set())
    payload = {
        "schema": "sfpp-topology-v2",
        "preset": "NARROW_SLOW",
        "region": "EU_N_868",
        "node_count": len(ordered),
        "archive_count": len(archives),
        "radius_m": float(radius_m),
        "coding_correction_db": float(correction_db),
        "radio_model": built["radio"],
        "terrain": built.get("terrain"),
        "hop_evidence": built.get("hop_report"),
        "link_counts": {
            "measured": len(measured),
            "recorded": len(recorded),
            "modelled": len(modelled),
            "directed": len(built["directed"]),
        },
        "nodes": [
            {
                "index": index,
                "x": round(node["x"], 2),
                "y": round(node["y"], 2),
                "role": node["role"],
                "archive": index in archives,
                "height_m": round(float(node["height_m"]), 2),
                **(
                    {"site_elevation_m": round(float(node["site_elevation_m"]), 2)}
                    if node.get("site_elevation_m") is not None
                    else {}
                ),
                "gain_db": round(float(node["gain_db"]), 2),
                "noise_dbm": round(float(node["noise_dbm"]), 2),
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
                "modelled": frozenset((a, b)) in modelled,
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

    Modelled pairs are the faint network layer, kept to P(decode) >= 0.8 so the sheet stays
    readable. Recorded hops are lighter, with line width set by log(count). Measured links sit on
    top, coloured by SNR. Nodes within 100 m share a marker. Only archive indices are labelled
    unless `labels="all"`.
    """
    if mode not in ("sim", "mean"):
        raise ValueError(f"unknown SVG mode {mode!r}; expected 'sim' or 'mean'")
    if labels not in ("archives", "all", "none"):
        raise ValueError(f"unknown label mode {labels!r}; expected 'archives', 'all' or 'none'")
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    ordered = built["ordered"]
    radio = built["radio"]
    floor = radio["decode_floor_db"]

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
    modelled_pairs = set(built.get("modelled_pairs") or set())
    pair_probability = built.get("pair_probability") or {}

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

    # Modelled pairs: the faint background, only where the fitted PHY expects the link
    # to clear the floor at least four times in five. The sparser band keeps the map legible.
    modelled_count = 0
    for pair in sorted(modelled_pairs, key=lambda p: sorted(p)):
        if float(pair_probability.get(pair, 1.0)) < 0.8:
            continue
        i, j = sorted(pair)
        line(i, j, "#9aa4ad", 0.55, 0.28)
        modelled_count += 1

    # Recorded hops: lighter than the measurements, width set by log(count).
    recorded_count = 0
    for pair in sorted(recorded_pairs, key=lambda p: sorted(p)):
        i, j = sorted(pair)
        count = max(int(recorded_counts.get(pair, MIN_HOP_COUNT)), MIN_HOP_COUNT)
        stroke_width = 0.6 + 0.7 * math.log10(count / MIN_HOP_COUNT)
        line(i, j, "#5b7db1", stroke_width, 0.55)
        recorded_count += 1

    # Measured links on top of the recorded hops, coloured by their median SNR.
    measured_count = 0
    for pair in sorted(measured_snr, key=lambda p: sorted(p)):
        values = pair_snr.get(pair, [measured_snr[pair]])
        if mode == "sim" and max(values) < floor:
            continue
        i, j = sorted(pair)
        line(i, j, _snr_colour(measured_snr[pair]), 2.0, 0.96)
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
    selected_row = next(
        row for row in radio["cross_validation"]
        if row["model"] == radio["selected"]
    )
    row_rms = selected_row["rms_db"]
    row_mean = selected_row["residual_mean_db"]
    params = radio["params"]
    if radio["selected"] == TERRAIN_MODEL:
        model_text = (
            f"free space + excess + terrain: n {params['n']:.2f}, "
            f"excess {params['excess_db']:.1f} dB, "
            f"antenna {params['antenna_height_m']:.0f} m above ground, "
            f"sigma {params['sigma_db']:.1f} dB"
        )
    elif radio["selected"] == "fspl-excess":
        model_text = (
            f"free space + excess: n {params['n']:.2f}, "
            f"excess {params['excess_db']:.1f} dB, sigma {params['sigma_db']:.1f} dB"
        )
    elif radio["selected"] == "two-slope":
        model_text = (
            f"two-slope: n {params['n_close']:.2f}/{params['n_far']:.2f} "
            f"at {params['breakpoint_km']:.1f} km, "
            f"excess {params['excess_db']:.1f} dB, sigma {params['sigma_db']:.1f} dB"
        )
    elif radio["selected"] == "two-ray":
        model_text = (
            f"two-ray: mast {params['mast_height_m']:.1f} m, "
            f"excess {params['excess_db']:.1f} dB, sigma {params['sigma_db']:.1f} dB"
        )
    else:
        model_text = (
            f"{radio['selected']}: sigma {params['sigma_db']:.1f} dB"
        )
    subtitle = (
        f"calibrated PHY - {model_text}; "
        f"{radio['ptx_dbm']:.0f} dBm + {radio['gain_dbi_per_end']:.0f} dBi each end, "
        f"radius {radius_m / 1000.0:.0f} km"
    )
    negative_share = selected_row.get("negative_not_decodable_share")
    negative_text = (
        f"{negative_share:.0%} of observer non-links below the margin"
        if negative_share is not None
        else "no observer non-links"
    )
    note = (
        "node labels are anonymised indices; "
        f"held-out RMS {row_rms:.1f} dB, mean residual {row_mean:+.1f} dB, "
        f"margin {radio['decode_margin_db']:+.1f} dB; "
        f"{radio['hop_decodable_share']:.0%} of recorded hops decodable, "
        f"{negative_text}"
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
        f'y2="{legend_y2:.1f}" stroke="#5b7db1" stroke-width="3.0" opacity="0.55"/>'
    )
    parts.append(
        f'<text x="{x + 40:.1f}" y="{legend_y2 + 4:.1f}" font-size="11" '
        'font-family="sans-serif" fill="#333333">recorded hop (width = log count)</text>'
    )
    x += 300.0
    parts.append(
        f'<line x1="{x:.1f}" y1="{legend_y2:.1f}" x2="{x + 30:.1f}" '
        f'y2="{legend_y2:.1f}" stroke="#9aa4ad" stroke-width="1.0" opacity="0.28"/>'
    )
    parts.append(
        f'<text x="{x + 36:.1f}" y="{legend_y2 + 4:.1f}" font-size="11" '
        'font-family="sans-serif" fill="#333333">modelled link (calibrated PHY)</text>'
    )
    parts.append("</svg>")

    text = "\n".join(parts) + "\n"
    path.write_text(text, encoding="utf-8")
    return path


TOPOLOGY_SCHEMAS = frozenset(
    {"sfpp-topology-v2", "sfpp-topology-v3", "sfpp-topology-v4"}
)


def load_topology(path):
    """A Scenario carrying the file's points, roles, radio attributes and directed link SNRs."""
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    schema = payload.get("schema")
    if not schema:
        raise ValueError(
            f"topology file {path} has no schema; write sfpp-topology-v4 "
            "(or -v3/-v2 for an older file)"
        )
    if schema not in TOPOLOGY_SCHEMAS:
        raise ValueError(
            f"topology file {path} uses unknown schema {schema!r}; this loader knows "
            + ", ".join(sorted(TOPOLOGY_SCHEMAS))
        )
    rows = sorted(payload["nodes"], key=lambda row: int(row["index"]))
    points = [(float(row["x"]), float(row["y"])) for row in rows]
    roles = [str(row.get("role") or "CLIENT") for row in rows]
    relay_only = [bool(row.get("relay_only")) for row in rows]
    rebroadcast_modes = [row.get("rebroadcast_mode") for row in rows]
    archives = [int(row["index"]) for row in rows if row.get("archive")]
    heights = (
        [
            float(row["height_m"]) if row.get("height_m") is not None else None
            for row in rows
        ]
        if any("height_m" in row for row in rows)
        else []
    )
    gains = (
        [
            float(row["gain_db"]) if row.get("gain_db") is not None else 0.0
            for row in rows
        ]
        if any("gain_db" in row for row in rows)
        else []
    )
    noise = (
        [
            float(row["noise_dbm"]) if row.get("noise_dbm") is not None else None
            for row in rows
        ]
        if any("noise_dbm" in row for row in rows)
        else []
    )
    ignore_relays = [
        [int(j) for j in (row.get("ignore_relays") or [])] for row in rows
    ]
    foreign = [
        dict(row.get("foreign") or {}) for row in rows
    ]
    position_change_share = [
        float(row.get("position_change_share") or 0.0) for row in rows
    ]
    nobit = [bool(row.get("nobit")) for row in rows]
    links = {
        (int(row["a"]), int(row["b"])): float(row["snr"])
        for row in payload.get("links", [])
    }
    observers = [int(row["index"]) for row in rows if row.get("observer")]
    holdout = [int(row["index"]) for row in rows if row.get("holdout")]
    link_availability = {
        (int(row["a"]), int(row["b"])): float(row["avail"])
        for row in payload.get("links", [])
        if row.get("avail") is not None
    }
    link_availability_source = {
        (int(row["a"]), int(row["b"])): str(row.get("avail_source") or "")
        for row in payload.get("links", [])
        if row.get("avail") is not None
    }
    # The optional three-step field and its basis. The run selects it with
    # --availability-field; the class label stays the presence `avail_source`.
    link_availability_base = {
        (int(row["a"]), int(row["b"])): float(row["avail_base"])
        for row in payload.get("links", [])
        if row.get("avail_base") is not None
    }
    link_availability_base_kind = {
        (int(row["a"]), int(row["b"])): str(row.get("avail_base_kind") or "")
        for row in payload.get("links", [])
        if row.get("avail_base") is not None
    }
    link_evidence_class = {
        (int(row["a"]), int(row["b"])): str(row.get("evidence_class") or "")
        for row in payload.get("links", [])
        if row.get("evidence_class") is not None
    }
    sense = [
        (int(a), int(b), float(rssi))
        for a, b, rssi in (payload.get("sense") or [])
    ]
    # A measured snr_sd wins; the range rule is only the fallback for an older file. A normal's
    # range over a handful of samples is about four sd, and that overstates a single deep outlier.
    spread = {}
    samples_ignored = {}
    for row in payload.get("links", []):
        key = (int(row["a"]), int(row["b"]))
        if row.get("samples_ignored") is not None:
            samples_ignored[key] = int(row["samples_ignored"] or 0)
        if row.get("snr_sd") is not None:
            spread[key] = max(0.0, float(row["snr_sd"]))
            continue
        samples = int(row.get("samples") or 0)
        low, high = row.get("min_snr"), row.get("max_snr")
        if samples < JITTER_MIN_SAMPLES or low is None or high is None:
            continue
        spread[key] = max(
            0.0, (float(high) - float(low)) / JITTER_RANGE_TO_SD
        )
    radio = payload.get("radio_model") or {}
    path_loss_fit = dict(radio.get("path_loss") or {}) if isinstance(radio.get("path_loss"), dict) else {}
    calibration = {}
    if "noise_median_db" in radio:
        calibration["noise_level"] = float(radio["noise_median_db"])
    elif "default_noise_dbm" in radio:
        calibration["noise_level"] = float(radio["default_noise_dbm"])
    selected = str(radio.get("selected") or "")
    if radio.get("deterministic"):
        # A pair-fit file decides every link itself; its fitted model is not a PHY path-loss model.
        selected = ""
    params = radio.get("params") or {}
    if selected == "two-slope":
        # lib.phy has no two-slope dispatch; use the far-segment slope as its single-loss form.
        calibration["path_loss_model"] = "fspl-excess"
        calibration["two_slope_calibrated"] = True
        if "n_far" in params:
            calibration["fspl_excess_n"] = float(params["n_far"])
    elif selected == TERRAIN_MODEL:
        # The run's PHY takes the free-space-plus-excess part; the terrain term is a separate
        # obstruction model the caller applies, and the height it was fitted at travels with it.
        calibration["path_loss_model"] = "fspl-excess"
        calibration["terrain_antenna_height_m"] = float(
            params.get("antenna_height_m", TERRAIN_DEFAULT_ANTENNA_HEIGHT_M)
        )
        if "n" in params:
            calibration["fspl_excess_n"] = float(params["n"])
    elif selected:
        calibration["path_loss_model"] = selected
        if "n" in params:
            calibration["fspl_excess_n"] = float(params["n"])
    if "excess_db" in params:
        calibration["fspl_excess_db"] = float(params["excess_db"])
    if "sigma_db" in params:
        calibration["fspl_excess_sigma_db"] = float(params["sigma_db"])
    return Scenario(
        name=f"topology:{Path(path).stem}",
        points=points,
        antenna_height=heights,
        antenna_gain=gains,
        noise_level=noise,
        roles=roles,
        relay_only=relay_only,
        rebroadcast_modes=rebroadcast_modes,
        archives=archives,
        links=links,
        link_reference_preset=payload.get("preset"),
        link_spread=spread,
        ignore_relays=ignore_relays,
        link_samples_ignored=samples_ignored,
        foreign=foreign,
        calibration=calibration,
        fixed_geometry=True,
        observers=observers,
        holdout=holdout,
        link_availability=link_availability,
        link_availability_source=link_availability_source,
        link_availability_base=link_availability_base,
        link_availability_base_kind=link_availability_base_kind,
        link_evidence_class=link_evidence_class,
        sense=sense,
        schema=schema,
        position_change_share=position_change_share,
        nobit=nobit,
        path_loss_fit=path_loss_fit,
    )


def _format_report(built, correction_db):
    radio = built["radio"]
    ordered = built["ordered"]
    hops = built.get("hop_report") or {}
    roles = {}
    for node in ordered:
        roles[node["role"]] = roles.get(node["role"], 0) + 1
    role_text = ", ".join(f"{role}={count}" for role, count in sorted(roles.items()))
    params = radio["params"]
    lines = [
        "uk-mesh-region topology",
        f"  nodes: {len(ordered)} ({hops.get('nodes_added', 0)} added from hops)",
        f"  archives: {len(built['archives'])}",
        f"  roles: {role_text}",
        f"  measured links: {len(built['measured_pair_snr'])}",
        f"  observer non-links (censored): {radio.get('negative_samples', 0)}",
        f"  recorded hop segments: {hops.get('segments_total', 0)}",
        f"  recorded links: {hops.get('recorded_links', 0)}",
        (
            "  dropped recorded segments: "
            f"{hops.get('segments_below_min_count', 0)} under {MIN_HOP_COUNT}, "
            f"{hops.get('segments_self', 0)} self, "
            f"{len(hops.get('dropped_long_hops') or [])} long {LONG_HOP_M / 1000.0:.0f} km "
            f"with count under {LONG_HOP_MIN_COUNT}"
        ),
        (
            "  links written: "
            f"{len(built['measured_pair_snr'])} measured, "
            f"{len(built['recorded_pairs'])} recorded, "
            f"{len(built.get('modelled_pairs') or [])} modelled, "
            f"{len(built['directed'])} directed"
        ),
        (
            f"  radio: {radio['selected']} at {radio['ptx_dbm']:.0f} dBm, "
            f"{radio['gain_dbi_per_end']:.0f} dBi each end, "
            f"site floors {radio['noise_floor_min_db']:.1f}..{radio['noise_floor_max_db']:.1f} dBm "
            f"(median {radio['noise_median_db']:.1f}), "
            f"decode floor {radio['decode_floor_db']:.0f} dB, "
            f"tuned margin {radio['decode_margin_db']:+.1f} dB"
        ),
        "  fitted parameters:",
    ]
    for key, value in params.items():
        lines.append(f"    {key}: {value:.4f}")
    lines.extend(
        [
            (
                "    residuals on measured links: mean "
                f"{radio['residual_mean_db']:.2f} dB, RMS {radio['residual_rms_db']:.2f} dB, "
                f"median |e| {radio['residual_median_abs_db']:.2f} dB"
            ),
            (
                "    recorded hops decodable: "
                f"{radio['hop_decodable_share']:.1%} unweighted, "
                f"{radio['hop_decodable_share_weighted']:.1%} weighted by hop count"
            ),
            (
                "    observer non-links below tuned margin: "
                f"{radio['negative_not_decodable_share']:.1%}"
                if radio.get("negative_not_decodable_share") is not None
                else "    observer non-links below tuned margin: n/a"
            ),
            "  held-out cross-validation:",
            (
                "    model                    RMS   mean res   hops decodable   "
                "non-links below   margin"
            ),
        ]
    )
    for row in radio["cross_validation"]:
        marker = "  <- selected" if row["model"] == radio["selected"] else ""
        negative = row.get("negative_not_decodable_share")
        negative_text = f"{negative:6.1%}" if negative is not None else "   n/a"
        lines.append(
            f"    {row['model']:<24} {row['rms_db']:5.2f} "
            f"{row['residual_mean_db']:8.2f}   {row['hop_decodable_share']:6.1%}   "
            f"{negative_text}   {row['decode_margin_db']:+5.2f}"
            f"{marker}"
        )
    terrain = built.get("terrain")
    if terrain:
        lines.append(
            "  terrain obstruction: "
            f"{'kept' if terrain['kept'] else 'rejected'}, "
            f"antenna {terrain['antenna_height_m']:.0f} m above ground, "
            f"loss on measured links mean {terrain['measured_link_loss_mean_db']:.1f} dB "
            f"max {terrain['measured_link_loss_max_db']:.1f} dB, "
            f"on recorded hops mean {terrain['recorded_hop_loss_mean_db']:.1f} dB "
            f"max {terrain['recorded_hop_loss_max_db']:.1f} dB"
        )
    lines.append(
        f"  coding correction: -{correction_db:.1f} dB "
        "(MeshCore CR4/8 -> NARROW_SLOW CR4/6)"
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
    parser.add_argument(
        "--terrain-dir",
        default=None,
        help="directory of SRTM .hgt tiles covering the uk-mesh-region box; enables the terrain term",
    )
    args = parser.parse_args(argv)

    links = json.loads(Path(args.links).read_text(encoding="utf-8"))
    core = json.loads(Path(args.corescope).read_text(encoding="utf-8"))
    segments_path = Path(args.segments)
    segments = (
        json.loads(segments_path.read_text(encoding="utf-8"))
        if segments_path.exists()
        else {"segments": []}
    )
    terrain = TerrainTiles(args.terrain_dir) if args.terrain_dir else None
    built = build_topology(
        links,
        core,
        floor_db=args.floor_db,
        correction_db=args.coding_correction_db,
        radius_m=args.radius_km * 1000.0,
        segments=segments,
        terrain=terrain,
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
