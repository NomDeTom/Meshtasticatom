"""Deterministic match of siphon text senders onto the uk-mesh-region mesh, and a replay schedule.

Step 2 of the SF++ real-topology plan. The uk-mesh-region node order is the step 1 order: the union of
the link file's nodes and the positioned CoreScope nodes, deduplicated by public key, filtered to
the uk-mesh-region box, then sorted by public key. A sender's reserved uk-mesh-region rank is the step 2
ranking (observers first, then CoreScope activity, then the key hash); senders past the node count
fold by their own key hash, as do directed recipients that never sent. With a topology file, the
targets are its largest connected component's node indices, so no sender lands on a node the world
leaves isolated, and the component's size travels in the report.

Only anonymised indices and statistics leave this module. Node ids, public keys and positions are
read to derive the match and are never written to a schedule, a report or an error.
"""

import argparse
import csv
import hashlib
import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path

UK_MESH_REGION_BOX = (54.2, 55.4, -2.6, -0.8)
WINDOW_MS = 24 * 3600 * 1000
BROADCAST_DST = -1

DEFAULT_ROOT = Path("/home/user/mesh-corpus")
DEFAULT_LINKS = DEFAULT_ROOT / "uk-mesh-region" / "network-links-uk-mesh-region.json"
DEFAULT_CORESCOPE = DEFAULT_ROOT / "uk-mesh-region" / "corescope-nodes-20261126.json"
DEFAULT_SIPHON = DEFAULT_ROOT / "eastcoast-mesh-siphon" / "ms48-siphon-20260915-203207.db"
DEFAULT_OUT = DEFAULT_ROOT / "uk-mesh-region" / "derived"


@dataclass(frozen=True)
class TextRow:
    at_ms: int
    sender: str
    recipient: str
    payload_len: int
    packet_id: int = None
    length_source: str = None


def key_hash(value):
    return hashlib.sha256(str(value).encode()).digest()


def in_ne_box(lat, lon):
    if lat is None or lon is None:
        return False
    if lat == 0 and lon == 0:
        return False
    south, north, west, east = UK_MESH_REGION_BOX
    return south <= lat <= north and west <= lon <= east


def load_ne_nodes(links_path=DEFAULT_LINKS, corescope_path=DEFAULT_CORESCOPE):
    """The step 1 node list, in the step 1 index order, with what step 2's ranking needs.

    A link-file node is an observer when it appears in that file's observer list. CoreScope
    supplies relay and advert counts for any node it also holds; a node it does not hold counts
    zero, which only affects a non-observer that no CoreScope record covers.
    """
    links = json.loads(Path(links_path).read_text())
    nodes = {}

    def note(key, observer):
        key = key.lower()
        record = nodes.setdefault(
            key,
            {"key": key, "observer": False, "relay_count_24h": 0, "advert_count": 0},
        )
        record["observer"] = record["observer"] or observer
        return record

    for item in links.get("observers", []):
        note(item["public_key"], True)
    for item in links.get("lastHopNodes", []):
        note(item["public_key"], False)

    corescope = json.loads(Path(corescope_path).read_text())
    for item in corescope.get("nodes", []):
        if not in_ne_box(item.get("lat"), item.get("lon")):
            continue
        record = note(item["public_key"], False)
        record["relay_count_24h"] = int(item.get("relay_count_24h") or 0)
        record["advert_count"] = int(item.get("advert_count") or 0)

    kept = []
    for record in nodes.values():
        record["index"] = None
        kept.append(record)
    kept.sort(key=lambda record: record["key"])
    for index, record in enumerate(kept):
        record["index"] = index
    return kept


def rank_ne_nodes(nodes):
    """uk-mesh-region nodes indices in match order: observers first, then activity, then the key hash."""
    return [
        record["index"]
        for record in sorted(
            nodes,
            key=lambda record: (
                0 if record["observer"] else 1,
                -record["relay_count_24h"],
                -record["advert_count"],
                key_hash(record["key"]),
            ),
        )
    ]


def load_sender_counts(siphon_path=DEFAULT_SIPHON):
    """Every siphon sender, with its text count and its total packet count."""
    connection = sqlite3.connect(Path(siphon_path).resolve().as_uri()+"?mode=ro&immutable=1", uri=True)
    try:
        rows = connection.execute(
            """
            SELECT from_node_id,
                   SUM(CASE WHEN type = 'TEXT_MESSAGE_APP' THEN 1 ELSE 0 END),
                   COUNT(*)
            FROM MeshtasticPacket
            GROUP BY from_node_id
            """
        )
        return {
            str(node_id): (int(texts), int(total))
            for node_id, texts, total in rows
        }
    finally:
        connection.close()


