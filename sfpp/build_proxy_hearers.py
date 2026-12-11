"""Build the C1 missing-sender proxy world from captured hearing links.

The world starts from a filtered no-bit topology and adds one node per missing sender,
linked only to the observers that heard it. The profile gives those nodes the C2 hidden
received-airtime allocation at the requested margin. Only sim indices, roles and links are
written; raw node ids and capture paths stay on the box.
"""

import argparse
import collections
import hashlib
import json
import math
from pathlib import Path

MISSING_ROLE_FALLBACK = "CLIENT"
ROLE_MAP = {
    "CLIENT": "CLIENT",
    "CLIENT_MUTE": "CLIENT_MUTE",
    "CLIENT_BASE": "CLIENT_BASE",
    "ROUTER": "ROUTER",
    "ROUTER_LATE": "ROUTER_LATE",
    "TRACKER": "TRACKER",
    "TAK": "TAK",
}
CLASS_PORTNUMS = {
    "position": 3,
    "telemetry": 67,
    "nodeinfo": 4,
    "text": 1,
    "neighbourinfo": 71,
}
PORTNUM_CLASS = {value: name for name, value in CLASS_PORTNUMS.items()}


def _node_table_hash(nodes):
    rows = sorted(
        (int(node["index"]), str(node.get("role") or "CLIENT")) for node in nodes
    )
    return hashlib.sha256(
        "\n".join(f"{index}:{role}" for index, role in rows).encode()
    ).hexdigest()[:12]


def load_json(path):
    return json.loads(Path(path).read_text())


def _paths(directories, pattern):
    if isinstance(directories, (str, Path)):
        directories = [directories]
    for directory in directories:
        for path in sorted(Path(directory).glob(pattern)):
            yield path


def load_packets(directories, start, end):
    packets = {}
    for path in _paths(directories, "packets-*.ndjson"):
        for line in path.open():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            ts = int(row["import_time_us"]) / 1e6
            if ts < start or ts >= end:
                continue
            packet_id = row.get("id")
            if packet_id is None:
                continue
            packets[packet_id] = {
                "ts": ts,
                "from": row.get("from_node_id"),
                "portnum": row.get("portnum"),
            }
    return packets


def load_hearings(directories, packets):
    rows = collections.defaultdict(list)
    seen = collections.defaultdict(set)
    for path in _paths(directories, "hearings-*.ndjson"):
        for line in path.open():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            packet_id = row.get("packet_id")
            if packet_id not in packets:
                continue
            for sighting in row.get("seen") or []:
                key = (
                    sighting.get("node_id"),
                    sighting.get("rx_time"),
                    sighting.get("hop_start"),
                    sighting.get("hop_limit"),
                )
                if key in seen[packet_id]:
                    continue
                seen[packet_id].add(key)
                rows[packet_id].append(sighting)
    return rows


def load_census(path):
    data = load_json(path)
    return {
        int(node["node_id"]): node.get("role") or "unknown"
        for node in data.get("nodes") or []
    }


def missing_senders(packets, known_ids):
    counts = collections.Counter()
    classes = collections.defaultdict(collections.Counter)
    for packet in packets.values():
        sender = packet.get("from")
        if sender is None or sender in known_ids:
            continue
        counts[sender] += 1
        name = PORTNUM_CLASS.get(int(packet.get("portnum") or -1))
        if name:
            classes[sender][name] += 1
    return counts, classes


def hearing_links(hearings, packets, senders, nid_to_old, old_to_new, observers):
    links = collections.defaultdict(dict)
    for packet_id, rows in hearings.items():
        packet = packets.get(packet_id)
        if not packet or packet.get("from") not in senders:
            continue
        sender = packet["from"]
        for sighting in rows:
            node_id = sighting.get("node_id")
            old = nid_to_old.get(node_id)
            if old is None:
                continue
            new = old_to_new.get(old)
            if new is None or new not in observers:
                continue
            snr = sighting.get("rx_snr")
            if snr is None:
                continue
            if float(snr) == 0.0 and sighting.get("rx_rssi") == 0:
                continue
            current = links[sender].get(new)
            if current is None or float(snr) > current:
                links[sender][new] = float(snr)
    return links


def _node_template(world, role):
    for node in world["nodes"]:
        if node.get("role") == role:
            return node
    return world["nodes"][0]


