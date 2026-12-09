"""Line 5: keep an outside fallback link only where a hop-0 hearing supports it.

The measured world's fallback links took the highest-SNR copy at a gateway without
checking the hop count, so a relayed copy could set a "direct" link. This builder
keeps a fallback link only when a hop-0 (hop_start == hop_limit) hearing at that
gateway has the same SNR, and marks every outside node with no link left relay_only
so it never originates. Node indices are unchanged, so the committed traffic
profile's per-index rates still apply.

Raw capture paths and node ids are passed in, never written to the world.
"""

import argparse
import json
from pathlib import Path

FIT = (("validation", "2026-12-03"), ("capture", "2026-12-07"), ("capture", "2026-12-08"))


def hop0_pairs(capture, index, observers):
    """(gateway sim index, rounded SNR) for every hop-0 hearing at an observer."""
    real_to_sim = {index[i]: i for i in observers if i in index}
    pairs = set()
    for folder, day in FIT:
        pdir = Path(capture) / folder
        packets = {}
        for line in open(pdir / f"packets-{day}.ndjson"):
            line = line.strip()
            if not line:
                continue
            try:
                q = json.loads(line)
            except Exception:
                continue
            packets[int(q.get("packet_id") or 0)] = int(q.get("from_node_id") or 0)
        for line in open(pdir / f"hearings-{day}.ndjson"):
            line = line.strip()
            if not line:
                continue
            try:
                o = json.loads(line)
            except Exception:
                continue
            if int(o.get("packet_id") or 0) not in packets:
                continue
            for s in o.get("seen") or []:
                if s.get("channel") != "MediumFast":
                    continue
                if s.get("hop_start") is None or s.get("hop_limit") is None:
                    continue
                if int(s["hop_start"]) != int(s["hop_limit"]):
                    continue
                sim = real_to_sim.get(int(s.get("node_id") or -1))
                snr = s.get("rx_snr")
                if sim is None or snr is None:
                    continue
                pairs.add((sim, round(float(snr), 3)))
    return pairs


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", required=True)
    ap.add_argument("--index", required=True)
    ap.add_argument("--capture", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--name", required=True)
    ap.add_argument("--in-world", type=int, default=314)
    args = ap.parse_args(argv)

    top = json.loads(Path(args.base).read_text())
    index = {int(i): int(nid) for i, nid in json.loads(Path(args.index).read_text()).items()}
    observers = {n["index"] for n in top["nodes"]
                 if n.get("observer") or n["role"] in ("ROUTER", "ROUTER_LATE")}
    pairs = hop0_pairs(args.capture, index, observers)
    print(json.dumps({"hop0_observer_hearings": len(pairs), "distinct_gateway_snr": len(pairs)}))

    kept, kept_fallback, dropped = [], 0, 0
    for l in top["links"]:
        if l.get("provenance") != "fallback-hearing":
            kept.append(l)
            continue
        key = (int(l["b"]), round(float(l.get("snr")), 3))
        if key in pairs:
            m = dict(l)
            m["provenance"] = "fallback-hearing-hop0"
            kept.append(m)
            kept_fallback += 1
        else:
            dropped += 1
    top["links"] = kept

    linked = {int(l[k]) for l in kept for k in ("a", "b")}
    relay = 0
    for n in top["nodes"]:
        if n["index"] >= args.in_world:
            n["relay_only"] = n["index"] not in linked
            relay += int(n["relay_only"])
    top["observed"] = dict(top.get("observed") or {})
    top["observed"].update({
        "builder": "outside-hop0", "fallback_kept_hop0": kept_fallback,
        "fallback_dropped": dropped, "outside_relay_only": relay,
    })
    text = json.dumps(top)
    if any(w in text for w in ('"lat"', '"lon"', "latitude", "longitude")):
        raise SystemExit("output carries latitude/longitude; refusing")
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"{len(top['nodes'])}_{args.name}-topology.json"
    path.write_text(json.dumps(top, indent=1) + "\n")
    print(json.dumps({"nodes": len(top["nodes"]), "links": len(top["links"]),
                      "fallback_kept_hop0": kept_fallback, "fallback_dropped": dropped,
                      "outside_relay_only": relay, "path": str(path)}))


if __name__ == "__main__":
    main()