def rank_senders(counts):
    """eastcoast-mesh sender ids by text count, then total packets, then the id hash."""
    return sorted(
        counts,
        key=lambda node_id: (
            -counts[node_id][0],
            -counts[node_id][1],
            key_hash(node_id),
        ),
    )


def fold_index(node_id, ne_count):
    return int.from_bytes(key_hash(node_id), "big") % ne_count


def fold_into(node_id, targets):
    """Fold a sender or recipient onto one of `targets` by its key hash."""
    targets = list(targets)
    if not targets:
        raise ValueError("a mapping needs at least one target node")
    return targets[int.from_bytes(key_hash(node_id), "big") % len(targets)]


def build_mapping(sender_ids, ne_count, component=None):
    """Sender id -> mesh node index.

    Ranks below the number of targets take the targets in order; the rest fold by key hash. With
    no `component`, the targets are `0..ne_count-1`; with one, they are its node indices, so every
    mapped sender lands on a node the topology actually connects.
    """
    targets = list(range(ne_count)) if component is None else list(component)
    if not targets:
        raise ValueError("a mapping needs at least one target node")
    return {
        node_id: (
            targets[rank]
            if rank < len(targets)
            else fold_into(node_id, targets)
        )
        for rank, node_id in enumerate(sender_ids)
    }


def load_world(topology_path):
    """The mesh index space of a topology file: its node count and its largest component.

    A file built by `observed_topology` names the largest component's node indices; a plain
    topology file does not, and every node is then a valid target.
    """
    payload = json.loads(Path(topology_path).read_text(encoding="utf-8"))
    nodes = payload.get("nodes") or []
    node_count = int(payload.get("node_count") or len(nodes))
    observed = payload.get("observed") or {}
    component = observed.get("largest_component_nodes")
    if component is None:
        component = list(range(node_count))
    return {
        "schema": payload.get("schema"),
        "node_count": node_count,
        "component": sorted(int(index) for index in component),
        "components": list(observed.get("components") or []),
    }


def _file_identity(path):
    data = Path(path).read_bytes()
    return {
        "path": str(Path(path)),
        "bytes": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
    }


def schedule_sidecar(path):
    """The world metadata written beside a schedule, so a run can refuse a stale one."""
    return Path(path).with_suffix(".meta.json")


def write_schedule_metadata(rows, path, topology_path):
    """Write the topology identity beside a schedule. The CSV alone cannot name its world."""
    world = load_world(topology_path)
    payload = {
        "schema": "sfpp-replay-schedule-v1",
        "topology": _file_identity(topology_path),
        "world": {
            "schema": world["schema"],
            "node_count": world["node_count"],
            "component_size": len(world["component"]),
            "components": world["components"],
        },
        "rows": len(rows),
        "schedule_sha256": schedule_digest(rows),
    }
    if any(r.get("length_source") == "wire_observed" for r in rows):
        payload["topology"]["path"] = Path(topology_path).name
        payload["length_source"] = "wire_observed"
    schedule_sidecar(path).write_text(
        json.dumps(payload, indent=2) + "\n", encoding="utf-8"
    )
    return payload


def check_schedule_world(schedule_path, topology_path):
    """Refuse a schedule that was built for another world.

    A v3 (largest-component) topology cannot rely on an index-range check: a stale v2 schedule's
    indices can all fall inside the cut world while naming different nodes. The sidecar identities
    make the mismatch detectable. A v3 world therefore requires one; an older world keeps working
    without it, and a sidecar that is present is always checked.
    """
    if not topology_path:
        return
    world = load_world(topology_path)
    sidecar = schedule_sidecar(schedule_path)
    if not sidecar.exists():
        if world["schema"] == "sfpp-topology-v3":
            raise ValueError(
                f"{schedule_path}: no world metadata beside the schedule; a v3 world needs a "
                f"schedule built with --topology-file {topology_path}"
            )
        return
    meta = json.loads(sidecar.read_text(encoding="utf-8"))
    claimed = meta.get("topology") or {}
    actual = _file_identity(topology_path)
    if (claimed.get("sha256"), claimed.get("bytes")) != (
        actual["sha256"],
        actual["bytes"],
    ):
        raise ValueError(
            f"{schedule_path}: schedule is for topology {claimed.get('path')} "
            f"({claimed.get('sha256')}), not {actual['path']} ({actual['sha256']})"
        )


