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
    position = max(range(start, len(counts)), key=lambda k: (counts[k], k)) + 1
    height = 100.0 * counts[position - 1] / n
    return {
        "local_peak_12": local12,
        "far_hump_height": height,
        "far_hump_position": position,
    }


def _type_of(kind):
    if kind in ("position", "position_directed"):
        return "position"
    if kind in ("nodeinfo", "nodeinfo_directed"):
        return "nodeinfo"
    if kind == "telemetry":
        return "telemetry"
    if kind in ("neighbourinfo", "neighbourinfo_nolora"):
        return "neighbourinfo"
    return None


def received_type_counts(doc, in_world, hours):
    """Received packets per hour by type, in-world non-proxy rows only."""
    counts = {"position": 0, "nodeinfo": 0, "telemetry": 0, "neighbourinfo": 0}
    for row in doc.get("observer_packets") or []:
        if row.get("proxy") or row.get("tail"):
            continue
        sender = row.get("sender")
        if sender is None or int(sender) >= in_world:
            continue
        name = _type_of(row.get("kind"))
        if name:
            counts[name] = counts.get(name, 0) + 1
    return {name: value / hours for name, value in counts.items()}


def received_role_counts(doc, in_world):
    """Received in-world packets by the sender's role."""
    roles = (doc.get("traffic") or {}).get("node_roles") or []
    counts = {}
    for row in doc.get("observer_packets") or []:
        if row.get("proxy") or row.get("tail"):
            continue
        sender = row.get("sender")
        if sender is None or int(sender) >= in_world or int(sender) >= len(roles):
            continue
        role = roles[int(sender)]
        counts[role] = counts.get(role, 0) + 1
    return counts


def per_node_air_ch_ratio(doc):
    """Per-node ratio of mean airutil to mean chutil from the 10 s series."""
    traffic = doc.get("traffic") or {}
    ch_series = traffic.get("node_channel_util_series_10s") or []
    air_series = traffic.get("node_air_util_series_10s") or []
    out = []
    for index, (ch, air) in enumerate(zip(ch_series, air_series)):
        ch_values = [float(v) for v in ch or [] if v is not None]
        air_values = [float(v) for v in air or [] if v is not None]
        ch_mean = statistics.mean(ch_values) if ch_values else 0.0
        air_mean = statistics.mean(air_values) if air_values else 0.0
        out.append({
            "node": index,
            "ch_mean": ch_mean,
            "air_mean": air_mean,
            "ratio": (air_mean / ch_mean) if ch_mean else None,
        })
    return out


def airutil_correction(reported_packets, airutil_percent, packets_per_second):
    """Expected packets from device airutil and the implied hidden fraction."""
    expected = float(airutil_percent) / 100 * 3600 * float(packets_per_second)
    if not expected:
        return {"expected_packets": None, "hidden_fraction": None}
    return {
        "expected_packets": expected,
        "hidden_fraction": 1 - float(reported_packets) / expected,
    }
