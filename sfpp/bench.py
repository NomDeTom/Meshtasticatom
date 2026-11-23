"""The Lyra bench scenarios as simulator scenarios.

T2 catch-up, T6 convergence, T16 writer-missed and T7 churn, on the bench's own shape: three
archives and one stock relay, short links at 2 dBm-equivalent, SHORT_FAST or MEDIUM_SLOW, EU_868.
The definitions are in `lyra-sfpp-test-plan.md` and `sfpp-bench-log.md`.

Run one scenario (this is a campaign, so the scheduler owns it):

    python -m sfpp.bench --scenario T2 --arm chain --preset SHORT_FAST --n 5

The result is JSON on stdout and, with --out, in the file. `catchup_s` is measured from the
follower's return, exactly as the bench measured it; a missing value means the follower never
recovered the whole injected set before the run ended.
"""

import argparse
import json
import random

from . import campaign as C
from . import mesh as M
from . import traffic as T

BENCH_PRESETS = ("SHORT_FAST", "MEDIUM_SLOW")
ARMS = ("chain", "sketch", "detector", "enum", "coded")


def _opts(arm, preset, hours, advert_interval_s, loss=0.0, extra=None):
    args = [
        "--nodes", "4",
        "--topology", "uniform",
        "--area", "120",
        "--min-dist", "10",
        "--no-link-shadowing",
        "--no-hop-spread",
        "--hop-limit", "3",
        "--servers", "3",
        "--place", "every-nth",
        "--place-stride", "1",
        "--protocol", arm,
        "--preset", preset,
        "--region", "EU_868",
        "--tx-power", "2",
        "--hours", str(hours),
        "--advert-interval-s", str(advert_interval_s),
        "--no-charts",
    ]
    if loss:
        args += ["--extra-loss", str(loss)]
    if extra:
        args += list(extra)
    return C.build_parser().parse_args(args)


def _campaign(arm, preset, hours, seed, advert_interval_s, loss=0.0, extra=None):
    return C.Campaign(
        _opts(arm, preset, hours, advert_interval_s, loss=loss, extra=extra), seed
    )


def _inject(c, origin, length=60):
    """Compose one server-originated text and return its message hash."""
    obj = c.generator._make_object(origin, c.mesh.new_packet_id(), length)
    c.generator.objects[obj.message_hash] = obj
    c.generator.text_order.append(obj.message_hash)
    c.mesh.originate(
        origin,
        T.TEXT_MESSAGE_APP,
        length,
        kind="text",
        payload=obj.message_hash,
    )
    return obj.message_hash


def _held(c, server_index, hashes):
    held = c.servers[server_index].held
    return all(h in held for h in hashes)


def _bucket_audit(c):
    """Every archive pair, every bucket at rest: do equal checksums mean equal sets?"""
    keys = sorted(c.servers)
    buckets = set()
    for server in c.servers.values():
        buckets |= server.buckets()
    mismatches = 0
    for i, a in enumerate(keys):
        for b in keys[i + 1 :]:
            for bucket in buckets:
                sa = c.servers[a].summary(c.root_hash, bucket, c.arm_capacity, c.width)
                sb = c.servers[b].summary(c.root_hash, bucket, c.arm_capacity, c.width)
                if sa is None or sb is None:
                    continue
                if sa.checksum == sb.checksum and c.servers[a].members(
                    bucket
                ) != c.servers[b].members(bucket):
                    mismatches += 1
    return mismatches


def _result(c, scenario, arm, preset, **extra):
    report = c.run()
    out = {
        "scenario": scenario,
        "arm": arm,
        "preset": preset,
        "region": "EU_868",
        "nodes": len(c.mesh.nodes),
        "servers": len(c.servers),
        "audit_mismatches": _bucket_audit(c),
        "final_audit_failures": c.final_audit_failures,
        "sfpp": {
            k: getattr(c.counters, k)
            for k in (
                "adverts",
                "advert_bytes",
                "enum_requests",
                "enum_request_bytes",
                "enum_provides",
                "enum_provide_bytes",
                "item_requests",
                "item_request_bytes",
                "provides",
                "provide_bytes",
                "frames_sent",
                "frames_resent",
                "objects_moved",
                "chain_round_trips",
                "paced_frames",
                "paced_wait_ms",
                "coded_frames",
                "coded_bytes",
                "coded_recovered",
                "sketch_requests",
                "sketch_provides",
                "enum_requests",
            )
        },
        "baseline": report.get("baseline"),
    }
    out.update(extra)
    return out


def scenario_t2(arm="chain", preset="SHORT_FAST", n=5, seed=1, hours=2.0, loss=0.0, extra=None):
    """A follower off-air while N texts arrive at the authority, then returns."""
    c = _campaign(
        arm, preset, hours, seed, 300 if arm == "chain" else 60, loss=loss, extra=extra
    )
    c.generator.text_scale = 0.0
    authority = c.authority
    follower = next(i for i in c.servers if i != authority)
    hashes = []
    c.mesh.at(60_000.0, lambda: c.mesh.take_down(follower))
    for k in range(n):
        c.mesh.at(120_000.0 + 30_000.0 * k, lambda: hashes.append(_inject(c, authority)))
    returned = 120_000.0 + 30_000.0 * max(1, n) + 60_000.0
    c.mesh.at(returned, lambda: c.mesh.bring_up(follower))
    state = {"catchup_s": None}

    def poll():
        if state["catchup_s"] is None and hashes and _held(c, follower, hashes):
            state["catchup_s"] = (c.mesh.now - returned) / 1000.0
        c.mesh.at(c.mesh.now + 10_000.0, poll)

    c.mesh.at(returned, poll)
    result = _result(
        c,
        "T2",
        arm,
        preset,
        n=n,
        authority=authority,
        follower=follower,
        returned_s=returned / 1000.0,
    )
    result["catchup_s"] = state["catchup_s"]
    return result


