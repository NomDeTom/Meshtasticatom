"""Line 8 ladder (b): scale the settled replay's proxy/tail packets, in-world unchanged."""
import argparse
import json
from pathlib import Path

FACTORS = (0.0, 0.5, 1.0, 1.5, 2.0, 2.5, 3.0, 4.0)


def scaled(packets, factor):
    if factor <= 0:
        return []
    full = int(factor)
    frac = factor - full
    copies = full + (1 if frac > 0.05 else 0)
    out = []
    for c in range(copies):
        take = packets if (c < full or frac <= 0.05) else packets[:int(round(len(packets) * frac))]
        for p in take:
            q = dict(p)
            q["t"] = round(float(p["t"]) + c * 0.5, 3)
            out.append(q)
    return out


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="sfpp/replays/314_westcoast-v4-1-replay-tail-near.json")
    ap.add_argument("--out-dir", default="sfpp/replays")
    args = ap.parse_args(argv)
    base = json.loads(Path(args.base).read_text())
    in_world = [p for p in base["packets"] if not p.get("proxy") and not p.get("tail")]
    proxi = [p for p in base["packets"] if p.get("proxy") or p.get("tail")]
    outdir = Path(args.out_dir)
    for f in FACTORS:
        data = dict(base)
        data["packets"] = in_world + scaled(proxi, f)
        data["proxy_scale"] = f
        data["tail_packets"] = sum(1 for p in data["packets"] if p.get("tail"))
        data["proxy_packets"] = sum(1 for p in data["packets"] if p.get("proxy") and not p.get("tail"))
        name = f"line8-b{int(round(f * 100)):03d}"
        (outdir / (name + ".json")).write_text(json.dumps(data) + "\n")
        print(name, "in-world", len(in_world), "proxy", data["proxy_packets"], "tail", data["tail_packets"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
