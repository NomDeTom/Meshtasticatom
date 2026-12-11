"""Reach checks read a finished run without changing it.

All functions take the run's JSON document and return plain numbers. Missing fields return None
or empty lists, never a guess.
"""

import statistics

TYPES = ("position", "nodeinfo", "telemetry", "neighbourinfo")


def type_counts(doc, hours):
    """Per-hour counts for position, NodeInfo, telemetry and NeighbourInfo."""
    originated = (doc.get("traffic") or {}).get("originated") or {}
    neighbour = originated.get("neighbourinfo", 0) + originated.get("neighbourinfo_nolora", 0)
    return {
        "position": originated.get("position", 0) / hours,
        "nodeinfo": originated.get("nodeinfo", 0) / hours,
        "telemetry": originated.get("telemetry", 0) / hours,
        "neighbourinfo": neighbour / hours,
    }


def hop_histogram(doc, in_world):
    """In-world, non-proxy hearing rows binned by hop: 0, 1, 2, 3, 4+."""
    bins = {"0": 0, "1": 0, "2": 0, "3": 0, "4+": 0}
    for row in doc.get("observer_packets") or []:
        if row.get("proxy") or row.get("tail"):
            continue
        sender = row.get("sender")
        if sender is None or int(sender) >= in_world:
            continue
        hop = row.get("hop")
        if hop is None:
            continue
        key = str(min(int(hop), 4))
        if key == "4":
            key = "4+"
        bins[key] += 1
    return bins


def per_gateway(doc):
    """Rows heard by each observer, and its rx_snr values when the run recorded them."""
    counts = {}
    snr = {}
    for row in doc.get("observer_packets") or []:
        if row.get("proxy") or row.get("tail"):
            continue
        for observer in row.get("observers") or []:
            observer = int(observer)
            counts[observer] = counts.get(observer, 0) + 1
            value = row.get("rx_snr")
            if value is not None:
                snr.setdefault(observer, []).append(float(value))
    return counts, snr


def per_node_originated(doc):
    """Originations per in-world node, summed over every class."""
    out = {}
    for counts in ((doc.get("traffic") or {}).get("originated_by_sender") or {}).values():
        for node, value in counts.items():
            node = int(node)
            out[node] = out.get(node, 0) + int(value)
    return out


def _median_peak(series):
    median, peak = [], []
    for values in series or []:
        clean = [float(v) for v in values if v is not None]
        if not clean:
            continue
        median.append(statistics.median(clean))
        peak.append(max(clean))
    return {"median": median, "peak": peak}


def median_peak(doc):
    """Per-node median and peak of the 10 s chutil and airutil series."""
    traffic = doc.get("traffic") or {}
    return {
        "chutil": _median_peak(traffic.get("node_channel_util_series_10s")),
        "airutil": _median_peak(traffic.get("node_air_util_series_10s")),
    }


def gate_blocks(doc):
    """The two send-gate refusal counters the run records."""
    traffic = doc.get("traffic") or {}
    return {
        "channel_util_blocked_sends": traffic.get("channel_util_blocked_sends"),
        "firmware_gate_blocked_sends": traffic.get("firmware_gate_blocked_sends"),
    }


def offered_ratio(offered, originated):
    """Offered packets per hour divided by originated packets per hour."""
    if not originated:
        return None
    return offered / originated


def reach_shape(counts):
    """The three reach-shape numbers from a 1..N gateways-heard histogram."""
    n = sum(counts)
    if n <= 0:
        return {"local_peak_12": None, "far_hump_height": None, "far_hump_position": None}
    local12 = 100.0 * (counts[0] + (counts[1] if len(counts) > 1 else 0)) / n
    start = 9 if len(counts) > 9 else 0
    position = max(range(start, len(counts)), key=lambda k: counts[k]) + 1
    height = 100.0 * counts[position - 1] / n
    return {
        "local_peak_12": local12,
        "far_hump_height": height,
        "far_hump_position": position,
    }