def build_world(world, index_map, index, packets, hearings, census, targets,
                airtime_ms=80.0, relay_only=False, placement="observer", role_mix=None):
    """Return (world, rates_by_sender, stats). `targets` is new observer index -> ms/h."""
    nodes = [dict(node) for node in world["nodes"]]
    by_index = {node["index"]: node for node in nodes}
    observers = {node["index"] for node in nodes if node.get("observer")}
    old_to_new = {int(k): int(v) for k, v in index_map["old_to_new"].items()}
    nid_to_old = {int(node_id): int(old) for old, node_id in index.items()}
    known_ids = set(nid_to_old)
    counts, classes = missing_senders(packets, known_ids)
    links = hearing_links(hearings, packets, set(counts), nid_to_old, old_to_new, observers)
    senders = sorted(sender for sender in counts if links.get(sender))
    next_index = max(node["index"] for node in nodes) + 1
    new_index = {}
    for sender in senders:
        new_index[sender] = next_index
        next_index += 1
    role_iter = iter(role_sequence(len(senders), role_mix or {}))
    position_source = {
        "observer": "observer-centroid",
        "global": "observer-global",
        "role": "role-centroid",
    }[placement]

    for sender in senders:
        role = next(role_iter, None) or ROLE_MAP.get(
            census.get(sender, MISSING_ROLE_FALLBACK), MISSING_ROLE_FALLBACK)
        x, y = placement_center(placement, sorted(links[sender]), world, role=role)
        template = _node_template(world, role)
        node = {
            "index": new_index[sender],
            "x": x,
            "y": y,
            "role": role,
            "observer": False,
            "archive": False,
            "holdout": False,
            "height_m": template.get("height_m", 1.5),
            "height_source": "role-default",
            "position_source": position_source,
            "role_source": "census",
            "gain_db": template.get("gain_db", 3.0),
            "noise_dbm": template.get("noise_dbm", -109.5),
            "relay_only": bool(relay_only),
        }
        nodes.append(node)
        for observer, snr in sorted(links[sender].items()):
            world["links"].append(
                {"a": new_index[sender], "b": observer, "snr": round(snr, 3)}
            )

    senders_for_observer = collections.defaultdict(list)
    for sender in senders:
        for observer in links[sender]:
            senders_for_observer[observer].append(sender)
    rates = {}
    for sender in senders:
        total_share = 0.0
        for observer in links[sender]:
            target = float(targets.get(observer, 0.0))
            if target <= 0:
                continue
            n = len(senders_for_observer[observer])
            total_share = max(total_share, target / (airtime_ms * n))
        rates[sender] = total_share

    if nodes:
        cx = sum(float(node.get("x", 0.0)) for node in nodes) / len(nodes)
        cy = sum(float(node.get("y", 0.0)) for node in nodes) / len(nodes)
        for node in nodes:
            node["x"] = float(node.get("x", 0.0)) - cx
            node["y"] = float(node.get("y", 0.0)) - cy
    world = dict(world)
    world["nodes"] = nodes
    world["node_count"] = len(nodes)
    world["observer_count"] = sum(1 for node in nodes if node.get("observer"))
    world["archive_count"] = sum(1 for node in nodes if node.get("archive"))
    world["sense_pairs"] = len(world.get("sense") or [])
    stats = {
        "missing_senders": len(senders),
        "missing_senders_seen": len(counts),
        "links": sum(len(links[sender]) for sender in senders),
        "observers": len(observers),
        "airtime_ms": airtime_ms,
        "relay_only": bool(relay_only),
    }
    return world, new_index, rates, classes, stats


def build_profile(profile, new_index, rates, classes):
    out = json.loads(json.dumps(profile))
    by_class = {cls["name"]: cls for cls in out.get("classes") or []}
    for sender, rate in rates.items():
        if rate <= 0:
            continue
        counts = classes.get(sender) or collections.Counter()
        total = sum(counts.values()) or 1
        for name, count in counts.items():
            cls = by_class.get(name)
            if cls is None or not cls.get("node_rates"):
                continue
            share = count / total
            value = rate * share
            if value <= 0:
                continue
            cls["node_rates"][str(new_index[sender])] = round(value, 6)
    return out


