"""Build a derived world with every link's SNR moved about a pivot.

SNR' = pivot + s * (SNR - pivot). The topology is copied; only the link `snr`
changes, so the derived world inherits the anonymised node set and links.
"""

import argparse
import json
from copy import deepcopy
from pathlib import Path


def stretch_topology(topology, pivot=-12.0, s=1.3):
    """Return a copy of the topology with each link's SNR stretched about the pivot."""
    out = deepcopy(topology)
    for link in out.get("links", []):
        link["snr"] = round(pivot + s * (link["snr"] - pivot), 3)
    return out


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True, help="source topology JSON")
    parser.add_argument("--output-dir", required=True, help="world directory to write")
    parser.add_argument("--pivot", type=float, default=-12.0)
    parser.add_argument("--s", type=float, default=1.3)
    args = parser.parse_args(argv)

    with open(args.input, encoding="utf-8") as handle:
        topology = json.load(handle)
    out = stretch_topology(topology, args.pivot, args.s)
    directory = Path(args.output_dir)
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / "topology.json"
    target.write_text(json.dumps(out, separators=(",", ":")))
    print(
        f"wrote {target} ({len(out.get('links', []))} links, "
        f"pivot {args.pivot}, s {args.s})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