def load_text_rows(siphon_path=DEFAULT_SIPHON, with_packet_ids=False, wire_lengths=False):
    """Every text reception in the siphon, in arrival order.

    A row is one reception by the siphon's radio, not one text: a text heard again through another
    relay is a second row with the same sender and packet id. `with_packet_ids` also loads the
    packet id so `first_receptions` can tell them apart.
    """
    connection = sqlite3.connect(Path(siphon_path).resolve().as_uri()+"?mode=ro&immutable=1", uri=True)
    try:
        packet_column = "mp.mesh_packet_id" if with_packet_ids else "NULL"
        rows = connection.execute(
            f"""
            SELECT lp.recorded_at, mp.from_node_id, mp.to_node_id,
                   LENGTH(lp.payload_bytes), {packet_column}
            FROM MeshtasticPacket mp
            JOIN LoraPacket lp ON lp.id = mp.original_id
            WHERE mp.type = 'TEXT_MESSAGE_APP'
            ORDER BY lp.recorded_at, mp.id
            """
        )
        return [
            TextRow(
                int(at_ms),
                str(sender),
                str(recipient),
                int(length) - 16 if wire_lengths else int(length),
                None if packet_id is None else int(packet_id),
                "wire_observed" if wire_lengths else None,
            )
            for at_ms, sender, recipient, length, packet_id in rows
        ]
    finally:
        connection.close()


def first_receptions(rows):
    """Keep the first reception of each (sender, packet id), dropping the repeats.

    A repeat is the same text heard again through another relay a few seconds later. Rows with no
    packet id are kept.
    """
    seen = set()
    out = []
    for row in rows:
        if row.packet_id is not None:
            key = (row.sender, row.packet_id)
            if key in seen:
                continue
            seen.add(key)
        out.append(row)
    return out


def broadcast_node_id(siphon_path=DEFAULT_SIPHON):
    connection = sqlite3.connect(Path(siphon_path).resolve().as_uri()+"?mode=ro&immutable=1", uri=True)
    try:
        row = connection.execute(
            "SELECT id FROM MeshtasticNode WHERE hex_id = '!ffffffff' OR node_num = 4294967295"
        ).fetchone()
        return None if row is None else str(row[0])
    finally:
        connection.close()


def busiest_window(rows, window_ms=WINDOW_MS):
    """The text-bearing window of `window_ms` with the most texts, earliest on a tie.

    The window is [end - window_ms + 1, end] over integer milliseconds, so no timestamp can be
    counted on both sides of a boundary.
    """
    if not rows:
        raise ValueError("no text rows")
    stamps = sorted(row.at_ms for row in rows)
    left = 0
    best = (-1, None, None)
    for right, at_ms in enumerate(stamps):
        cutoff = at_ms - window_ms + 1
        while stamps[left] < cutoff:
            left += 1
        count = right - left + 1
        if count > best[0]:
            best = (count, cutoff, at_ms)
    return best[1], best[2], best[0]


def schedule_rows(rows, mapping, broadcast_id, ne_count, start_ms, end_ms, component=None):
    """CSV rows for texts in the inclusive window, sorted as the siphon ordered them."""
    targets = list(range(ne_count)) if component is None else list(component)
    out = []
    for row in rows:
        if row.at_ms < start_ms or row.at_ms > end_ms:
            continue
        if broadcast_id is not None and row.recipient == broadcast_id:
            destination = BROADCAST_DST
        else:
            destination = mapping.get(row.recipient)
            if destination is None:
                destination = fold_into(row.recipient, targets)
        out.append(
            {
                "t_s": f"{(row.at_ms - start_ms) / 1000.0:.3f}",
                "at_ms": row.at_ms,
                "src_index": mapping[row.sender],
                "dst_index": destination,
                "payload_len": row.payload_len,
            }
        )
        if row.length_source:
            out[-1]["length_source"] = row.length_source
    return out


def write_schedule(rows, path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=["t_s", "src_index", "dst_index", "payload_len"]
            + (["length_source"] if any(r.get("length_source") for r in rows) else []),
            extrasaction="ignore",
        )
        writer.writeheader()
        writer.writerows(rows)


