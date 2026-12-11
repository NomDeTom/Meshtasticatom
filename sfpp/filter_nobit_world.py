"""Filter a no-bit sender set out of an anonymised world and renumber it densely.

Removes the no-bit nodes (except observers, kept and marked relay_only) with every incident
link and sense pair, remaps every index-bearing field to dense 0..N-1, and writes an index map
beside the topology. The map keeps sim indices only: no raw ids, names or capture paths.
"""
import argparse
import copy
import hashlib
import json
from pathlib import Path


def _node_table_hash(nodes):
    rows = sorted(
        (int(node["index"]), str(node.get("role") or "CLIENT")) for node in nodes
    )
    return hashlib.sha256(
        "\n".join(f"{index}:{role}" for index, role in rows).encode()
    ).hexdigest()[:12]


def _load_list(path):
    data = json.loads(Path(path).read_text())
    if isinstance(data, dict):
        data = data.get("indices") or data.get("nobit") or []
    return {int(index) for index in data}


def filter_world(topology, nobit, name, in_world_old=314):
    """Return (dense topology, index map). Indices are remapped to 0..len(nodes)-1."""
    base_nodes = copy.deepcopy(topology["nodes"])
    base_node_count = max(int(node["index"]) for node in base_nodes) + 1
    base_node_table = _node_table_hash(base_nodes)
    top = copy.deepcopy(topology)
    nobit = {int(i) for i in nobit}
    present = sorted(int(node["index"]) for node in top["nodes"])
    observers = {int(n["index"]) for n in top["nodes"] if n.get("observer")}
    removed = sorted(i for i in nobit if i in present and i not in observers)
    kept_observers = sorted(i for i in nobit if i in present and i in observers)
    retained = [i for i in present if i not in removed]
    old_to_new = {old: new for new, old in enumerate(retained)}
    to_old = {new: old for old, new in old_to_new.items()}

    nodes = []
    for old in retained:
        node = next(n for n in top["nodes"] if int(n["index"]) == old)
        node = copy.deepcopy(node)
        node["index"] = old_to_new[old]
        if old in kept_observers:
            node["relay_only"] = True
        if node.get("ignore_relays"):
            node["ignore_relays"] = sorted(
                old_to_new[int(j)] for j in node["ignore_relays"] if int(j) in old_to_new)
        nodes.append(node)

    links = []
    for link in top.get("links") or []:
        a, b = int(link["a"]), int(link["b"])
        if a in old_to_new and b in old_to_new:
            link = copy.deepcopy(link)
            link["a"], link["b"] = old_to_new[a], old_to_new[b]
            links.append(link)

    sense = []
    for a, b, rssi in top.get("sense") or []:
        a, b = int(a), int(b)
        if a in old_to_new and b in old_to_new:
            sense.append([old_to_new[a], old_to_new[b], rssi])

    proxies = []
    for entry in top.get("proxies") or []:
        proxy = int(entry["proxy"])
        if proxy in old_to_new:
            entry = copy.deepcopy(entry)
            entry["proxy"] = old_to_new[proxy]
            proxies.append(entry)

    try:
        cx = sum(float(n["x"]) for n in nodes) / len(nodes)
        cy = sum(float(n["y"]) for n in nodes) / len(nodes)
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        pass
    else:
        for node in nodes:
            node["x"] = float(node["x"]) - cx
            node["y"] = float(node["y"]) - cy
    top["nodes"] = nodes
    top["links"] = links
    if "sense" in top:
        top["sense"] = sense
    if "proxies" in top:
        top["proxies"] = proxies
    top["node_count"] = len(nodes)
    top["observer_count"] = sum(1 for n in nodes if n.get("observer"))
    top["archive_count"] = sum(1 for n in nodes if n.get("archive"))
    top["sense_pairs"] = len(sense)
    observed = top.setdefault("observed", {})
    observed["observers"] = top["observer_count"]
    observed["archives"] = top["archive_count"]
    observed["proxies"] = len(proxies)
    if "directed" in observed:
        observed["directed"] = len(links)
    if "pairs" in observed:
        observed["pairs"] = len({frozenset((int(l["a"]), int(l["b"]))) for l in links})
    observed["builder"] = "filter-nobit-dense"
    observed["removed_nobit_nodes"] = removed
    observed["kept_nobit_observers"] = kept_observers
    observed["in_world_old"] = int(in_world_old)
    observed["in_world_new"] = sum(1 for old in retained if old < int(in_world_old))

    mapping = {
        "schema": "sfpp-index-map-v1",
        "world": name,
        "in_world_old": int(in_world_old),
        "in_world_new": sum(1 for old in retained if old < int(in_world_old)),
        "old_to_new": {str(old): new for old, new in old_to_new.items()},
        "new_to_old": [to_old[new] for new in range(len(retained))],
        "removed_nobit_old": removed,
        "kept_nobit_observers": kept_observers,
        "base_node_count": base_node_count,
        "base_node_table": base_node_table,
    }
    return top, mapping


def remap_mask(mask_doc, mapping):
    """Remap an observer uptime mask's keys to dense indices; drop removed observers."""
    old_to_new = {int(k): int(v) for k, v in (mapping.get("old_to_new") or {}).items()}
    out = {}
    for key, value in mask_doc.items():
        if key == "mask":
            out["mask"] = {str(old_to_new[int(node)]): spans
                           for node, spans in (value or {}).items()
                           if int(node) in old_to_new}
        else:
            out[key] = copy.deepcopy(value)
    return out


