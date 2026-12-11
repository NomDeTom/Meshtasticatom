"""Line 8: the frozen 44-observer world plus line 5's hop-0 outside senders.

The in-world nodes and links come from the frozen world (v4.1 + SNR stretch
s1.3, 44 observers). The outside nodes and their hop-0 links come from the
line-5 hop-0 world; only links touching an outside node are copied, and the same
SNR stretch is applied to them. Outside nodes stay non-observers and relay as
their census role says (relay_only set by line 5).

Two traffic profiles are written: the in-world rates are the line-3 profile's
effective per-node rates (its role spread, computed over the 314 in-world nodes);
the outside rates are the line-5 outside profile's per-node rates, scaled by the
arm's volume (0.5x or 1x). Both are written beside the world.
"""
import argparse
import hashlib
import json
import math
import statistics
from pathlib import Path

PIVOT = -12.0
S = 1.3


def assign_role_spread(roles, spread, class_name):
    """The line-3 per-node rates: the traffic.py rank envelope over the 314 nodes."""
    by_node = {}
    for role, values in spread.items():
        share, p50, p90, mx, mean_all = values
        indices = [i for i, r in enumerate(roles) if r == role]
        for i in indices:
            by_node[i] = 0.0
        n = len(indices)
        if n == 0:
            continue
        senders = min(n, max(1, int(round(share * n)))) if share > 0 else 0
        if senders == 0:
            continue
        r50 = senders // 2
        r90 = max(r50 + 1, min(senders - 2, int(math.ceil(0.9 * senders)) - 1))
        r90 = max(r50, min(r90, senders - 1))

        def rates_for(b):
            rates = [0.0] * senders
            for k in range(r50):
                rates[k] = p50 * (k + 1) / r50
            rates[r50] = p50
            if r90 > r50:
                rates[r90] = p90
                for k in range(r50 + 1, r90):
                    t = (k - r50) / (r90 - r50)
                    rates[k] = p50 + (p90 - p50) * (t ** b)
            for k in range(r90 + 1, senders - 1):
                rates[k] = p90
            rates[senders - 1] = mx
            return rates

        target = mean_all * n / senders
        lo, hi = 0.01, 200.0
        if sum(rates_for(hi)) / senders > target:
            b = hi
        elif sum(rates_for(lo)) / senders < target:
            b = lo
        else:
            for _ in range(60):
                mid = (lo + hi) / 2.0
                if sum(rates_for(mid)) / senders > target:
                    lo = mid
                else:
                    hi = mid
            b = (lo + hi) / 2.0
        assigned = sorted(rates_for(b))
        salt = int.from_bytes(hashlib.blake2b(f"{class_name}:{role}".encode(), digest_size=4).digest(), "little")
        order = sorted(indices, key=lambda i: ((i * 2654435761 + salt) & 0xFFFFFFFF, i))
        for rank, i in enumerate(order[:senders]):
            by_node[i] = assigned[rank]
    return by_node


def build_world(frozen, outside, name, stretch_s=S):
    fz = json.loads(Path(frozen).read_text())
    l5 = json.loads(Path(outside).read_text())
    nodes = list(fz["nodes"])
    outside_nodes = [dict(n) for n in l5["nodes"] if int(n["index"]) >= 314]
    for n in outside_nodes:
        n["observer"] = False
        n["holdout"] = False
    nodes.extend(outside_nodes)
    links = list(fz["links"])
    kept_out = 0
    for link in l5["links"]:
        a, b = int(link["a"]), int(link["b"])
        if a < 314 and b < 314:
            continue
        m = dict(link)
        m["snr"] = round(PIVOT + stretch_s * (m["snr"] - PIVOT), 3)
        links.append(m)
        kept_out += 1
    top = dict(fz)
    top["nodes"] = nodes
    top["links"] = links
    top["node_count"] = len(nodes)
    top["observer_count"] = sum(1 for n in nodes if n.get("observer"))
    top["archive_count"] = sum(1 for n in nodes if n.get("archive"))
    cx = sum(float(n["x"]) for n in nodes) / len(nodes)
    cy = sum(float(n["y"]) for n in nodes) / len(nodes)
    for n in nodes:
        n["x"] = round(float(n["x"]) - cx, 3)
        n["y"] = round(float(n["y"]) - cy, 3)
    top["observed"] = dict(fz.get("observed") or {})
    top["observed"].update({
        "builder": "line8-frozen-plus-hop0-outside",
        "line": "line 8", "frozen_in_world": len(fz["nodes"]),
        "outside_nodes": len(outside_nodes), "outside_links": kept_out,
        "snr_stretch_pivot": PIVOT, "snr_stretch_s": stretch_s, "recentred": True,
        "outside_observers": sum(1 for n in outside_nodes if n.get("observer")),
    })
    return top