def read_schedule(path):
    """Load a replay CSV into the form the simulator's text driver consumes."""
    rows = []
    with Path(path).open(newline="") as handle:
        for row in csv.DictReader(handle):
            rows.append(
                {
                    "t_s": float(row["t_s"]),
                    "src_index": int(row["src_index"]),
                    "dst_index": int(row["dst_index"]),
                    "payload_len": int(row["payload_len"]),
                    **({"length_source": row["length_source"]} if row.get("length_source") else {}),
                }
            )
    return rows


def schedule_digest(rows):
    body = "\n".join(
        f"{row['t_s']},{row['src_index']},{row['dst_index']},{row['payload_len']}"
        + (f",{row['length_source']}" if row.get("length_source") else "")
        for row in rows
    )
    return hashlib.sha256(body.encode()).hexdigest()


def mapping_digest(sender_ids, mapping, ne_count, component=None):
    """A digest of the rank-to-index mapping only, with no id or key in the material."""
    size = ne_count if component is None else len(component)
    body = "\n".join(
        f"{rank},{mapping[node_id]}"
        for rank, node_id in enumerate(sender_ids)
        if rank < size
    )
    folded = "\n".join(
        f"{rank},{mapping[node_id]}"
        for rank, node_id in enumerate(sender_ids)
        if rank >= size
    )
    return hashlib.sha256((body + "\n--\n" + folded).encode()).hexdigest()


def per_hour(rows, start_ms):
    counts = [0] * 24
    for row in rows:
        bucket = (row["at_ms"] - start_ms) // 3_600_000
        if 0 <= bucket < 24:
            counts[bucket] += 1
    return counts


def slice_rows(raw_rows, start_ms, end_ms):
    return [row for row in raw_rows if start_ms <= row.at_ms <= end_ms]


def top_mapped(rows, limit=10):
    counts = {}
    for row in rows:
        counts[row["src_index"]] = counts.get(row["src_index"], 0) + 1
    total = len(rows)
    ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))[:limit]
    return [
        {
            "index": index,
            "texts": count,
            "share": round(count / total, 6) if total else 0.0,
        }
        for index, count in ranked
    ]


def build_inputs(
    links_path=DEFAULT_LINKS,
    corescope_path=DEFAULT_CORESCOPE,
    siphon_path=DEFAULT_SIPHON,
    unique=False,
    window=None,
    topology_file=None,
    wire_lengths=False,
):
    nodes = load_ne_nodes(links_path, corescope_path)
    ne_count = len(nodes)
    world = load_world(topology_file) if topology_file else None
    component = world["component"] if world else None
    ranked_ne = rank_ne_nodes(nodes)
    counts = load_sender_counts(siphon_path)
    senders = rank_senders(counts)
    mapping = build_mapping(senders, ne_count, component=component)
    rows = load_text_rows(siphon_path, with_packet_ids=unique, wire_lengths=wire_lengths)
    if unique:
        # The sender ranking above still counts every reception, so the same senders map to the
        # same nodes as in the standard replay and only the repeats are gone.
        rows = first_receptions(rows)
    start_ms, end_ms, best_count = busiest_window(rows)
    if window is not None:
        # A window chosen by the caller, for reading one day with and without the repeats.
        start_ms, end_ms = int(window[0]), int(window[1])
        best_count = sum(1 for row in rows if start_ms <= row.at_ms <= end_ms)
    broadcast = broadcast_node_id(siphon_path)
    return {
        "nodes": nodes,
        "ne_count": ne_count,
        "world": world,
        "component": component,
        "ranked_ne": ranked_ne,
        "counts": counts,
        "senders": senders,
        "mapping": mapping,
        "rows": rows,
        "start_ms": start_ms,
        "end_ms": end_ms,
        "best_count": best_count,
        "broadcast": broadcast,
    }