def remap_profile(profile, mapping, clear_role_spread=False, nodes=None):
    """Remap node_rates/external_busy to dense indices; drop removed nodes' entries.

    `clear_role_spread` drops a class's role spread when that class also carries per-node rates.
    The generator prefers the spread, so keeping both would leave the translated node rates
    unused. The line-3 profile is the case this fixes.
    """
    out = copy.deepcopy(profile)
    old_to_new = {int(k): int(v) for k, v in (mapping.get("old_to_new") or {}).items()}
    for cls in out.get("classes") or []:
        rates = cls.get("node_rates")
        if rates:
            cls["node_rates"] = {str(old_to_new[int(k)]): v
                                 for k, v in rates.items() if int(k) in old_to_new}
            if clear_role_spread:
                cls["role_spread"] = {}
    busy = out.get("external_busy")
    if busy:
        out["external_busy"] = {str(old_to_new[int(k)]): v
                                for k, v in busy.items() if int(k) in old_to_new}
    name = str(out.get("name") or "")
    if name and not name.endswith("-nobit-filtered"):
        out["name"] = name + "-nobit-filtered"
    if nodes is not None:
        out["world"] = mapping.get("world")
        out["node_count"] = len(nodes)
        out["node_table"] = _node_table_hash(nodes)
    return out


def filter_replay(replay, mapping):
    """Drop no-bit originations from a replay and remap its src, mask and tail emitters."""
    out = copy.deepcopy(replay)
    old_to_new = {int(k): int(v) for k, v in (mapping.get("old_to_new") or {}).items()}
    removed = {int(x) for x in mapping.get("removed_nobit_old") or []}
    packets = []
    for packet in out.get("packets") or []:
        src = packet.get("src")
        if src is not None:
            src = int(src)
            if src in removed:
                continue
            if src not in old_to_new:
                continue
            packet["src"] = old_to_new[src]
        packets.append(packet)
    out["packets"] = packets
    if "mask" in out:
        out["mask"] = {str(old_to_new[int(node)]): spans
                       for node, spans in (out.get("mask") or {}).items()
                       if int(node) in old_to_new}
    if "tail_emitters" in out:
        out["tail_emitters"] = [old_to_new[int(i)] for i in out["tail_emitters"]
                                if int(i) in old_to_new]
    if "proxy_packets" in out:
        out["proxy_packets"] = sum(1 for p in packets if p.get("proxy"))
    if "tail_packets" in out:
        out["tail_packets"] = sum(1 for p in packets if p.get("tail"))
    return out


def _arg(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--world", required=True)
    ap.add_argument("--nobit", required=True)
    ap.add_argument("--out-world", required=True, help="directory for topology + index_map.json")
    ap.add_argument("--name", required=True)
    ap.add_argument("--in-world-old", type=int, default=314)
    ap.add_argument("--mask", default=None, help="observer uptime mask to remap")
    ap.add_argument("--out-mask", default=None)
    ap.add_argument("--profile", action="append", default=[], help="profile to remap")
    ap.add_argument("--out-profile-dir", default=None)
    ap.add_argument(
        "--clear-role-spread",
        action="store_true",
        help="drop a class's role spread when its node rates are remapped",
    )
    return ap.parse_args(argv)


def main(argv=None):
    args = _arg(argv)
    top, mapping = filter_world(
        json.loads(Path(args.world).read_text()), _load_list(args.nobit),
        args.name, in_world_old=args.in_world_old)
    out = Path(args.out_world)
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"{len(top['nodes'])}_{args.name}-topology.json"
    path.write_text(json.dumps(top))
    (out / "index_map.json").write_text(json.dumps(mapping, indent=1))
    summary = {
        "nodes": len(top["nodes"]), "links": len(top["links"]),
        "removed": len(mapping["removed_nobit_old"]),
        "kept_observers": mapping["kept_nobit_observers"],
        "sense_pairs": top["sense_pairs"], "proxies": len(top.get("proxies") or []),
        "topology": str(path),
    }
    if args.mask:
        mask = remap_mask(json.loads(Path(args.mask).read_text()), mapping)
        mask_path = Path(args.out_mask) if args.out_mask else out / f"{args.name}-mask.json"
        mask_path.parent.mkdir(parents=True, exist_ok=True)
        mask_path.write_text(json.dumps(mask))
        summary["mask"] = str(mask_path)
    for profile_path in args.profile:
        profile = remap_profile(
            json.loads(Path(profile_path).read_text()),
            mapping,
            clear_role_spread=args.clear_role_spread,
            nodes=top["nodes"],
        )
        profile_dir = Path(args.out_profile_dir) if args.out_profile_dir else Path("sfpp/profiles")
        profile_dir.mkdir(parents=True, exist_ok=True)
        profile_path_out = profile_dir / f"{profile['name']}.json"
        profile_path_out.write_text(json.dumps(profile))
        summary.setdefault("profiles", []).append(str(profile_path_out))
    print(json.dumps(summary))


if __name__ == "__main__":
    main()
