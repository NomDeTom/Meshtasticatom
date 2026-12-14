"""Add synthetic emitters to a v4-2 replay so under-heard gateways reach their real volume.

A gateway in deficit (real all-sender packets/hour minus the base arm's sim packets/hour)
gets synthetic rows originated by the in-world node with the strongest inbound link to it.
Each row carries `synthetic: true`: volume and busyness count it, the reach histogram drops
it. The class and length come from the gateway's real samples when a profile is supplied and
from the replay's own in-world rows otherwise; the entry hop limit follows the same rule.

    python -m sfpp.build_synthetic_proxies --world WORLD/topology.json \
        --base-replay sfpp/replays/v4-2-pooled-0006.json \
        --real sfpp-reports/v4-2/references.json --sim RUN/main__s07.json \
        --injection 1.0 --tail-scale 0.75 --out sfpp/replays/v4-2-synth.json
"""

import argparse
import json
import random
from pathlib import Path

HOURS = 6.0
SYNTHETIC = "synthetic"


def load_document(path):
    return json.loads(Path(path).read_text())


def rates_from_reference(document):
    """Per-gateway packets per hour from a references document's all-uplinks volume."""
    volume = document.get("volume") or {}
    pooled = volume.get("pooled") or {}
    per_hour = pooled.get("per_hour") or volume.get("per_hour")
    if not per_hour:
        raise ValueError("the reference carries no pooled all-uplinks per-gateway per_hour")
    return {int(key): float(value) for key, value in per_hour.items()}


def rates_from_run(document, hours=HOURS):
    """Per-gateway packets per hour from a run document's observer_packets rows."""
    rows = document.get("observer_packets")
    if rows is None:
        raise ValueError("the run document carries no observer_packets")
    counts = {}
    for row in rows:
        for gateway in row.get("observers") or ():
            gateway = int(gateway)
            counts[gateway] = counts.get(gateway, 0) + 1
    return {gateway: count / float(hours) for gateway, count in counts.items()}


def rates_from_mapping(document):
    if not isinstance(document, dict) or "observer_packets" in document:
        raise ValueError("not a per-gateway rate mapping")
    return {int(key): float(value) for key, value in document.items()}


def load_rates(path, hours=HOURS):
    """A per-gateway per-hour map from whichever of the three forms the file takes."""
    document = load_document(path)
    for reader in (rates_from_reference, lambda d: rates_from_run(d, hours),
                   rates_from_mapping):
        try:
            return reader(document)
        except (KeyError, TypeError, ValueError):
            continue
    raise ValueError(f"{path} is not a reference, a run document or a rate mapping")


def strongest_inbound(world, gateway):
    """The in-world node whose link into this gateway is strongest (avail_base, then SNR)."""
    best = None
    for link in world.get("links") or ():
        a, b = int(link["a"]), int(link["b"])
        if b != gateway or a == gateway:
            continue
        value = link.get("avail_base")
        if value is None:
            value = link.get("avail", 0.0)
        key = (float(value), float(link.get("snr", -99.0)))
        if best is None or key > best[0]:
            best = (key, a)
    return None if best is None else best[1]


def replay_mix(replay):
    """The replay's own in-world rows as (portnum, length, hop_limit) samples."""
    samples = []
    for packet in replay.get("packets") or ():
        if packet.get("proxy") or packet.get("tail") or packet.get(SYNTHETIC):
            continue
        if packet.get("portnum") is None or packet.get("length") is None:
            continue
        samples.append((int(packet["portnum"]), int(packet["length"]),
                        int(packet.get("hop_limit", 0))))
    if not samples:
        raise ValueError("the replay has no in-world rows to take a class mix from")
    return samples


def load_gateway_mix(path):
    """Per-gateway real samples: {"gateways": {"<index>": [[portnum, length, hop_limit], ...]}}."""
    document = load_document(path)
    return {
        int(key): [tuple(int(value) for value in row) for row in rows]
        for key, rows in (document.get("gateways") or {}).items()
    }


