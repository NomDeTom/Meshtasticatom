"""Build a derived world that attenuates a named source set's links by a fixed dB.

The always-local sources reach their 1-2 observers with hops to spare: isolation, not hops
exhausted. This dial weakens every link of those sources (both ends, in-world and outside) so
the one strong link to the relay flood is weakened too, unlike keep-strongest pruning. The SNR
drops by the dB and the availability follows the world's own presence model,
f(snr) = 0.4 + 0.6 / (1 + exp(-(snr + 8) / 6)), scaled by f(new)/f(old). The source list is
sim indices only (no real ids); the derived world inherits an anonymised node set and links.
"""

import argparse
import json
import math
from copy import deepcopy
from pathlib import Path


def _f(snr):
    return 0.4 + 0.6 / (1.0 + math.exp(-(float(snr) + 8.0) / 6.0))


def attenuate_sources(topology, sources, db, in_world=314):
    """Return a copy with every link touching a named source attenuated by ``db``."""
    if db < 0:
        raise ValueError("db must be non-negative")
    out = deepcopy(topology)
    sources = {int(s) for s in sources if int(s) < in_world}
    touched = 0
    for link in out.get("links", []):
        if int(link["a"]) not in sources and int(link["b"]) not in sources:
            continue
        old = float(link["snr"])
        new = old - db
        link["snr"] = round(new, 3)
        if link.get("avail") is not None:
            link["avail"] = round(min(0.98, max(0.02, float(link["avail"]) * _f(new) / _f(old))), 4)
        link["attenuated_db"] = db
        touched += 1
    observed = out.setdefault("observed", {})
    observed["source_attenuate"] = {
        "sources": len(sources),
        "db": db,
        "links_attenuated": touched,
        "presence_model": "f(snr)=0.4+0.6/(1+exp(-(snr+8)/6)); avail scaled by f(new)/f(old)",
    }
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--input", required=True, help="source topology JSON")
    ap.add_argument("--sources", required=True, help="JSON list of in-world source indices")
    ap.add_argument("--db", type=float, required=True, help="attenuation in dB")
    ap.add_argument("--output-dir", required=True)
    ap.add_argument("--name", required=True)
    ap.add_argument("--in-world", type=int, default=314)
    args = ap.parse_args(argv)

    topology = json.loads(Path(args.input).read_text())
    sources = json.loads(Path(args.sources).read_text())
    out = attenuate_sources(topology, sources, args.db, args.in_world)
    text = json.dumps(out)
    if any(word in text for word in ('"lat"', '"lon"', "latitude", "longitude")):
        raise SystemExit("output carries latitude/longitude; refusing")
    directory = Path(args.output_dir)
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / f"{len(out['nodes'])}_{args.name}-topology.json"
    target.write_text(json.dumps(out, indent=1) + "\n")
    print(json.dumps({"world": str(target), "nodes": len(out["nodes"]),
                      "links": len(out["links"]), "attenuate": out["observed"]["source_attenuate"]}, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
