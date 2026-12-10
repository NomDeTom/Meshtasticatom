"""Build a derived world that keeps each observer's strongest share of its in-world links.

The mesh's 44 observers hear too many relays: the audience per packet is about twice the
capture's. This dial prunes each observer's own in-world links (both ends below the in-world
count) to its strongest fraction by availability, leaving every other link and every outside
link untouched. The derived world inherits an already-anonymised node set and links.
"""

import argparse
import json
import statistics
from copy import deepcopy
from pathlib import Path


def prune_observers(topology, fraction, in_world=314):
    """Return a copy with each observer's weakest in-world links removed.

    A link touching two observers survives if either keeps it, because the other observer
    still hears through it. Outside links (an endpoint at or above ``in_world``) are kept.
    """
    out = deepcopy(topology)
    links = out.get("links", [])
    observers = {n["index"] for n in out.get("nodes", []) if n.get("observer")}
    by_observer = {o: [] for o in observers}
    for position, link in enumerate(links):
        a, b = int(link["a"]), int(link["b"])
        if a >= in_world or b >= in_world:
            continue
        if a in observers:
            by_observer[a].append(position)
        if b in observers:
            by_observer[b].append(position)

    kept_by = {}
    for observer, positions in by_observer.items():
        ranked = sorted(
            positions,
            key=lambda q: (
                -(links[q].get("avail") or 0.0),
                -(links[q].get("snr") or 0.0),
                links[q]["a"], links[q]["b"],
            ),
        )
        n_keep = min(len(ranked), max(2, int(round(fraction * len(ranked)))))
        for position in ranked[:n_keep]:
            kept_by.setdefault(position, set()).add(observer)

    removed = set()
    for position, link in enumerate(links):
        a, b = int(link["a"]), int(link["b"])
        if a >= in_world or b >= in_world:
            continue
        ends = (a, b)
        touched = {o for o in ends if o in observers}
        if not touched:
            continue
        if not (touched & kept_by.get(position, set())):
            removed.add(position)
    out["links"] = [link for position, link in enumerate(links) if position not in removed]

    degrees = []
    for observer in observers:
        degrees.append(sum(
            1 for link in out["links"]
            if int(link["a"]) < in_world and int(link["b"]) < in_world
            and observer in (int(link["a"]), int(link["b"]))
        ))
    observed = out.setdefault("observed", {})
    observed["observer_prune"] = {
        "fraction": fraction,
        "in_world": in_world,
        "links_before": len(links),
        "links_after": len(out["links"]),
        "observer_links_removed": len(removed),
        "observer_degree_min": min(degrees) if degrees else None,
        "observer_degree_mean": round(statistics.mean(degrees), 2) if degrees else None,
        "observer_degree_max": max(degrees) if degrees else None,
    }
    out["observer_count"] = len(observers)
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--input", required=True, help="source topology JSON")
    ap.add_argument("--output-dir", required=True, help="world directory to write")
    ap.add_argument("--fraction", type=float, required=True, help="share of each observer's in-world links to keep")
    ap.add_argument("--in-world", type=int, default=314, help="node index at or above which a node is outside")
    ap.add_argument("--name", required=True, help="world name used in the file name")
    args = ap.parse_args(argv)
    if not 0.0 < args.fraction <= 1.0:
        raise SystemExit("--fraction must be in (0, 1]")

    topology = json.loads(Path(args.input).read_text())
    out = prune_observers(topology, args.fraction, args.in_world)
    text = json.dumps(out)
    if any(word in text for word in ('"lat"', '"lon"', "latitude", "longitude")):
        raise SystemExit("output carries latitude/longitude; refusing")
    directory = Path(args.output_dir)
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / f"{len(out['nodes'])}_{args.name}-topology.json"
    target.write_text(json.dumps(out, indent=1) + "\n")
    print(json.dumps({"world": str(target), "nodes": len(out["nodes"]),
                      "links": len(out["links"]), "observers": out["observer_count"],
                      "prune": out["observed"]["observer_prune"]}, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