def deficit_rows(real, sim, injection, window_hours=HOURS):
    """Packets to add per gateway: the positive real-minus-sim rate over the window."""
    if injection < 0.0:
        raise ValueError("injection must be non-negative")
    rows = {}
    for gateway, real_rate in real.items():
        missing = float(real_rate) - float(sim.get(gateway, 0.0))
        if missing <= 0.0:
            continue
        count = int(round(missing * float(injection) * window_hours))
        if count > 0:
            rows[gateway] = count
    return rows


def synthetic_packets(world, rows, replay, rng, gateway_mix=None, window_hours=HOURS):
    """The synthetic rows, spread uniformly over the replay window."""
    fallback = replay_mix(replay)
    start = float((replay.get("window") or [0.0, window_hours * 3600.0])[0])
    span = float(window_hours) * 3600.0
    packets = []
    for gateway in sorted(rows):
        emitter = strongest_inbound(world, gateway)
        if emitter is None:
            continue
        samples = (gateway_mix or {}).get(gateway) or fallback
        for _ in range(rows[gateway]):
            portnum, length, hop_limit = samples[rng.randrange(len(samples))]
            packets.append({
                "t": round(start + rng.random() * span, 3),
                "src": int(emitter),
                "portnum": int(portnum),
                "length": int(length),
                "hop_limit": int(hop_limit),
                "synthetic": True,
            })
    packets.sort(key=lambda packet: (packet["t"], packet["src"]))
    return packets


def scale_outside(replay, tail_scale, rng):
    """Keep every in-world row, sample down the proxy and tail rows by the scale."""
    if not 0.0 <= tail_scale <= 1.0:
        raise ValueError("tail scale must be between 0 and 1")
    inside = []
    outside = []
    for packet in replay.get("packets") or ():
        if packet.get("proxy") or packet.get("tail"):
            outside.append(packet)
        else:
            inside.append(packet)
    rng.shuffle(outside)
    keep = int(round(len(outside) * tail_scale))
    return inside + outside[:keep]


def build(world, replay, real, sim, injection, tail_scale, seed=0,
          gateway_mix=None, window_hours=HOURS):
    """One replay variant: scaled outside rows plus the synthetic deficit rows."""
    rng = random.Random(seed)
    rows = deficit_rows(real, sim, injection, window_hours)
    kept = scale_outside(replay, tail_scale, rng)
    synthetic = synthetic_packets(world, rows, replay, rng, gateway_mix, window_hours)
    out = json.loads(json.dumps(replay))
    out["packets"] = sorted(kept + synthetic, key=lambda packet: packet["t"])
    out[SYNTHETIC] = {
        "injection": float(injection),
        "tail_scale": float(tail_scale),
        "seed": seed,
        "rows": len(synthetic),
        "per_gateway": {str(gateway): count for gateway, count in sorted(rows.items())},
        "mix": "gateway-profile" if gateway_mix else "replay-in-world",
    }
    return out


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--world", required=True, help="v4-2 world topology JSON")
    parser.add_argument("--base-replay", required=True, help="the measured replay to scale")
    parser.add_argument("--real", required=True,
                        help="all-uplinks reference, run document or per-gateway rate map")
    parser.add_argument("--sim", required=True,
                        help="base-arm run document or per-gateway rate map")
    parser.add_argument("--gateway-profile", default=None,
                        help="optional per-gateway real class/length/hop samples")
    parser.add_argument("--injection", type=float, required=True)
    parser.add_argument("--tail-scale", type=float, required=True)
    parser.add_argument("--hours", type=float, default=HOURS)
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--out", required=True)
    args = parser.parse_args(argv)
    world = load_document(args.world)
    replay = load_document(args.base_replay)
    mix = load_gateway_mix(args.gateway_profile) if args.gateway_profile else None
    out = build(
        world, replay,
        load_rates(args.real, args.hours), load_rates(args.sim, args.hours),
        args.injection, args.tail_scale, seed=args.seed, gateway_mix=mix,
        window_hours=args.hours)
    target = Path(args.out)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(out, separators=(",", ":")))
    print(f"wrote {target} ({len(out['packets'])} rows, {out[SYNTHETIC]['rows']} synthetic)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