def scenario_t6(arm="chain", preset="SHORT_FAST", n=5, seed=1, extra=None):
    """T2 then the at-rest convergence audit; the audit is the result."""
    result = scenario_t2(
        arm=arm, preset=preset, n=n, seed=seed, hours=2.0, extra=extra
    )
    result["scenario"] = "T6"
    return result


def scenario_t16(arm="chain", preset="SHORT_FAST", k=5, seed=1, hours=1.0, extra=None):
    """The authority off-air while one follower hears K texts; then the authority returns."""
    c = _campaign(
        arm, preset, hours, seed, 300 if arm == "chain" else 60, extra=extra
    )
    c.generator.text_scale = 0.0
    authority = c.authority
    followers = [i for i in c.servers if i != authority]
    sender, listener = followers[0], followers[1]
    hashes = []
    # The bench's writer had a history before it went off-air; a fresh mesh needs a tip for an
    # announce, or a follower has nothing to match and no scratch is ever offered.
    c.mesh.at(30_000.0, lambda: _inject(c, authority))
    c.mesh.at(60_000.0, lambda: c.mesh.take_down(authority))
    for i in range(k):
        c.mesh.at(120_000.0 + 30_000.0 * i, lambda: hashes.append(_inject(c, sender)))
    returned = 120_000.0 + 30_000.0 * max(1, k) + 60_000.0
    c.mesh.at(returned, lambda: c.mesh.bring_up(authority))
    state = {"authority_catchup_s": None, "listener_had": None}

    def poll():
        if state["listener_had"] is None and hashes:
            state["listener_had"] = _held(c, listener, hashes)
        if state["authority_catchup_s"] is None and hashes and _held(c, authority, hashes):
            state["authority_catchup_s"] = (c.mesh.now - returned) / 1000.0
        c.mesh.at(c.mesh.now + 10_000.0, poll)

    c.mesh.at(returned, poll)
    result = _result(
        c,
        "T16",
        arm,
        preset,
        k=k,
        authority=authority,
        sender=sender,
        listener=listener,
    )
    result["listener_had_all"] = state["listener_had"]
    result["authority_catchup_s"] = state["authority_catchup_s"]
    return result


def scenario_t7(arm="chain", preset="SHORT_FAST", seed=1, hours=2.0, extra=None):
    """Two hours of steady text and random follower power cycles, then the audit."""
    c = _campaign(
        arm, preset, hours, seed, 300 if arm == "chain" else 60, extra=extra
    )
    authority = c.authority
    followers = [i for i in c.servers if i != authority]
    rng = random.Random(seed ^ 0x42454E43)  # "BENC"
    hashes = []
    # Steady text, one every two minutes from a rotating archive.
    for minute in range(2, int(hours * 60), 2):
        origin = (authority, *followers)[minute // 2 % (1 + len(followers))]
        c.mesh.at(minute * 60_000.0, lambda o=origin: hashes.append(_inject(c, o)))
    # Random outages of 2-12 minutes, every 10 minutes, on one follower.
    for minute in range(10, int(hours * 60) - 15, 10):
        follower = rng.choice(followers)
        down = minute * 60_000.0
        up = down + rng.uniform(2.0, 12.0) * 60_000.0
        c.mesh.at(down, lambda f=follower: c.mesh.take_down(f))
        c.mesh.at(up, lambda f=follower: c.mesh.bring_up(f))
    result = _result(
        c,
        "T7",
        arm,
        preset,
        authority=authority,
        followers=followers,
    )
    result["injected"] = len(hashes)
    return result


SCENARIOS = {"T2": scenario_t2, "T6": scenario_t6, "T16": scenario_t16, "T7": scenario_t7}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--scenario", required=True, choices=sorted(SCENARIOS))
    ap.add_argument("--arm", default="chain", choices=ARMS)
    ap.add_argument("--preset", default="SHORT_FAST", choices=BENCH_PRESETS)
    ap.add_argument("--n", type=int, default=5, help="T2/T6 texts")
    ap.add_argument("--k", type=int, default=5, help="T16 texts")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--hours", type=float, default=None)
    ap.add_argument("--out")
    ap.add_argument("--short-id-salt", default="none", choices=("none", "per-advert"))
    ap.add_argument("--ground-collision", action="store_true")
    ap.add_argument("--bucket-mode", default="local", choices=("local", "window"))
    ap.add_argument("--window-size", type=int, default=32)
    ap.add_argument("--pacer-budget", default="firmware", choices=("firmware", "d11"))
    args = ap.parse_args(argv)
    extra = []
    if args.short_id_salt != "none":
        extra += ["--short-id-salt", args.short_id_salt]
    if args.ground_collision:
        extra.append("--ground-collision")
    if args.bucket_mode != "local":
        extra += ["--bucket-mode", args.bucket_mode, "--window-size", str(args.window_size)]
    if args.pacer_budget != "firmware":
        extra += ["--pacer-budget", args.pacer_budget]
    kwargs = {}
    if args.hours is not None:
        kwargs["hours"] = args.hours
    if extra:
        kwargs["extra"] = extra
    if args.scenario in ("T2", "T6"):
        kwargs["n"] = args.n
    if args.scenario == "T16":
        kwargs["k"] = args.k
    result = SCENARIOS[args.scenario](
        arm=args.arm, preset=args.preset, seed=args.seed, **kwargs
    )
    text = json.dumps(result, indent=2, sort_keys=True)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as handle:
            handle.write(text)
    print(text)


if __name__ == "__main__":
    main()