def build_profile(line3, outside, top, volume, world=None):
    prof = json.loads(Path(line3).read_text())
    ext = json.loads(Path(outside).read_text())
    roles = [n["role"] for n in top["nodes"][:314]]
    ext_rates = {c["name"]: (c.get("node_rates") or {}) for c in ext["classes"]}
    for cls in prof["classes"]:
        spread = cls.get("role_spread")
        if not spread:
            continue
        by_node = assign_role_spread(roles, spread, cls["name"])
        rates = {str(i): round(by_node.get(i, 0.0), 6) for i in range(314)}
        for key, value in ext_rates.get(cls["name"], {}).items():
            i = int(key)
            if i >= 314:
                rates[str(i)] = round(float(value) * volume, 6)
        cls["node_rates"] = rates
        cls["role_spread"] = {}
    prof["name"] = f"{prof['name']}-line8-{'05' if volume == 0.5 else '10'}"
    prof["source"] = (
        "Line 8: in-world per-node rates are the line-3 profile's role spread over the 314 "
        f"in-world nodes; outside per-node rates are the line-5 outside profile's rates at {volume}x. "
        "Built by sfpp/build_line8_world.py; no raw capture paths or ids."
    )
    prof["world"] = world
    prof["node_count"] = len(top["nodes"])
    prof["node_table"] = _node_table_hash(top["nodes"])
    return prof


def offered(prof, top, indices):
    """Offered per-hour per kind over the given node indices (density 1, no throttle)."""
    out = {}
    roles = [top["nodes"][i]["role"] for i in range(314)]
    for cls in prof["classes"]:
        rates = dict((int(k), v) for k, v in (cls.get("node_rates") or {}).items())
        if cls.get("role_spread"):
            rates = assign_role_spread(roles, cls["role_spread"], cls["name"])
        total = 0.0
        for i in indices:
            if top["nodes"][i].get("relay_only"):
                continue
            if rates:
                total += float(rates.get(i, 0.0))
            else:
                total += float(cls.get("per_hour", 0.0))
        out[cls["name"]] = round(total, 3)
    return out


