"""Build a derived world that keeps only the strongest links of a named source set.

The held-out capture's local packets are concentrated in a set of sources that reach at most
two of the 44 observers over a whole window: they are not on the observer backbone. This dial
prunes each of those sources' links to its strongest N by availability, leaving every other
source and link untouched. The source list is sim indices only (no real ids); the derived world
inherits an already-anonymised node set and links.
"""

import argparse
import json
import statistics
from copy import deepcopy
from pathlib import Path


def prune_sources(topology, sources, keep, in_world=314):
    """Return a copy with each named source's links cut to its strongest ``keep`` by availability."""
    if keep < 1:
        raise ValueError("keep must be at least 1")
    out = deepcopy(topology)
    links = out.get("links", [])
    sources = {int(s) for s in sources if int(s) < in_world}
    incident = {s: [] for s in sources}
    for position, link in enumerate(links):
        a, b = int(link["a"]), int(link["b"])
        if a in sources:
            incident[a].append(position)
        if b in sources:
            incident[b].append(position)

    kept_by = {}
    for source, positions in incident.items():
        ranked = sorted(
            positions,
            key=lambda p: (
                -(links[p].get("avail") or 0.0),
                -(links[p].get("snr") or 0.0),
                links[p]["a"], links[p]["b"],
            ),
        )
        for position in ranked[:keep]:
            kept_by.setdefault(position, set()).add(source)

    removed = set()
    for position, link in enumerate(links):
        a, b = int(link["a"]), int(link["b"])
        touched = {s for s in (a, b) if s in sources}
        if not touched:
            continue
        if not (touched & kept_by.get(position, set())):
            removed.add(position)
    out["links"] = [link for position, link in enumerate(links) if position not in removed]

    degrees = []
    for source in sources:
        degrees.append(sum(
            1 for link in out["links"]
            if source in (int(link["a"]), int(link["b"]))
        ))
    observed = out.setdefault("observed", {})
    observed["source_prune"] = {
        "sources": len(sources),
        "keep": keep,
        "links_before": len(links),
        "links_after": len(out["links"]),
        "source_links_removed": len(removed),
        "source_degree_min": min(degrees) if degrees else None,
        "source_degree_mean": round(statistics.mean(degrees), 2) if degrees else None,
        "source_degree_max": max(degrees) if degrees else None,
    }
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--input", required=True, help="source topology JSON")
    ap.add_argument("--sources", required=True, help="JSON list of in-world source indices")
    ap.add_argument("--keep", type=int, required=True, help="links to keep per source, strongest first")
    ap.add_argument("--output-dir", required=True)
    ap.add_argument("--name", required=True)
    ap.add_argument("--in-world", type=int, default=314)
    args = ap.parse_args(argv)

    topology = json.loads(Path(args.input).read_text())
    sources = json.loads(Path(args.sources).read_text())
    out = prune_sources(topology, sources, args.keep, args.in_world)
    text = json.dumps(out)
    if any(word in text for word in ('"lat"', '"lon"', "latitude", "longitude")):
        raise SystemExit("output carries latitude/longitude; refusing")
    directory = Path(args.output_dir)
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / f"{len(out['nodes'])}_{args.name}-topology.json"
    target.write_text(json.dumps(out, indent=1) + "\n")
    print(json.dumps({"world": str(target), "nodes": len(out["nodes"]),
                      "links": len(out["links"]), "prune": out["observed"]["source_prune"]}, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