def _arg(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--world", required=True, help="filtered topology json")
    ap.add_argument("--index-map", required=True)
    ap.add_argument("--index", required=True, help="old sim index -> captured node id")
    ap.add_argument("--capture-dir", action="append", required=True)
    ap.add_argument("--census", required=True)
    ap.add_argument("--window", required=True, help="start,end unix seconds")
    ap.add_argument("--hidden-airtime", required=True)
    ap.add_argument("--world-key", required=True)
    ap.add_argument("--margin", choices=("low", "central", "high"), default="central")
    ap.add_argument("--airtime-ms", type=float, default=80.0)
    ap.add_argument("--relay-only", action="store_true", help="add the proxies as relays only")
    ap.add_argument("--placement", choices=("observer", "global", "role"), default="observer")
    ap.add_argument("--role-mix", default=None, help="JSON role -> count mix")
    ap.add_argument("--base-profile", required=True)
    ap.add_argument("--out-world", required=True)
    ap.add_argument("--out-profile-dir", required=True)
    ap.add_argument("--name", required=True)
    return ap.parse_args(argv)


def main(argv=None):
    args = _arg(argv)
    start, end = (float(x) for x in args.window.split(","))
    world = load_json(args.world)
    index_map = load_json(args.index_map)
    index = {int(k): int(v) for k, v in load_json(args.index).items()}
    packets = load_packets(args.capture_dir, start, end)
    hearings = load_hearings(args.capture_dir, packets)
    census = load_census(args.census)
    hidden = load_json(args.hidden_airtime)
    obs = hidden["worlds"][args.world_key]["observers"]
    margin_key = {"low": "low", "central": "mean", "high": "high"}[args.margin]
    targets = {
        int(key): float(row["hidden_received_per_hour"][margin_key])
        for key, row in obs.items()
    }
    world, new_index, rates, classes, stats = build_world(
        world, index_map, index, packets, hearings, census, targets,
        airtime_ms=args.airtime_ms, relay_only=args.relay_only,
        placement=args.placement, role_mix=json.loads(args.role_mix) if args.role_mix else None,
    )
    world["world"] = args.name
    world["observed"] = dict(world.get("observed") or {})
    world["observed"].update({
        "proxy_model": "c1-hearing",
        "margin": args.margin,
        "airtime_ms_per_packet": args.airtime_ms,
        "stats": stats,
    })
    out_world = Path(args.out_world)
    out_world.mkdir(parents=True, exist_ok=True)
    topo = out_world / f"{len(world['nodes'])}_{args.name}-topology.json"
    topo.write_text(json.dumps(world))
    index_map_out = dict(index_map)
    index_map_out["world"] = args.name
    index_map_out["in_world_new"] = len(world["nodes"])
    (out_world / "index_map.json").write_text(json.dumps(index_map_out, indent=1))
    base = load_json(args.base_profile)
    profile = build_profile(base, new_index, rates, classes)
    profile_name = args.name
    profile["name"] = profile_name
    profile["source"] = (
        f"C1 hearing proxies at the {args.margin} hidden margin; "
        f"airtime {args.airtime_ms} ms/packet; built by sfpp/build_proxy_hearers.py; "
        "no raw capture paths or ids."
    )
    profile["world"] = args.name
    profile["node_count"] = len(world["nodes"])
    profile["node_table"] = _node_table_hash(world["nodes"])
    out_profile = Path(args.out_profile_dir)
    out_profile.mkdir(parents=True, exist_ok=True)
    path = out_profile / f"{profile_name}.json"
    path.write_text(json.dumps(profile))
    print(json.dumps({"world": str(topo), "profile": str(path), "stats": stats}))


def role_sequence(count, mix):
    """A deterministic proportional role sequence from a role -> count census mix."""
    total = sum(int(v) for v in mix.values())
    if not total or count <= 0:
        return []
    raw = {role: count * int(number) / total for role, number in mix.items()}
    out = {role: int(value) for role, value in raw.items()}
    left = count - sum(out.values())
    for role in sorted(raw, key=lambda r: (-(raw[r] - out[r]), r))[:left]:
        out[role] += 1
    roles = []
    for role, number in out.items():
        roles.extend([role] * number)
    return roles


def placement_center(kind, linked_observers, world, role=None):
    """Placement point for a proxy: observer centroid, all observers, or role centroid."""
    if kind == "observer":
        linked = set(linked_observers)
        nodes = [n for n in world["nodes"] if n["index"] in linked]
        if not nodes:
            nodes = [n for n in world["nodes"] if n.get("observer")]
    elif kind == "global":
        nodes = [n for n in world["nodes"] if n.get("observer")]
    elif kind == "role":
        nodes = [n for n in world["nodes"] if n.get("role") == role]
    else:
        raise ValueError(f"unknown placement {kind!r}")
    if not nodes:
        return 0.0, 0.0
    return (
        sum(float(n.get("x", 0.0)) for n in nodes) / len(nodes),
        sum(float(n.get("y", 0.0)) for n in nodes) / len(nodes),
    )


if __name__ == "__main__":
    main()