def ladder_c_profile(line3, top, factor):
    """The line-3 in-world profile scaled by factor on the frozen 314-node world."""
    prof = json.loads(Path(line3).read_text())
    roles = [n["role"] for n in top["nodes"][:314]]
    for cls in prof["classes"]:
        if cls.get("role_spread"):
            cls["role_spread"] = {
                role: [v[0], round(v[1] * factor, 6), round(v[2] * factor, 6),
                       round(v[3] * factor, 6), round(v[4] * factor, 6)]
                for role, v in cls["role_spread"].items()
            }
            cls["node_rates"] = {}
        else:
            cls["per_hour"] = round(float(cls.get("per_hour", 0.0)) * factor, 6)
    prof["name"] = f"{prof['name']}-line8-c{int(round(factor * 10)):02d}"
    prof["source"] = (f"Line 8 ladder (c): the line-3 in-world profile scaled x{factor} on the frozen world; "
                      "built by sfpp/build_line8_world.py; no raw capture paths or ids.")
    return prof


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--frozen", required=True)
    ap.add_argument("--outside-world", required=True)
    ap.add_argument("--line3-profile", required=True)
    ap.add_argument("--outside-profile", required=True)
    ap.add_argument("--out-world", required=True)
    ap.add_argument("--out-profile-1x", required=True)
    ap.add_argument("--out-profile-05", required=True)
    ap.add_argument("--name", required=True)
    ap.add_argument("--stretch-s", type=float, default=S)
    ap.add_argument("--ladder-a-dir")
    ap.add_argument("--ladder-a-volumes", default="0,0.25,0.5,0.75,1.0,1.25,1.5")
    ap.add_argument("--ladder-c-dir")
    ap.add_argument("--ladder-c-factors", default="1,1.5,2,2.5,3")
    args = ap.parse_args(argv)
    top = build_world(args.frozen, args.outside_world, args.name, args.stretch_s)
    Path(args.out_world).mkdir(parents=True, exist_ok=True)
    world_path = Path(args.out_world) / f"{len(top['nodes'])}_{args.name}-topology.json"
    text = json.dumps(top)
    if any(w in text for w in ('"lat"', '"lon"', "latitude", "longitude")):
        raise SystemExit("output carries latitude/longitude; refusing")
    world_path.write_text(json.dumps(top, indent=1) + "\n")
    p1 = build_profile(args.line3_profile, args.outside_profile, top, 1.0, world=args.name)
    p05 = build_profile(args.line3_profile, args.outside_profile, top, 0.5, world=args.name)
    Path(args.out_profile_1x).write_text(json.dumps(p1, indent=1) + "\n")
    Path(args.out_profile_05).write_text(json.dumps(p05, indent=1) + "\n")
    if args.ladder_a_dir:
        outdir = Path(args.ladder_a_dir); outdir.mkdir(parents=True, exist_ok=True)
        prev = None
        out_idx = [n["index"] for n in top["nodes"] if n["index"] >= 314]
        for v in [float(x) for x in args.ladder_a_volumes.split(",")]:
            prof = build_profile(args.line3_profile, args.outside_profile, top, v, world=args.name)
            prof["name"] = f"westcoast-capture-line8-a{int(round(v * 100)):03d}"
            (outdir / (prof["name"] + ".json")).write_text(json.dumps(prof, indent=1) + "\n")
            now = offered(prof, top, out_idx)
            if prev is not None and all(abs(now[k] - prev[k]) < 1e-9 for k in ("position", "telemetry", "nodeinfo")):
                raise SystemExit(f"ladder (a) rates did not move at {v}x: {now}")
            prev = now
    if args.ladder_c_dir:
        outdir = Path(args.ladder_c_dir); outdir.mkdir(parents=True, exist_ok=True)
        prev = None
        in_idx = list(range(314))
        for f in [float(x) for x in args.ladder_c_factors.split(",")]:
            prof = ladder_c_profile(args.line3_profile, top, f)
            (outdir / (prof["name"] + ".json")).write_text(json.dumps(prof, indent=1) + "\n")
            now = offered(prof, top, in_idx)
            if prev is not None and now["position"] <= prev["position"]:
                raise SystemExit(f"ladder (c) in-world position did not rise at {f}x: {prev['position']} -> {now['position']}")
            prev = now
    inw = list(range(314))
    out = [n["index"] for n in top["nodes"] if n["index"] >= 314]
    print(json.dumps({
        "nodes": len(top["nodes"]), "links": len(top["links"]),
        "observers": top["observer_count"], "outside_nodes": len(out),
        "outside_links": top["observed"]["outside_links"],
        "outside_relay_only": sum(1 for n in top["nodes"] if n["index"] >= 314 and n.get("relay_only")),
        "world": str(world_path),
        "line3_in_world": offered(json.loads(Path(args.line3_profile).read_text()), top, inw),
        "line8_in_world": offered(p1, top, inw),
        "outside_1x": offered(p1, top, out),
        "outside_05": offered(p05, top, out),
    }, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