def make_report(inputs):
    ne_count = inputs["ne_count"]
    component = inputs.get("component")
    world = inputs.get("world") or {}
    rows = inputs["rows"]
    start_ms = inputs["start_ms"]
    end_ms = inputs["end_ms"]
    mapping = inputs["mapping"]
    broadcast = inputs["broadcast"]
    window = schedule_rows(
        rows, mapping, broadcast, ne_count, start_ms, end_ms, component=component
    )
    full = schedule_rows(
        rows, mapping, broadcast, ne_count, rows[0].at_ms, rows[-1].at_ms,
        component=component,
    )
    report = {
        "ne_nodes": ne_count,
        "world_nodes": world.get("node_count", ne_count),
        "component_size": len(component) if component is not None else ne_count,
        "component_nodes": list(component) if component is not None else None,
        "components": list(world.get("components") or []),
        "observers": sum(1 for node in inputs["nodes"] if node["observer"]),
        "senders": len(inputs["senders"]),
        "text_senders": sum(1 for count in inputs["counts"].values() if count[0]),
        "texts": len(rows),
        "slice_start_ms": start_ms,
        "slice_end_ms": end_ms,
        "slice_texts": len(window),
        "slice_per_hour": per_hour(window, start_ms),
        "slice_top10": top_mapped(window),
        "mapping_sha256": mapping_digest(
            inputs["senders"], mapping, ne_count, component=component
        ),
        "window_sha256": schedule_digest(window),
        "full_sha256": schedule_digest(full),
        "window_rows": window,
        "full_rows": full,
    }
    return report


def print_report(report):
    print(
        f"uk-mesh-region nodes: {report['ne_nodes']} ({report['observers']} observers); "
        f"eastcoast-mesh senders: {report['senders']} ({report['text_senders']} sent text)"
    )
    if report.get("component_nodes") is not None:
        print(
            f"world: {report['world_nodes']} nodes, "
            f"component {report['component_size']} {report['components']}"
        )
    print(
        f"busiest 24 h: {report['slice_texts']} texts, "
        f"ms {report['slice_start_ms']}..{report['slice_end_ms']}"
    )
    print("texts per hour: " + " ".join(str(n) for n in report["slice_per_hour"]))
    print("top-10 mapped senders:")
    for item in report["slice_top10"]:
        print(
            f"  node {item['index']:3d}  {item['texts']:5d} texts  "
            f"{100.0 * item['share']:6.2f}%"
        )
    print(f"mapping sha256: {report['mapping_sha256']}")
    print(f"window sha256:  {report['window_sha256']}")
    print(f"full sha256:    {report['full_sha256']}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--links", default=str(DEFAULT_LINKS))
    parser.add_argument("--corescope", default=str(DEFAULT_CORESCOPE))
    parser.add_argument("--siphon", default=str(DEFAULT_SIPHON))
    parser.add_argument("--out-dir", default=str(DEFAULT_OUT))
    parser.add_argument(
        "--topology-file",
        help="map senders onto this topology file's largest connected component instead of "
        "0..UK_MESH_REGION_N-1 (the observed world leaves isolated nodes out of the replay)",
    )
    parser.add_argument("--json", help="also write the anonymised report here")
    parser.add_argument(
        "--unique",
        action="store_true",
        help="drop repeat receptions of one text (same sender and packet id), choose the busiest "
        "24 h by distinct texts, and write eastcoast-mesh-replay-*-unique.csv beside the standard files",
    )
    parser.add_argument(
        "--window",
        help="START_MS,END_MS: replay this window instead of the busiest 24 h (for example the "
        "standard replay's, read without its repeats)",
    )
    parser.add_argument("--wire-lengths", action="store_true", help="use observed frame bytes less the radio header")
    args = parser.parse_args(argv)

    window = None if not args.window else tuple(int(v) for v in args.window.split(","))
    inputs = build_inputs(
        args.links,
        args.corescope,
        args.siphon,
        unique=args.unique,
        window=window,
        topology_file=args.topology_file,
        wire_lengths=args.wire_lengths,
    )
    report = make_report(inputs)
    out_dir = Path(args.out_dir)
    suffix = ("-unique" if args.unique else "") + ("-wire" if args.wire_lengths else "")
    window_path = out_dir / f"eastcoast-mesh-replay-busiest24h{suffix}.csv"
    full_path = out_dir / f"eastcoast-mesh-replay-full{suffix}.csv"
    write_schedule(report["window_rows"], window_path)
    write_schedule(report["full_rows"], full_path)
    if args.topology_file:
        write_schedule_metadata(report["window_rows"], window_path, args.topology_file)
        write_schedule_metadata(report["full_rows"], full_path, args.topology_file)
    print_report(report)
    print(f"wrote {window_path}")
    print(f"wrote {full_path}")
    if args.json:
        payload = {key: value for key, value in report.items() if not key.endswith("_rows")}
        Path(args.json).write_text(json.dumps(payload, indent=2) + "\n")
    return report


if __name__ == "__main__":
    main()
