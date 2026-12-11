"""Reach-shape scoring from a gateways-heard histogram."""

from . import reachcheck


def score(counts, reference_counts):
    """Three reach measures first; histogram distance and mean gateways secondary."""
    shape = reachcheck.reach_shape(counts)
    n = sum(counts) or 1
    ref_n = sum(reference_counts) or 1
    distance = 100 * sum(
        abs(counts[k] / n - reference_counts[k] / ref_n)
        for k in range(min(len(counts), len(reference_counts)))
    )
    mean = sum((k + 1) * c for k, c in enumerate(counts)) / n
    return {
        "local_peak_12": shape["local_peak_12"],
        "far_hump_height": shape["far_hump_height"],
        "far_hump_position": shape["far_hump_position"],
        "histogram_distance": distance,
        "mean_gateways": mean,
    }
