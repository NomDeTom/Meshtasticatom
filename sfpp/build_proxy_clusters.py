"""Build a proxy-cluster world from an anonymised base world.

Proxies cluster on a parent, do not hear the parent or their own cluster, do not relay
(`rebroadcast_mode` NONE), and are never observers. Placement:
  * near: each observer/gateway gets a cluster on its strongest-link neighbour, in
    proportion to the outside nodes that gateway hears (the measured outside world);
  * far: parents are the non-observer in-world nodes with the most hops to the nearest
    observer (ties by lowest degree); proxies spread over the top max(44, N/10).
"""

import json
import math
from collections import deque
from pathlib import Path

# Outside-census role mix, 1000 slots: CLIENT 59.4, CLIENT_BASE 17.8, CLIENT_MUTE 17.4,
# ROUTER 3.0, ROUTER_LATE 1.7, TRACKER 0.7.
CENSUS = (
    ["CLIENT"] * 594
    + ["CLIENT_BASE"] * 178
    + ["CLIENT_MUTE"] * 174
    + ["ROUTER"] * 30
    + ["ROUTER_LATE"] * 17
    + ["TRACKER"] * 7
)


def undirected(ids, links):
    adj = {i: set() for i in ids}
    for link in links:
        adj[link["a"]].add(link["b"])
        adj[link["b"]].add(link["a"])
    return adj


def hops_from(adj, sources):
    dist = {s: 0 for s in sources}
    queue = deque(sources)
    while queue:
        node = queue.popleft()
        for nxt in adj[node]:
            if nxt not in dist:
                dist[nxt] = dist[node] + 1
                queue.append(nxt)
    return dist


def far_parent_order(topology, observers):
    ids = [n["index"] for n in topology["nodes"]]
    adj = undirected(ids, topology["links"])
    hops = hops_from(adj, observers)
    observers = set(observers)
    degree = {i: len(adj[i]) for i in ids}
    candidates = [i for i in ids if i not in observers and degree[i] > 0]
    candidates.sort(key=lambda i: (-hops.get(i, 10 ** 9), degree[i], i))
    return candidates


def distribute(total, weights):
    """Largest-remainder proportional allocation; a zero weight gets none."""
    out = {k: 0 for k in weights}
    keys = [k for k, v in weights.items() if v > 0]
    if not keys:
        keys = list(weights)
        if not keys:
            return out
        base, rem = divmod(total, len(keys))
        for k in keys:
            out[k] = base
        for k in keys[:rem]:
            out[k] += 1
        return out
    weight_sum = sum(weights[k] for k in keys)
    raw = {k: total * weights[k] / weight_sum for k in keys}
    for k in keys:
        out[k] = int(math.floor(raw[k]))
    remaining = total - sum(out.values())
    for k in sorted(keys, key=lambda k: (-(raw[k] - out[k]), k))[:remaining]:
        out[k] += 1
    return out


def census_role(index):
    return CENSUS[index % len(CENSUS)]


def build_proxy_world(topology, placement, scale, roles, near_weights=None, count_1x=421):
    if placement not in ("near", "far"):
        raise ValueError(f"unknown placement {placement!r}")
    if roles not in ("mute", "census"):
        raise ValueError(f"unknown roles {roles!r}")
    nodes = [dict(n) for n in topology["nodes"]]
    base_links = [dict(l) for l in topology["links"]]
    out_links = list(base_links)
    observers = [n["index"] for n in nodes if n.get("observer")]
    node_by = {n["index"]: n for n in nodes}
    count = max(1, round(count_1x * float(scale)))
    clusters = []
    if placement == "near":
        parent_of = {}
        for gateway in observers:
            best = None
            for link in base_links:
                if link["a"] != gateway and link["b"] != gateway:
                    continue
                other = link["b"] if link["a"] == gateway else link["a"]
                snr = link.get("snr")
                if snr is None:
                    continue
                if best is None or snr > best[0] or (snr == best[0] and other < best[1]):
                    best = (snr, other)
            if best is not None:
                parent_of[gateway] = best[1]
        weights = {g: float((near_weights or {}).get(g, 0.0)) for g in parent_of}
        if not any(weights.values()):
            weights = {g: 1.0 for g in parent_of}
        for gateway, n in distribute(count, weights).items():
            if n > 0:
                clusters.append((parent_of[gateway], n))
    else:
        order = far_parent_order(topology, observers)
        if not order:
            raise ValueError("no far parents")
        chosen = order[: max(44, int(math.ceil(count / 10.0)))]
        counts = {p: 0 for p in chosen}
        for k in range(count):
            counts[chosen[k % len(chosen)]] += 1
        clusters = [(p, n) for p, n in counts.items() if n > 0]
    next_index = len(nodes)
    for parent, n in clusters:
        parent_node = node_by[parent]
        proxies = list(range(next_index, next_index + n))
        next_index += n
        cluster = set(proxies) | {parent}
        for index in proxies:
            node = dict(parent_node)
            node.update(
                index=index,
                role="CLIENT_MUTE" if roles == "mute" else census_role(index),
                observer=False,
                archive=False,
                holdout=False,
                position_source="proxy",
                role_source="derived-proxy",
                relay_only=False,
                rebroadcast_mode="NONE",
                proxy_parent=parent,
            )
            nodes.append(node)
            for link in base_links:
                if link["a"] != parent and link["b"] != parent:
                    continue
                copied = dict(link)
                if copied["a"] == parent:
                    copied["a"] = index
                if copied["b"] == parent:
                    copied["b"] = index
                other = copied["b"] if copied["a"] == index else copied["a"]
                if other in cluster:
                    continue
                out_links.append(copied)
    # The world guard wants the whole-node centroid at (0,0); the proxies are co-located with
    # their parents, so adding them shifts it and the derived world must be recentred.
    if nodes:
        cx = sum(n["x"] for n in nodes) / len(nodes)
        cy = sum(n["y"] for n in nodes) / len(nodes)
        for n in nodes:
            n["x"] = round(n["x"] - cx, 2)
            n["y"] = round(n["y"] - cy, 2)
    out = dict(topology)
    out["nodes"] = nodes
    out["links"] = out_links
    return out


def assert_no_proxy_relays(world):
    proxies = [n for n in world["nodes"] if n.get("position_source") == "proxy"]
    relaying = [
        n["index"]
        for n in proxies
        if n.get("rebroadcast_mode") != "NONE" and n.get("role") != "CLIENT_MUTE"
    ]
    return {
        "proxies": len(proxies),
        "relaying": len(relaying),
        "observer_true": sum(1 for n in proxies if n.get("observer")),
    }


def main(argv=None):
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", required=True)
    parser.add_argument("--near-weights", required=True)
    parser.add_argument("--placement", required=True, choices=("near", "far"))
    parser.add_argument("--scale", type=float, required=True)
    parser.add_argument("--roles", required=True, choices=("mute", "census"))
    parser.add_argument("--out", required=True)
    parser.add_argument("--count-1x", type=int, default=421)
    args = parser.parse_args(argv)
    topology = json.loads(Path(args.base).read_text())
    weights = {int(k): float(v) for k, v in json.loads(Path(args.near_weights).read_text()).items()}
    world = build_proxy_world(topology, args.placement, args.scale, args.roles, weights, args.count_1x)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "topology.json").write_text(json.dumps(world, separators=(",", ":")))
    print(args.out, assert_no_proxy_relays(world))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
