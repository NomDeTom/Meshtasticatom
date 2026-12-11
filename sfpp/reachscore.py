"""Reach-shape scoring from a gateways-heard histogram."""

from . import reachcheck


def score(counts, reference_counts):
    """Three reach measures first; histogram distance and mean gateways secondary."""
    shape = reachcheck.reach_shape(counts)
    n = sum(counts) or 1
    ref_n = sum(reference_counts) or 1
    width = max(len(counts), len(reference_counts))
    padded = list(counts) + [0] * (width - len(counts))
    ref = list(reference_counts) + [0] * (width - len(reference_counts))
    distance = 100 * sum(abs(padded[k] / n - ref[k] / ref_n) for k in range(width))
    mean = sum((k + 1) * c for k, c in enumerate(counts)) / n
    return {
        "local_peak_12": shape["local_peak_12"],
        "far_hump_height": shape["far_hump_height"],
        "far_hump_position": shape["far_hump_position"],
        "histogram_distance": distance,
        "mean_gateways": mean,
    }


def pair_distance(counts_a, counts_b):
    """Direct distance between two histograms, independent of a third reference."""
    return score(counts_a, counts_b)["histogram_distance"]


def window_compare(counts_a, counts_b, reference_counts):
    """Two-window real-vs-real comparison of the three measures and distance."""
    a = score(counts_a, reference_counts)
    b = score(counts_b, reference_counts)
    keys = ("local_peak_12", "far_hump_height", "far_hump_position", "histogram_distance")
    return {
        "a": a,
        "b": b,
        "pair_distance": pair_distance(counts_a, counts_b),
        "difference": {key: b[key] - a[key] for key in keys},
    }


def seed_band(counts_list, reference_counts):
    """Min, max and sd of each measure over several seeds."""
    import statistics

    if not counts_list:
        return None
    scores = [score(counts, reference_counts) for counts in counts_list]
    out = {}
    for key in ("local_peak_12", "far_hump_height", "far_hump_position", "histogram_distance"):
        values = [row[key] for row in scores]
        out[key] = {
            "min": min(values),
            "max": max(values),
            "sd": statistics.stdev(values) if len(values) > 1 else 0.0,
        }
    return out
