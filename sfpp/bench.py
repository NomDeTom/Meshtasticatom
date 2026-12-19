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
import copy
import json
import os
import random
import subprocess
import sys
from pathlib import Path

from . import campaign as C
from . import mesh as M
from . import replay_schedule as RS
from . import scorecard as SC
from . import stamp as ST
from . import traffic as T
from .version import SIM_VERSION

_GIT = None
# Where to write every node's first-held times, set by --first-held-out. Output only.
_FIRST_HELD_OUT = None
# The stamp this process started with, set by main(); None for a scenario called directly.
_STAMP_START = None


def _git_state():
    """The commit and dirty flag this process is actually running from."""
    global _GIT
    if _GIT is None:
        root = str(Path(__file__).resolve().parents[1])
        try:
            commit = subprocess.run(
                ["git", "-C", root, "rev-parse", "HEAD"],
                capture_output=True, text=True, check=True,
            ).stdout.strip()
            dirty = bool(
                subprocess.run(
                    ["git", "-C", root, "status", "--porcelain"],
                    capture_output=True, text=True, check=True,
                ).stdout.strip()
            )
        except Exception:
            commit, dirty = "unknown", True
        _GIT = (commit, dirty)
    return _GIT

BENCH_PRESETS = ("SHORT_FAST", "SHORT_SLOW", "MEDIUM_FAST", "MEDIUM_SLOW", "LONG_FAST", "BW250_SF12", "NARROW_SLOW")
ARMS = ("chain", "sketch", "detector", "enum", "coded")


def _opts(
    arm,
    preset,
    hours,
    advert_interval_s,
    loss=0.0,
    extra=None,
    behind=0,
    cadence="bench",
    calibration=False,
    region="EU_868",
    topology_file=None,
):
    if topology_file:
        # The place decides the node count, geometry and archives; the bench's own shape does not.
        # Bench fixtures may deliberately put archives in more than one component, so keep their
        # population unfiltered. A campaign run is the place where central-body filtering applies.
        geometry = ["--topology-file", str(topology_file), "--topology-inclusion", "all"]
    elif calibration:
        geometry = [
            "--nodes", "3",
            "--servers", "3",
            "--area", "12",
            "--min-dist", "2",
        ]
    else:
        geometry = [
            "--nodes", str(max(13, 13 + int(behind))),
            "--servers", "3",
            "--area", "120",
            "--min-dist", "10",
        ]
    shape = (
        []
        if topology_file
        else [
            "--topology", "uniform",
            "--place", "every-nth",
            "--place-stride", "1",
        ]
    )
    args = geometry + shape + [
        "--no-link-shadowing",
        "--no-hop-spread",
        "--hop-limit", "3",
        "--protocol", arm,
        "--preset", preset,
        "--region", region,
        "--tx-power", "2",
        "--hours", str(hours),
        "--advert-interval-s", str(advert_interval_s),
        "--no-charts",
    ]
    if calibration:
        # The bench's EnumDrainMs/one minute: one served frame per 2 s, adverts every minute.
        # chain's own announce cadence is five minutes.
        args += [
            "--pacer-interval-s", "2",
            "--advert-interval-s", "300" if arm == "chain" else "60",
            "--bucket-slots", "10",
        ]
        if arm == "chain":
            args += ["--chain-link-bytes", "46"]
    if cadence == "production" and arm != "chain":
        args += ["--advert-interval-s", "3600"]
    if loss:
        args += ["--extra-loss", str(loss)]
    extra = list(extra or [])
    if not any(flag == "--length-defaults" or flag.startswith("--length-defaults=")
               for flag in extra):
        extra += ["--length-defaults", "legacy"]
    if not any(
        str(flag) == "--traffic-profile" or str(flag).startswith("--traffic-profile=")
        for flag in extra
    ):
        # A bench world is generated or a small fixture; the checked-in capture profile is keyed
        # to its own world and must not be applied here. Callers name a profile explicitly when
        # they need one.
        extra += ["--traffic-profile", "neutral"]
    if extra:
        args += extra
    return C.build_parser().parse_args(args)



def _campaign(
    arm, preset, hours, seed, advert_interval_s, loss=0.0, extra=None, behind=0,
    cadence="bench", calibration=False, region="EU_868", topology_file=None,
):
    return C.Campaign(
        _opts(
            arm, preset, hours, advert_interval_s, loss=loss, extra=extra,
            behind=behind, cadence=cadence, calibration=calibration, region=region,
            topology_file=topology_file,
        ),
        seed,
    )


def _preload(c, buckets):
    """Seed every archive with the same populated store, so rotation sees a real bucket count.

    `--preload-drop` gives each archive a different, holed warm start. A hole is only made where
    another archive reachable from it keeps the object: each object has a keeper archive in its
    archive component, no archive drops an object it is the keeper of, and an archive that cannot
    reach the keeper keeps the object too. Every dropped object is therefore repairable by
    construction, and an archive with no reachable peer drops nothing.
    """
    if not buckets:
        return
    from .sketchindex import BUCKET_OBJECTS

    objects = []
    for _ in range(int(buckets) * BUCKET_OBJECTS):
        obj = c.generator._make_object(0, c.mesh.new_packet_id(), 60)
        c.generator.objects[obj.message_hash] = obj
        c.generator.text_order.append(obj.message_hash)
        objects.append(obj)
    c.preload_hashes.update(obj.message_hash for obj in objects)
    mode = getattr(c.opts, "bucket_mode", "local")
    time_ms = float(getattr(c.opts, "time_bucket_s", 3600.0)) * 1000.0
    if mode == "time":
        # Spread the preload over eight windows ending at the run start, so a time-mode run does
        # not begin with one 256-object bucket 0.
        span = time_ms * 8.0
        for index, obj in enumerate(objects):
            obj.rx_time = int((index + 1) * span / max(1, len(objects)))
    if getattr(c.opts, "object_time", "rx") == "stamped":
        for obj in objects:
            obj.stamp_ms = obj.rx_time
    drop = min(1.0, max(0.0, float(getattr(c.opts, "preload_drop", 0.0))))
    c.preload_dropped = {}
    c.preload_initial_held = {}
    c.preload_repairable = {}
    if drop and c.chain is not None:
        raise SystemExit("--preload-drop is not supported for the chain arm")
    servers = sorted(c.servers)
    reach = {index: set(c.mesh.hops_from([index])) for index in servers}
    # An object's keeper is chosen by rotation inside the archive's undirected component, so the
    # holes spread over every archive rather than leaving one archive to keep the whole history.
    parent = {index: index for index in servers}

    def find(index):
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    for position, a in enumerate(servers):
        for b in servers[position + 1:]:
            if b in reach[a] or a in reach[b]:
                ra, rb = find(a), find(b)
                if ra != rb:
                    parent[rb] = ra
    component = {}
    for index in servers:
        component.setdefault(find(index), []).append(index)
    keeper_of = []
    for index in range(len(objects)):
        # Every archive group rotates through its members; the archive must be able to reach its
        # own keeper, which the per-archive allowed set below checks.
        keeper_by_group = {
            root: members[index % len(members)]
            for root, members in component.items()
        }
        keeper_of.append(keeper_by_group)

    def keeper_for(index, archive):
        return keeper_of[index][find(archive)]

    for server in c.servers.values():
        for index, obj in enumerate(objects):
            counter = index + 1
            if mode == "content":
                bucket = C.content_bucket(obj.message_hash)
            elif mode == "time":
                bucket = int(obj.rx_time // time_ms)
            elif mode == "window":
                bucket = 0
            else:
                bucket = C.bucket_of(counter)
            server.store.insert(obj, counter)
            server.held[obj.message_hash] = counter
            server.bucket[obj.message_hash] = bucket
            server.insert_order.append(obj.message_hash)
        if drop:
            # The keeper keeps the object, and an archive that cannot reach the keeper keeps it
            # too, so every hole has a reachable peer holding what is missing.
            allowed = [
                index
                for index in range(len(objects))
                if keeper_for(index, server.index) != server.index
                and keeper_for(index, server.index) in reach[server.index]
            ]
            count = min(len(allowed), round(drop * len(objects)))
            # Its own stream, so a damaged start never moves another decision's draws - TRAPS 12.
            pick = random.Random(int(c.seed) ^ 0x44414D47 ^ (server.index << 16))  # "DAMG"
            for index in sorted(pick.sample(allowed, count)):
                message_hash = objects[index].message_hash
                server.store.delete(message_hash)
                server.held.pop(message_hash, None)
                server.bucket.pop(message_hash, None)
                if message_hash in server.insert_order:
                    server.insert_order.remove(message_hash)
            c.preload_dropped[server.index] = count
        c.preload_initial_held[server.index] = set(server.held)
        server.next_counter = len(objects)
        server.write_count = len(server.held)
        server.sid_cache.clear()
        if c.chain is not None and server.index in c.chain.servers:
            chain_server = c.chain.servers[server.index]
            chain_server.held = dict(server.held)
            previous = None
            for obj in objects:
                chain_server.parent[obj.message_hash] = previous
                previous = obj.message_hash
            chain_server.tip = previous
            chain_server.counter = len(objects)
    # The set each archive could recover: everything it initially holds plus everything initially
    # held by an archive it can reach. Fixed at the start, so later repair cannot move it.
    for index in servers:
        sources = [index] + [b for b in servers if b != index and b in reach[index]]
        repairable = set()
        for b in sources:
            repairable |= c.preload_initial_held.get(b, set())
        c.preload_repairable[index] = repairable


def _preload_joiner(c, server, join_ms, old_h, past_h, count, edge_h=0.0):
    """Give a late-joining archive its own off-air packets, in and past its window."""
    join_ms = float(join_ms)
    in_count = max(1, int(count) // 2)
    objects = []
    if float(edge_h or 0.0) > 0.0:
        # A young in-window band, a dense band just inside the edge and a dense band just
        # outside it, so per-object age error has packets to push across in both directions.
        window_ms = float(getattr(server, "window_ms", 0.0) or 0.0)
        edge_ms = float(edge_h) * 3600_000.0
        margin = c.window_margin_ms
        edge_lo = max(margin, window_ms - edge_ms)
        edge_hi = max(edge_lo, window_ms - margin)
        young_hi = max(margin, window_ms - edge_ms)
        outside_hi = window_ms + edge_ms
        young_count = max(1, int(count) // 3)
        edge_in_count = max(1, int(count) // 3)
        edge_out_count = max(1, int(count) - young_count - edge_in_count)
        for k in range(int(count)):
            if k < young_count:
                age = margin + (young_hi - margin) * (k + 1) / (young_count + 1)
                band = "in"
            elif k < young_count + edge_in_count:
                pos = k - young_count
                age = edge_lo + (edge_hi - edge_lo) * (pos + 1) / (edge_in_count + 1)
                band = "in"
            else:
                pos = k - young_count - edge_in_count
                age = window_ms + (outside_hi - window_ms) * (
                    pos + 1
                ) / (edge_out_count + 1)
                band = "past"
            when = join_ms - age
            obj = c.generator._make_object(server.index, c.mesh.new_packet_id(), 60)
            obj.rx_time = int(when)
            obj.stamp_ms = int(when)
            c.generator.objects[obj.message_hash] = obj
            c.generator.text_order.append(obj.message_hash)
            objects.append((obj, band))
    else:
        in_start = join_ms - float(old_h) * 3600_000.0
        in_end = join_ms - c.window_margin_ms
        past_start = in_start - float(past_h) * 3600_000.0
        for k in range(int(count)):
            if k < in_count:
                when = in_start + (in_end - in_start) * (k + 1) / (in_count + 1)
                band = "in"
            else:
                span = past_start + (in_start - past_start) * (k - in_count + 1) / (
                    int(count) - in_count + 1
                )
                when = span
                band = "past"
            obj = c.generator._make_object(server.index, c.mesh.new_packet_id(), 60)
            obj.rx_time = int(when)
            obj.stamp_ms = int(when)
            c.generator.objects[obj.message_hash] = obj
            c.generator.text_order.append(obj.message_hash)
            objects.append((obj, band))
    for index, (obj, _band) in enumerate(objects, start=1):
        server.store.insert(obj, index)
        c._note_held(server.index, obj.message_hash, "own", when=float(obj.rx_time))
        server.held[obj.message_hash] = index
        server.bucket[obj.message_hash] = C.bucket_of(index)
        server.insert_order.append(obj.message_hash)
        server.note_direct(obj.message_hash, obj.rx_time, C.bucket_of(index))
    server.next_counter = len(objects)
    server.write_count = len(objects)
    server.sid_cache.clear()
    if c.chain is not None and server.index in c.chain.servers:
        chain_server = c.chain.servers[server.index]
        chain_server.held = dict(server.held)
    return {
        "in": [obj.message_hash for obj, band in objects if band == "in"],
        "past": [obj.message_hash for obj, band in objects if band == "past"],
    }


def _inject(c, origin, length=None):
    """Compose one server-originated text and return its message hash.

    `length` defaults to the campaign's text source: the replay corpus when one is set, else the
    60-byte injection every existing arm uses.
    """
    if length is None:
        length = c.next_text_length()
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


def _world_component(path):
    """The replay target space of a topology file, or None without one."""
    if not path:
        return None
    try:
        return RS.load_world(path)
    except (OSError, ValueError, KeyError):
        return None


def _replay_text(c, row):
    """Compose one replayed text at its mapped sender; return its hash, or None if it never left."""
    destination = T.BROADCAST if int(row["dst_index"]) < 0 else int(row["dst_index"])
    obj = c.generator._make_object(
        int(row["src_index"]),
        c.mesh.new_packet_id(),
        int(row["payload_len"]),
        destination=destination,
    )
    c.generator.objects[obj.message_hash] = obj
    c.generator.text_order.append(obj.message_hash)
    packet = c.mesh.originate(
        int(row["src_index"]),
        T.TEXT_MESSAGE_APP,
        int(row["payload_len"]),
        kind="text",
        payload=obj.message_hash,
        destination=destination,
        length_source=row.get("length_source"),
    )
    if packet is None:
        # An away sender composes nothing, so this text does not exist in the run.
        c.generator.objects.pop(obj.message_hash, None)
        c.generator.text_order.remove(obj.message_hash)
        return None
    return obj.message_hash


def _away_window(value):
    if value is None:
        return None
    parts = str(value).split(",")
    if len(parts) != 2:
        raise ValueError("--away-h wants <start>,<end> in hours")
    start, end = float(parts[0]), float(parts[1])
    if end <= start:
        raise ValueError("--away-h needs the end after the start")
    return start, end


def _archive_channels(c):
    """Per archive: channel utilisation and how much of the run's text it heard live."""
    total = len(c.generator.text_order)
    util = getattr(c, "_util_samples", [])
    tx_util = getattr(c, "_tx_util_samples", [])
    out = {}
    for index, server in sorted(c.servers.items()):
        samples = util[index] if index < len(util) else []
        tx_samples = tx_util[index] if index < len(tx_util) else []
        live = len(c.live_text.get(index, ()))
        held = len(server.held)
        out[str(index)] = {
            "channel_util_percent": (
                round(sum(samples) / len(samples), 3) if samples else None
            ),
            "air_util_tx_percent": (
                round(sum(tx_samples) / len(tx_samples), 3) if tx_samples else None
            ),
            "live_texts": live,
            "held_texts": held,
            "live_text_share": round(live / total, 4) if total else None,
            "held_share": round(held / total, 4) if total else None,
        }
    return out


def _held(c, node_index, hashes):
    held = (
        c.servers[node_index].held
        if node_index in c.servers
        else c.heard_text[node_index]
    )
    return all(h in held for h in hashes)


def _role_args(extra, roles):
    """A baseline replay needs the on run's archives and authority, not a fresh placement."""
    args = list(extra or [])
    if roles and "--baseline" in args:
        archives = roles.get("archives") or []
        if archives:
            args += ["--role-archives", ",".join(str(i) for i in archives)]
            authority = roles.get("authority", roles.get("writer"))
            if authority is not None:
                args += ["--role-authority", str(authority)]
    return args


def _m13_percentiles(times):
    values = sorted(times)
    if not values:
        return None, None
    pick = lambda q: round(values[min(len(values) - 1, int(q * (len(values) - 1)))], 1)
    return pick(0.50), pick(0.90)


def _roles(c):
    """Online archives and an online authority; an absent archive is neither the writer nor a follower."""
    all_servers = sorted(c.servers) or [0, 1, 2]
    servers = [i for i in all_servers if i not in c.absent_servers] or all_servers
    authority = c.authority if c.authority in servers else servers[0]
    followers = [i for i in servers if i != authority]
    return authority, servers, followers


def _node_text(c, node_index):
    server = c.servers.get(node_index)
    return server.held if server is not None else c.heard_text[node_index]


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
                if sa.checksum == sb.checksum and c._members_for_audit(
                    c.servers[a], bucket
                ) != c._members_for_audit(c.servers[b], bucket):
                    mismatches += 1
    return mismatches


def _bucket_convergence(c):
    keys = sorted(i for i in c.servers if i not in c.absent_servers)
    buckets = set()
    for i in keys:
        buckets |= c.servers[i].buckets()
    pairs = 0
    agree = 0
    for pos, a in enumerate(keys):
        for b in keys[pos + 1 :]:
            for bucket in buckets:
                ma = c.servers[a].members(bucket)
                mb = c.servers[b].members(bucket)
                if not ma and not mb:
                    continue
                pairs += 1
                sa = c.servers[a].summary(c.root_hash, bucket, c.arm_capacity, c.width)
                sb = c.servers[b].summary(c.root_hash, bucket, c.arm_capacity, c.width)
                ca = sa.count if sa is not None else 0
                cb = sb.count if sb is not None else 0
                xa = sa.checksum if sa is not None else 0
                xb = sb.checksum if sb is not None else 0
                if ca == cb and xa == xb and ma == mb:
                    agree += 1
    return {
        "bucket_pairs": pairs,
        "bucket_summary_agree": agree,
        "bucket_summary_agree_share": round(agree / pairs, 4) if pairs else None,
    }


def _bucket_fill(c):
    mode = getattr(c.opts, "bucket_mode", "local")
    keys = sorted(i for i in c.servers if i not in c.absent_servers)
    rows = []
    for i in keys:
        server = c.servers[i]
        sizes = [len(server.members(bucket)) for bucket in server.buckets()]
        own = sorted(server.buckets())
        if mode == "content":
            slots = 256
        elif mode == "time":
            slots = max(own) - min(own) + 1 if own else 0
        else:
            slots = max(own) + 1 if own else 0
        objects = sum(sizes)
        largest = max(sizes) if sizes else 0
        rows.append(
            {
                "server": i,
                "occupied": len(sizes),
                "slots": slots,
                "objects": objects,
                "largest": largest,
                "empty_share": round(1.0 - len(sizes) / slots, 4) if slots else None,
                "largest_share": round(largest / objects, 4) if objects else None,
                "closed": len(server.sealed),
            }
        )
    return {"mode": mode, "archives": rows}


def _window_metrics(c):
    if not getattr(c, "window_ms", 0):
        return None
    from .sketchindex import checksum_contribution

    keys = sorted(i for i in c.servers if i not in c.absent_servers)
    now = c.mesh.now
    start = now - c.window_ms
    end = now - c.window_margin_ms

    def at(server, message_hash):
        return c._object_time_ms(server, message_hash)

    def inside(server, message_hash):
        when = at(server, message_hash)
        return start <= when <= end

    sets = {
        i: {h for h in c.servers[i].held if inside(c.servers[i], h)}
        for i in keys
    }
    window_pairs = 0
    window_agree = 0
    bucket_pairs = 0
    bucket_agree = 0
    holes = {"0-6": 0, "6-12": 0, "12-24": 0, ">24": 0}
    lost = 0
    for pos, a in enumerate(keys):
        for b in keys[pos + 1 :]:
            window_pairs += 1
            ca = len(sets[a])
            cb = len(sets[b])
            xa = 0
            for h in sets[a]:
                xa ^= checksum_contribution(h)
            xb = 0
            for h in sets[b]:
                xb ^= checksum_contribution(h)
            if ca == cb and xa == xb and sets[a] == sets[b]:
                window_agree += 1
            buckets = c.servers[a].buckets() | c.servers[b].buckets()
            for bucket in buckets:
                wa = {h for h in c.servers[a].members(bucket) if inside(c.servers[a], h)}
                wb = {h for h in c.servers[b].members(bucket) if inside(c.servers[b], h)}
                if not wa and not wb:
                    continue
                bucket_pairs += 1
                xa = 0
                for h in wa:
                    xa ^= checksum_contribution(h)
                xb = 0
                for h in wb:
                    xb ^= checksum_contribution(h)
                if wa == wb and xa == xb:
                    bucket_agree += 1
            for holder, other in ((a, b), (b, a)):
                for h in sets[holder] - sets[other]:
                    age = now - at(c.servers[holder], h)
                    if age <= 6 * 3600_000:
                        holes["0-6"] += 1
                    elif age <= 12 * 3600_000:
                        holes["6-12"] += 1
                    elif age <= 24 * 3600_000:
                        holes["12-24"] += 1
                    else:
                        holes[">24"] += 1
            for holder, other in ((a, b), (b, a)):
                for h in c.servers[holder].held:
                    if h in c.servers[other].held:
                        continue
                    if now - at(c.servers[holder], h) > c.window_ms:
                        lost += 1
    outside = {
        str(i): sum(1 for h in c.servers[i].held if not inside(c.servers[i], h))
        for i in keys
    }
    return {
        "window_hours": c.window_ms / 3600_000.0,
        "margin_s": c.window_margin_ms / 1000.0,
        "window_agree_share": round(window_agree / window_pairs, 4) if window_pairs else None,
        "bucket_summary_agree_share_w": round(bucket_agree / bucket_pairs, 4)
        if bucket_pairs
        else None,
        "holes_by_age": holes,
        "holes_accepted_lost": lost,
        "objects_outside_w": outside,
    }


def _frame_size_distribution(c):
    bins = {"0-32": 0, "33-64": 0, "65-128": 0, "129-168": 0, "169-233": 0}
    for size in getattr(c, "frame_sizes", []):
        if size <= 32:
            bins["0-32"] += 1
        elif size <= 64:
            bins["33-64"] += 1
        elif size <= 128:
            bins["65-128"] += 1
        elif size <= 168:
            bins["129-168"] += 1
        else:
            bins["169-233"] += 1
    return bins


def _advert_capacity_distribution(c):
    bins = {"4-8": 0, "9-16": 0, "17-32": 0, "33-48": 0}
    for capacity in getattr(c, "advert_capacities", []):
        if capacity <= 8:
            bins["4-8"] += 1
        elif capacity <= 16:
            bins["9-16"] += 1
        elif capacity <= 32:
            bins["17-32"] += 1
        else:
            bins["33-48"] += 1
    return bins


def _file_identity(path):
    """A result names an input file by content, not only by path: size and a prefix of its sha256."""
    import hashlib

    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return {
        "path": str(path),
        "bytes": os.path.getsize(path),
        "sha256": digest.hexdigest()[:16],
    }


def _result(c, scenario, arm, preset, phase_names=None, **extra):
    try:
        report = c.run()
    finally:
        c.close()
    out = {
        "scenario": scenario,
        "arm": arm,
        "preset": preset,
        "seed": c.seed,
        "hours": getattr(c.opts, "hours", None),
        "region": c.region,
        "nodes": len(c.mesh.nodes),
        "servers": len(c.servers),
        # The world this cell stood on and whether SF++ ran at all, so a bench JSON can be
        # compared with another without reading its opts.
        "world": c.world_identity(),
        "sfpp_enabled": c.arm != "none" and not getattr(c.opts, "baseline", False),
        "audit_mismatches": _bucket_audit(c),
        "final_audit_failures": c.final_audit_failures,
        "sfpp": {
            k: getattr(c.counters, k, 0)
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
                "item_retries",
                "enum_retries",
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
                "retention_evicted",
                "stamp_refiles",
                "sketch_decode_ok",
                "sketch_decode_fail",
                "chase_requests_0_6",
                "chase_requests_6_12",
                "chase_requests_12_24",
                "chase_requests_gt24",
                "chase_bytes_0_6",
                "chase_bytes_6_12",
                "chase_bytes_12_24",
                "chase_bytes_gt24",
                "window_summary_mismatches",
                "window_digest_requests",
                "window_digest_replies",
                "window_digest_bytes",
                "window_digest_request_bytes",
                "window_digest_buckets",
                "requests_past_own_window",
                "serves_refused_own_window",
                "serves_refused_requester_scope",
                "serve_refused_missing",
                "accepts_past_own_window",
                "resurrections",
                "resurrection_suppressed",
                "tomb_suppressed_requests",
                "tombstones_expired",
                "tombstones_held",
                "chase_unserved",
                "wage_no_overlap",
                "wage_scope_requests",
                "advert_bytes_d22",
                "serve_once_skipped",
                "serve_once_broadcasts",
                "frame_filing_refused",
                "request_adverts",
                "request_advert_serves",
                "request_advert_fallbacks",
                "request_advert_frames",
                "reply_seq_frames",
                "reply_seq_gap_reasks",
                "reply_seq_early_finishes",
                "reply_seq_not_held",
                "reply_seq_skipped",
                "resend_missing_only",
                "overheard_recheck",
                "queue_busy_advert",
                "relay_dedupe_dropped",
                "hop_by_reach_frames",
                "reply_hop_limited_frames",
                "broadcast_item_frames",
                "serve_peer_capped",
                "range_listings_sent",
                "range_listing_replies",
                "range_listing_frames",
                "range_listing_holes",
                "doomed_decode_skips",
            )
        },
        "coordination": c.coordination,
        "baseline": bool(getattr(c.opts, "baseline", False)),
        "provide_transport": getattr(c.opts, "provide_transport", "dm"),
        "overhear_fraction": float(getattr(c.opts, "overhear_fraction", 1.0)),
        "bucket_mode": c.opts.bucket_mode,
        "advert_rotation": getattr(c.opts, "advert_rotation", "round-robin"),
        "bucket_slots": getattr(c.opts, "bucket_slots", 0),
        "chain_scratch": getattr(c.opts, "chain_scratch", "on"),
        "chain_link_bytes": getattr(c.opts, "chain_link_bytes", 0),
        "extra_loss": getattr(c.opts, "extra_loss", 0.0),
        "snr_jitter": bool(getattr(c.mesh, "snr_jitter", False)),
        "snr_jitter_default_sd": float(
            getattr(c.mesh, "snr_jitter_default_sd", 0.0)
        ),
        "snr_jitter_links": len(getattr(c.mesh, "link_spread", {})),
        "reorder_ms": getattr(c.opts, "reorder_ms", 0.0),
        "clock_skew_ms": getattr(c.opts, "clock_skew_ms", 0.0),
        "object_time": getattr(c.opts, "object_time", "rx"),
        "retention_hours": getattr(c.opts, "retention_hours", ""),
        "pull_retry": bool(getattr(c.opts, "pull_retry", False)),
        "range_arm": getattr(c.opts, "range_arm", "off"),
        "range_capacity": getattr(c, "range_capacity", "32"),
        "range_requests": c.counters.range_requests,
        "range_replies": c.counters.range_replies,
        "range_splits": c.counters.range_splits,
        "range_depth_max": getattr(c, "range_depth_max", 0),
        "range_decode_failures": {
            "over_capacity": c.counters.range_decode_over_capacity,
            "checksum": c.counters.range_decode_checksum,
            "collision": c.counters.range_decode_collision,
        },
        "range_fallbacks": c.counters.range_fallbacks,
        "range_largest_c": getattr(c, "range_largest_c", 0),
        "range_target": list(getattr(c, "range_targets", [])),
        "range_partial_first": list(
            getattr(c, "range_partial_first_values", [])
        ),
        "bystander_recovered": c.bystander_result(),
        "bystander_requests": c.counters.bystander_requests,
        "advert_arm": getattr(c, "advert_arm", "B"),
        "util_gate": bool(getattr(c, "util_gate", False)),
        "window_exchange": getattr(c, "window_exchange", "global"),
        "window_exchange_expired": getattr(c, "window_exchange_expired", 0),
        "window_summaries_suppressed": getattr(c, "window_summaries_suppressed", 0),
        "advert_window_capacity": getattr(c, "advert_window_capacity", 48),
        "advert_window_adaptive": bool(
            getattr(c, "advert_window_capacity_adaptive", False)
        ),
        "advert_capacity_distribution": _advert_capacity_distribution(c),
        "whole_window_adverts": c.counters.whole_window_adverts,
        "whole_window_failures": c.counters.whole_window_failures,
        "whole_window_skips": c.counters.whole_window_skips,
        "item_dedupe": bool(getattr(c, "item_dedupe", False)),
        "duplicate_item_requests": c.counters.duplicate_item_requests,
        "duplicate_serves": c.counters.duplicate_serves,
        "passive_share": getattr(c, "passive_share", "0"),
        "holdoff_adverts": getattr(c, "holdoff_adverts", 0),
        "passive_archives": sorted(getattr(c, "passive_archives", set())),
        "frame_size_distribution": _frame_size_distribution(c),
        "window_summary": getattr(c.opts, "window_summary", "off"),
        "listen_only_archives": len(getattr(c, "listen_only", set())),
        "hole_found_adverts": list(getattr(c, "hole_found_adverts", [])),
        "window_hours": getattr(c.opts, "window_hours", 0.0),
        "sketch_capacity": getattr(c, "arm_capacity", 4),
        "retention_by_archive": {
            str(index): server.retention_ms / 3600_000.0
            for index, server in sorted(c.servers.items())
        },
        "change_adverts": bool(getattr(c.opts, "change_adverts", False)),
        "enum_advert_sketch": bool(
            getattr(c.opts, "enum_advert_sketch", True)
        ),
        "shared_root": c.root_hash.hex(),
        "window_metrics": _window_metrics(c),
        "bucket_fill": _bucket_fill(c),
        "bucket_convergence": _bucket_convergence(c),
        "calibration": bool(getattr(c.opts, "calibration", False)),
        "preload_buckets": getattr(c.opts, "preload_buckets", 0),
        "preload_drop": float(getattr(c.opts, "preload_drop", 0.0)),
        "preload_dropped": {
            str(index): count
            for index, count in sorted(getattr(c, "preload_dropped", {}).items())
        },
        "busy_adverts": getattr(c.opts, "busy_adverts", "firmware"),
        "absent_busiest": bool(getattr(c.opts, "absent_busiest", False)),
        "archive_channels": _archive_channels(c),
        "sr_bytes": c.counters.sr_bytes(),
        "summary_cache_hits": c.summary_cache_hits,
        "summary_cache_misses": c.summary_cache_misses,
        "summary_cache_invalidations": c.summary_cache_invalidations,
        "sr_airtime_ms": report.get("sfpp", {}).get("sr_airtime_ms"),
        "wall_seconds": report.get("wall_seconds"),
        "pi_tx_bytes": (
            c.mesh.sr_tx_bytes_by_node[c.authority]
            if getattr(c, "authority", None) is not None
            else None
        ),
        "node_tx_bytes": list(getattr(c.mesh, "tx_bytes_by_node", []) or []),
        "node_sr_tx_bytes": list(getattr(c.mesh, "sr_tx_bytes_by_node", []) or []),
        "bystander_pickups": c.counters.bystander_pickups,
        "per_node_pickups": list(c.pickups_per_node),
        "follower_airtime_percent": {
            str(i): round(c.mesh.nodes[i].utilization_tx_percent(c.mesh.now), 3)
            for i in range(len(c.mesh.nodes))
        },
        "report_baseline": report.get("baseline"),
        # The report builds this; without the copy every campaign's latency metric reads None.
        "delivery_latency_ms": report.get("delivery_latency_ms"),
        "traffic": report.get("traffic"),
    }
    out.update(extra)
    if getattr(c.opts, "client_requests_per_hour", 0.0):
        # The client run's M23 is in the campaign's client report; a run without clients is unchanged.
        out["client"] = report.get("client")
    if getattr(c, "archive_class", "none") != "none":
        # Only the class arm carries this, so a text-only run's JSON is unchanged.
        out["by_class"] = report.get("by_class")
    out["fallback"] = getattr(c, "fallback_stats", None)
    if getattr(c.conf, "CAPTURE_COLLISION_MODEL_ENABLED", False):
        # Only the arm carries this, so an off run's JSON is byte-for-byte what it was before.
        out["capture_collision"] = {
            "enabled": True,
            "threshold_db": c.conf.COLLISION_CAPTURE_THRESHOLD_DB,
            "payload_overlap_loss_fraction": c.conf.COLLISION_PAYLOAD_OVERLAP_LOSS_FRACTION,
            "lock_losses": c.mesh.stats.get("capture_lock_losses", 0),
            "payload_losses": c.mesh.stats.get("capture_payload_losses", 0),
            "tolerated_overlaps": c.mesh.stats.get("capture_overlaps_tolerated", 0),
            "lost_to_collision": c.mesh.stats.get("lost_to_collision", 0),
        }
    if getattr(c, "shrink_on_loss", False):
        out["shrink_on_loss"] = True
        out["shrink_step_downs"] = c.shrink_step_downs
        out["shrink_step_ups"] = c.shrink_step_ups
        out["shrink_final_levels"] = {
            str(index): server.shrink_level
            for index, server in sorted(c.servers.items())
        }
    if getattr(c, "wage", False) or getattr(c, "elapsed_windows", False):
        out["wage"] = getattr(c, "wage", False)
        out["wage_tomb"] = getattr(c, "wage_tomb", False)
        out["wage_standard_tiers"] = list(
            getattr(c, "wage_standard_tiers", [])
        )
        out["advert_bytes_d22"] = c.counters.advert_bytes_d22
        out["archives"] = {
            str(index): {
                "window_h": getattr(server, "declared_window_h", 0),
                "retention_h": getattr(server, "declared_retention_h", 0),
                "rows": len(server.held),
                "tombstones": len(server.tombstones),
            }
            for index, server in sorted(c.servers.items())
        }
        out["tombstones_held"] = sum(
            len(server.tombstones) for server in c.servers.values()
        )
    if (
        getattr(c, "reply_hop_limit", "fixed") != "fixed"
        or getattr(c, "advert_hop_limit", "fixed") != "fixed"
    ):
        out["relay_hops"] = {
            "reply_hop_limit": c.reply_hop_limit,
            "advert_hop_limit": c.advert_hop_limit,
            "peer_expiry_s": c.peer_expiry_ms / 1000.0,
            "peer_archives": c.peer_archive_report(),
        }
    if getattr(c, "serve_once", "off") != "off":
        out["serve_once"] = {
            "mode": c.serve_once,
            "cooldown_s": c.serve_cooldown_ms / 1000.0,
        }
    if getattr(c, "hole_ledger", False):
        out["hole_ledger"] = c._ledger_report()
    if getattr(c, "mvp", False):
        out["mvp"] = c._mvp_report()
    if getattr(c, "advert_cadence", "fixed") != "fixed":
        out["advert_cadence"] = {
            "mode": c.advert_cadence,
            "final_x": {
                str(index): round(getattr(server, "cadence_x", 1.0), 1)
                for index, server in sorted(c.servers.items())
            },
        }
    if getattr(c, "track_detection", False):
        out["detection_latency"] = c.detection_summary()
    commit, dirty = _git_state()
    out["sim_version"] = SIM_VERSION
    out["transport_commit"] = commit
    out["dirty"] = dirty
    global _STAMP_START
    stamp_start = _STAMP_START or ST.compute()
    stamp_end = ST.compute()
    manifest = os.environ.get("SFPP_CAMPAIGN_MANIFEST")
    mismatch = (
        ST.manifest_mismatch(manifest, stamp_end) if manifest else None
    )
    stamp_moved = stamp_start["stamp"] != stamp_end["stamp"]
    out["stamp"] = stamp_start
    out["stamp_start"] = stamp_start
    out["stamp_end"] = stamp_end
    out["stamp_ok"] = not stamp_moved and mismatch is None
    out["invalid"] = not out["stamp_ok"]
    if stamp_moved:
        out["invalid_reason"] = (
            "the code stamp changed between the start and the end of the run"
        )
    elif mismatch:
        out["invalid_reason"] = f"the campaign manifest stamp differs: {mismatch}"
    out["d19"] = report.get("d19")
    if scenario in ("T2", "T16") and out["d19"]:
        # T2/T16 are catch-up shapes, not a D19 population: their ordinary nodes include the
        # deliberately-behind targets, so a zero coverage p10 says nothing about the mesh.
        out["d19"].update(
            {
                "scored": False,
                "unscored_reason": f"{scenario} is a catch-up cell, not a D19 population",
                "coverage_p10": None,
                "never_held_share_mean": None,
                "never_held_share_p90": None,
                "live_text_p10": None,
            }
        )
    out["baseline"] = bool(getattr(c.opts, "baseline", False))
    out["scorecard"] = SC.live_fields(c, phase_names=phase_names)
    inputs = {k: _file_identity(v) for k, v in getattr(c, "input_files", {}).items() if v}
    if inputs:
        out["inputs"] = inputs
    if _FIRST_HELD_OUT:
        SC.write_first_held(c, _FIRST_HELD_OUT)
    return out


def _t2_replay(c, arm, preset, rows, away_archive, away_h, no_absence=False):
    """T2 driven by a replay schedule instead of synthetic texts, with one archive away."""
    c.generator.text_scale = 0.0
    composed = []
    for row in rows:
        def send(r=row):
            message_hash = _replay_text(c, r)
            if message_hash is not None:
                composed.append((float(r["t_s"]) * 1000.0, message_hash))
        c.mesh.at(float(row["t_s"]) * 1000.0, send)
    # With the protocol off the nodes it would have run on stand in for the archives, so the away
    # node is the same one and the control sees the same absence.
    servers = sorted(c.servers) or sorted(c.designated)
    window = _away_window(away_h)
    target = None
    start_ms = end_ms = None
    if away_archive is not None:
        if not servers:
            raise ValueError("--away-archive needs an archive")
        if not 0 <= int(away_archive) < len(servers):
            raise ValueError("--away-archive is outside the archive list")
        if window is None:
            raise ValueError("--away-archive needs --away-h")
        target = servers[int(away_archive)]
        start_ms = window[0] * 3600_000.0
        end_ms = window[1] * 3600_000.0
    elif window is not None:
        raise ValueError("--away-h needs --away-archive")
    state = {"missed": None, "catchup_s": None}
    phase_names = None
    if target is not None:
        c.mesh.set_phase_edges([start_ms, end_ms])
        phase_names = ["steady", "absent", "return"]

    if target is not None:
        def down():
            c.absent_servers.add(target)
            c.mesh.take_down(target)

        def back():
            state["missed"] = [
                h for _, h in composed if h not in _node_text(c, target)
            ]
            if target in c.servers:
                SC.register_return(c, target)
                c.register_class_returns(target)
            c.mesh.bring_up(target)
            c.absent_servers.discard(target)
            c.start_range_catchup(target)
            c.start_hybrid_holdoff()

        def poll():
            missed = state["missed"]
            if (
                missed is not None
                and state["catchup_s"] is None
                and all(h in _node_text(c, target) for h in missed)
            ):
                state["catchup_s"] = (c.mesh.now - end_ms) / 1000.0
            c.mesh.at(c.mesh.now + 1_000.0, poll)

        c.mesh.at(start_ms, down)
        c.mesh.at(end_ms, back)
        c.mesh.at(end_ms, poll)

    result = _result(
        c,
        "T2",
        arm,
        preset,
        phase_names=phase_names,
        n=len(rows),
        authority=target,
        writer=None,
        behind=1 if target is not None else 0,
        behind_nodes=[target] if target is not None else [],
        returned_s=None if end_ms is None else end_ms / 1000.0,
        no_absence=bool(no_absence),
    )
    catchup = state["catchup_s"]
    result["catchup_s"] = catchup
    result["m13_catchup_s_p50"] = catchup
    result["m13_catchup_s_p90"] = catchup
    result["m13_by_node"] = (
        {str(target): round(catchup, 1)} if catchup is not None else {}
    )
    result["m13_target_role"] = "replayed-text"
    result["hole_age_h"] = None if window is None else window[1] - window[0]
    replayed = [h for _, h in composed]
    mapped = sorted(
        {int(row["src_index"]) for row in rows}
        | {int(row["dst_index"]) for row in rows if int(row["dst_index"]) >= 0}
    )
    world = _world_component(getattr(c.opts, "topology_file", None))
    replay = {
        "rows": len(rows),
        "texts": len(composed),
        "span_s": round(max((t for t, _ in composed), default=0.0) / 1000.0, 1),
        "away_archive": target,
        "away_h": list(window) if window is not None else None,
        "missed_texts": None if state["missed"] is None else len(state["missed"]),
        "mapped_nodes": len(mapped),
        "live_text_by_archive": {
            str(index): {
                "live_texts": len(set(replayed) & c.live_text.get(index, set())),
                "share": (
                    round(len(set(replayed) & c.live_text.get(index, set())) / len(replayed), 4)
                    if replayed
                    else None
                ),
            }
            for index in servers
        },
    }
    if world is not None:
        replay["world_nodes"] = world["node_count"]
        replay["component_nodes"] = len(world["component"])
        replay["components"] = world["components"]
        replay["mapped_outside_component"] = len(set(mapped) - set(world["component"]))
    result["replay"] = replay
    result["roles"] = {
        "writer": None,
        "targets": [target] if target is not None else [],
        "archives": servers,
        "absent": sorted(c.absent_servers),
        "ordinary": [
            i for i in range(len(c.mesh.nodes)) if i not in c.servers
        ],
        "authority": None,
        "joiner": None,
    }
    return result


def scenario_t2(
    arm="chain",
    preset="SHORT_FAST",
    n=5,
    seed=1,
    hours=2.0,
    loss=0.0,
    extra=None,
    behind=0,
    cadence="bench",
    roles=None,
    calibration=False,
    spacing_s=30.0,
    preload_buckets=0,
    return_after_h=None,
    return_at_h=None,
    text_span_h=None,
    joiner_after_h=None,
    joiner_old_h=24.0,
    joiner_past_w_h=6.0,
    joiner_objects=64,
    joiner_window_h=24.0,
    region="EU_868",
    topology_file=None,
    replay_texts=None,
    away_archive=None,
    away_h=None,
    joiner_retention_h=None,
    joiner_edge_h=0.0,
    second_absence_after_h=None,
    second_absence_hours=1.0,
    second_n=0,
    no_absence=False,
):
    """Nodes off-air while N texts arrive at the writer, then return (M13).

    `no_absence` leaves everyone on the air: the same cell as a control for what the absence costs.
    """
    c = _campaign(
        arm,
        preset,
        hours,
        seed,
        300 if arm == "chain" else 60,
        loss=loss,
        extra=_role_args(extra, roles),
        behind=behind,
        cadence=cadence,
        calibration=calibration,
        region=region,
        topology_file=topology_file,
    )
    c.input_files = {"topology_file": topology_file, "replay_texts": replay_texts}
    _preload(c, preload_buckets)
    if no_absence:
        away_archive = away_h = None
    if replay_texts:
        RS.check_schedule_world(replay_texts, topology_file)
        return _t2_replay(
            c, arm, preset, RS.read_schedule(replay_texts), away_archive, away_h,
            no_absence=no_absence,
        )
    join_index = c._joiner_index() if joiner_after_h is not None else None
    joiner_hashes = {"in": [], "past": []}
    join_ms = float(joiner_after_h) * 3600_000.0 if joiner_after_h is not None else None
    if join_index is not None:
        c.mesh.take_down(join_index)
        c.absent_servers.add(join_index)
        joiner_hashes = _preload_joiner(
            c,
            c.servers[join_index],
            join_ms,
            joiner_old_h,
            joiner_past_w_h,
            joiner_objects,
            joiner_edge_h,
        )
    c.generator.text_scale = 0.0
    authority = c.authority
    archives = [
        i for i in sorted(c.servers) if i not in c.absent_servers
    ] or list((roles or {}).get("archives") or [])
    if roles:
        writer = int(roles["writer"])
        targets = [int(i) for i in roles["targets"]]
    else:
        writer = authority if arm == "chain" and authority is not None else (
            archives[0] if archives else 0
        )
        # M13 is archive catch-up: the target is another archive, never the writer, and never an
        # ordinary node (a non-archive has no repair path to catch up through).
        targets = [i for i in archives if i != writer][: max(1, int(behind) or 1)]
        if join_index is not None:
            targets = []
    if no_absence:
        targets = []
    ordinary = [
        i for i in range(len(c.mesh.nodes)) if i not in c.servers
    ]
    c.holdoff_from_return = True
    passive = int(getattr(c.opts, "passive_bystander", 0) or 0)
    if passive > 0:
        c.passive_bystanders.update(targets[-passive:])
    hashes = []
    for target in targets:
        def down(t=target):
            server = c.servers.get(t)
            if server is not None:
                c.range_absence_stamp[t] = max(
                    (c._object_time_ms(server, h) for h in server.held),
                    default=c.mesh.now,
                )
            c.mesh.take_down(t)
        c.mesh.at(60_000.0, down)
    step_ms = max(1.0, float(spacing_s)) * 1000.0
    if text_span_h is not None:
        span_ms = max(0.0, float(text_span_h)) * 3600_000.0
        start_ms = 120_000.0
        if n > 1:
            inject_at = [start_ms + span_ms * k / (n - 1) for k in range(n)]
        else:
            inject_at = [start_ms]
    else:
        inject_at = [120_000.0 + step_ms * k for k in range(n)]
    for when in inject_at:
        c.mesh.at(when, lambda: hashes.append(_inject(c, writer)))
    returned = 120_000.0 + step_ms * max(1, n) + 60_000.0
    if return_after_h is not None:
        returned = 120_000.0 + step_ms * max(1, n) + float(return_after_h) * 3600_000.0
    if return_at_h is not None:
        returned = float(return_at_h) * 3600_000.0
    second_phase = second_absence_after_h is not None and second_n > 0
    phase_edges = [60_000.0, returned] if targets else []
    phase_names = ["steady", "absent", "return"] if targets else None
    for target in targets:
        def back(t=target):
            if t in c.servers:
                SC.register_return(c, t)
                c.register_class_returns(t)
            c.mesh.bring_up(t)
            c.start_range_catchup(t)
            if second_phase:
                c.start_enum_catchup(t)
            c.start_hybrid_holdoff()
        c.mesh.at(returned, back)
    hashes2 = []
    second_returned = None
    if second_phase:
        second_down = float(second_absence_after_h) * 3600_000.0
        if second_down <= returned:
            second_down = returned + 60_000.0
        second_returned = second_down + max(
            0.0, float(second_absence_hours)
        ) * 3600_000.0
        for target in targets:
            def down_again(t=target):
                server = c.servers.get(t)
                if server is not None:
                    c.range_absence_stamp[t] = max(
                        (c._object_time_ms(server, h) for h in server.held),
                        default=c.mesh.now,
                    )
                c.mesh.take_down(t)

            c.mesh.at(second_down, down_again)
        for k in range(int(second_n)):
            c.mesh.at(
                second_down + 60_000.0 + step_ms * k,
                lambda: hashes2.append(_inject(c, writer)),
            )
        if targets:
            phase_edges += [second_down, second_returned]
            phase_names = ["steady", "absent", "return", "absent2", "return2"]
        for target in targets:
            def back_again(t=target):
                if t in c.servers:
                    SC.register_return(c, t)
                    c.register_class_returns(t)
                c.mesh.bring_up(t)
                c.start_range_catchup(t)
                c.start_enum_catchup(t)
                c.start_hybrid_holdoff()

            c.mesh.at(second_returned, back_again)
    if phase_edges:
        c.mesh.set_phase_edges(phase_edges)
    joiner_state = {"reached": {}, "recovered_first_s": None}
    joined_missed = {"hashes": []}
    if join_index is not None:
        for index in sorted(c.servers):
            if index == join_index:
                continue
            joiner_state["reached"][index] = {
                "in": set(),
                "past": set(),
                "first_ms": None,
            }

        def join():
            joined_missed["hashes"] = list(hashes)
            c.mesh.bring_up(join_index)
            c.absent_servers.discard(join_index)
            c.start_range_catchup(join_index)
            c.start_hybrid_holdoff()

        c.mesh.at(join_ms, join)
    state = {"catchup_s": None, "times": {}, "missed": None, "catchup2_s": None, "times2": {}}
    continuous = text_span_h is not None or return_at_h is not None

    def _in_window(server, message_hash, at_ms):
        window = float(getattr(server, "window_ms", 0.0) or 0.0)
        if not continuous or window <= 0:
            return True
        # A missed object in the last hour of the window ages out while the repair runs;
        # catch-up is measured on the stable core and the edge band is left to the event
        # counters.
        cutoff = max(0.0, window - 3600_000.0)
        return at_ms - c._object_time_ms(server, message_hash) <= cutoff

    def _target_expected(target):
        if not continuous:
            return list(hashes)
        server = c.servers.get(target)
        if server is None:
            return list(state["missed"] or [])
        return [
            h for h in state["missed"] or [] if _in_window(server, h, returned)
        ]

    def _joiner_expected():
        server = c.servers.get(join_index)
        if not continuous:
            return list(hashes)
        if server is None:
            return list(joined_missed["hashes"])
        return [
            h
            for h in joined_missed["hashes"]
            if _in_window(server, h, join_ms)
        ]

    def poll():
        if continuous and state["missed"] is None:
            state["missed"] = list(hashes)
        if hashes:
            for target in targets:
                if target not in state["times"] and _held(
                    c, target, _target_expected(target)
                ):
                    state["times"][target] = (c.mesh.now - returned) / 1000.0
            if targets and len(state["times"]) == len(targets):
                state["catchup_s"] = max(state["times"].values())
        if hashes2 and second_returned is not None:
            for target in targets:
                if target not in state["times2"] and _held(c, target, hashes2):
                    state["times2"][target] = (
                        c.mesh.now - second_returned
                    ) / 1000.0
            if targets and len(state["times2"]) == len(targets):
                state["catchup2_s"] = max(state["times2"].values())
        if (
            join_index is not None
            and c.mesh.now >= join_ms
        ):
            now = c.mesh.now
            for index, record in joiner_state["reached"].items():
                held = c.servers[index].held
                for band in ("in", "past"):
                    for h in joiner_hashes[band]:
                        if h in held and h not in record[band]:
                            record[band].add(h)
                            if record["first_ms"] is None:
                                record["first_ms"] = now - join_ms
            expected = _joiner_expected()
            if (
                expected
                and joiner_state["recovered_first_s"] is None
                and _held(c, join_index, expected)
            ):
                joiner_state["recovered_first_s"] = (now - join_ms) / 1000.0
        c.mesh.at(c.mesh.now + 1_000.0, poll)

    c.mesh.at(returned, poll)
    result = _result(
        c,
        "T2",
        arm,
        preset,
        phase_names=phase_names,
        n=n,
        authority=writer,
        writer=writer,
        behind=len(targets),
        behind_nodes=targets,
        returned_s=returned / 1000.0,
        no_absence=bool(no_absence),
    )
    p50, p90 = _m13_percentiles(state["times"].values())
    result["catchup_s"] = state["catchup_s"]
    result["m13_catchup_s_p50"] = p50
    result["m13_catchup_s_p90"] = p90
    result["m13_by_node"] = {str(k): round(v, 1) for k, v in state["times"].items()}
    result["m13_target_role"] = "archive-held"
    result["hole_age_h"] = (
        return_at_h if return_at_h is not None else return_after_h
    )
    result["catchup2_s"] = state["catchup2_s"]
    result["second_returned_s"] = (
        None if second_returned is None else second_returned / 1000.0
    )
    result["second_hole_age_h"] = second_absence_after_h
    result["second_n"] = int(second_n)
    if hashes2:
        result["m13_catchup2_s_p50"], p90_2 = _m13_percentiles(
            state["times2"].values()
        )
        result["m13_catchup2_s_p90"] = p90_2
        result["m13_catchup2_by_node"] = {
            str(k): round(v, 1) for k, v in state["times2"].items()
        }
    observed = [
        value
        for value in (state["catchup_s"], state["catchup2_s"])
        if value is not None
    ]
    result["catchup_worst_s"] = max(observed) if observed else None
    if join_index is not None:
        reached = {
            str(index): {
                "in": len(record["in"]),
                "past": len(record["past"]),
                "first_s": (
                    None
                    if record["first_ms"] is None
                    else round(record["first_ms"] / 1000.0, 1)
                ),
            }
            for index, record in joiner_state["reached"].items()
        }
        result["joiner"] = {
            "index": join_index,
            "join_s": round(join_ms / 1000.0, 1),
            "window_h": joiner_window_h,
            "objects_in_window": len(joiner_hashes["in"]),
            "objects_past_window": len(joiner_hashes["past"]),
            "reached": reached,
        }
        result["joiner_old_reached_count"] = {
            key: value["in"] + value["past"] for key, value in reached.items()
        }
        result["joiner_old_first_s"] = {
            key: value["first_s"] for key, value in reached.items()
        }
        result["joiner_old_in_window"] = {
            key: value["in"] for key, value in reached.items()
        }
        result["joiner_old_liminal"] = {
            key: value["past"] for key, value in reached.items()
        }
        result["joiner_recovered_count"] = len(
            set(_joiner_expected()) & set(c.servers[join_index].held)
        )
        result["joiner_recovered_first_s"] = joiner_state["recovered_first_s"]
    if second_returned is not None:
        result["second_objects_held"] = {
            str(t): sum(1 for h in hashes2 if h and h in _node_text(c, t))
            for t in targets
        }
        result["second_objects_injected"] = len(hashes2)
    if hashes:
        result["catchup_objects_held"] = {
            str(t): sum(1 for h in hashes if h and h in _node_text(c, t))
            for t in targets
        }
        result["catchup_objects_injected"] = len(hashes)
    result["roles"] = {
        "writer": writer,
        "targets": targets,
        "archives": archives,
        "absent": sorted(c.absent_servers),
        "ordinary": ordinary,
        "authority": writer,
        "joiner": join_index,
    }
    return result


def scenario_t6(
    arm="chain",
    preset="SHORT_FAST",
    n=5,
    seed=1,
    hours=2.0,
    extra=None,
    behind=0,
    cadence="bench",
    roles=None,
    calibration=False,
    spacing_s=30.0,
    preload_buckets=0,
):
    """T2 then the at-rest convergence audit; the audit is the result."""
    result = scenario_t2(
        arm=arm,
        preset=preset,
        n=n,
        seed=seed,
        hours=hours,
        extra=extra,
        behind=behind,
        cadence=cadence,
        roles=roles,
        calibration=calibration,
        spacing_s=spacing_s,
        preload_buckets=preload_buckets,
    )
    result["scenario"] = "T6"
    return result


def scenario_t16(
    arm="chain", preset="SHORT_FAST", k=5, seed=1, hours=1.0, extra=None, roles=None
):
    """The authority off-air while one follower hears K texts; then the authority returns."""
    c = _campaign(
        arm,
        preset,
        hours,
        seed,
        300 if arm == "chain" else 60,
        extra=_role_args(extra, roles),
    )
    c.generator.text_scale = 0.0
    if roles:
        authority = int(roles["authority"])
        sender, listener = int(roles["sender"]), int(roles["listener"])
    else:
        authority, _, followers = _roles(c)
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
    result["roles"] = {
        "authority": authority,
        "sender": sender,
        "listener": listener,
        "archives": sorted(c.servers)
        or list((roles or {}).get("archives") or [authority, sender, listener]),
        "ordinary": [
            i
            for i in range(len(c.mesh.nodes))
            if i not in (sorted(c.servers) or list((roles or {}).get("archives") or []))
        ],
    }
    return result


def scenario_t17(
    arm="chain", preset="SHORT_FAST", n=20, seed=1, hours=2.0, extra=None, roles=None,
    calibration=False, spacing_s=30.0,
):
    """Two archives reconcile after one was away; a third node, also away, only listens (M14)."""
    c = _campaign(
        arm,
        preset,
        hours,
        seed,
        300 if arm == "chain" else 60,
        extra=_role_args(extra, roles),
        calibration=calibration,
    )
    c.generator.text_scale = 0.0
    _, servers, _ = _roles(c)
    if roles:
        writer = int(roles["writer"])
        follower = int(roles["follower"])
        extra_servers = [int(i) for i in roles.get("extra_servers", [])]
        listener = int(roles["listener"])
        servers = [int(i) for i in roles.get("archives", servers)]
    elif calibration and len(servers) >= 3:
        writer, follower, listener = servers[0], servers[1], servers[2]
        extra_servers = []
        c.listen_only.add(listener)
    else:
        writer = servers[0]
        follower = servers[1]
        extra_servers = servers[2:]
        listener = next(
            (i for i in range(len(c.mesh.nodes)) if i not in c.servers), None
        )
        if listener is None:
            return {"scenario": "T17", "error": "no non-archive listener"}
    c.absent_servers.update(extra_servers)
    for i in extra_servers:
        c.mesh.at(0.0, lambda x=i: c.mesh.take_down(x))
    before = set(_node_text(c, follower))
    hashes = []
    for target in (follower, listener):
        c.mesh.at(60_000.0, lambda t=target: c.mesh.take_down(t))
    step_ms = max(1.0, float(spacing_s)) * 1000.0
    for i in range(n):
        c.mesh.at(120_000.0 + step_ms * i, lambda: hashes.append(_inject(c, writer)))
    returned = 120_000.0 + step_ms * max(1, n) + 60_000.0
    for target in (follower, listener):
        c.mesh.at(returned, lambda t=target: c.mesh.bring_up(t))
    state = {"follower_times": {}, "listener_times": {}}

    def poll():
        for h in hashes:
            if h in _node_text(c, follower) and h not in state["follower_times"]:
                state["follower_times"][h] = (c.mesh.now - returned) / 1000.0
            if h in _node_text(c, listener) and h not in state["listener_times"]:
                state["listener_times"][h] = (c.mesh.now - returned) / 1000.0
        c.mesh.at(c.mesh.now + 10_000.0, poll)

    c.mesh.at(returned, poll)
    result = _result(
        c,
        "T17",
        arm,
        preset,
        n=n,
        writer=writer,
        follower=follower,
        listener=listener,
        returned_s=returned / 1000.0,
    )
    moved = [
        h for h in hashes if h in _node_text(c, follower) and h not in before
    ]
    overheard = [h for h in moved if h in _node_text(c, listener)]
    lags = sorted(
        state["listener_times"][h] - state["follower_times"][h]
        for h in overheard
        if h in state["listener_times"] and h in state["follower_times"]
    )
    ftimes = sorted(state["follower_times"].values())
    result.update(
        {
            "m14_moved": len(moved),
            "m14_listener_held": len(overheard),
            "m14_share": (
                round(len(overheard) / len(moved), 4) if moved else "unscored"
            ),
            "m14_when_p50_s": round(lags[len(lags) // 2], 1) if lags else None,
            "m14_lag_sign": "listener_time - follower_time; negative means listener filed first",
            "m14_transport_role": {
                "dm": "counterfactual-dm",
                "addressed": "firmware-addressed",
            }.get(getattr(c.opts, "provide_transport", "dm"), "design-variant"),
            "m13_catchup_s_p50": round(ftimes[len(ftimes) // 2], 1) if ftimes else None,
            "m13_catchup_s_p90": round(
                ftimes[min(len(ftimes) - 1, int(0.9 * (len(ftimes) - 1)))], 1
            )
            if ftimes
            else None,
            "roles": {
                "writer": writer,
                "follower": follower,
                "extra_servers": extra_servers,
                "listener": listener,
                "listen_only": sorted(c.listen_only),
                "archives": servers,
                "ordinary": [i for i in range(len(c.mesh.nodes)) if i not in servers],
            },
        }
    )
    return result


def scenario_t7(
    arm="chain", preset="SHORT_FAST", seed=1, hours=2.0, extra=None, cadence="bench",
    roles=None, calibration=False, spacing_s=None, bench_load=False,
    preload_buckets=0, outages=True,
):
    """Two hours of steady text and random follower power cycles, then the audit."""
    c = _campaign(
        arm,
        preset,
        hours,
        seed,
        300 if arm == "chain" else 60,
        extra=_role_args(extra, roles),
        cadence=cadence,
        calibration=calibration,
    )
    _preload(c, preload_buckets)
    if roles:
        authority = int(roles["authority"])
        followers = [int(i) for i in roles["followers"]]
        archives = [int(i) for i in roles["archives"]]
    else:
        authority, archives, followers = _roles(c)
    rng = random.Random(seed ^ 0x42454E43)  # "BENC"
    hashes = []
    text_events = []
    # Steady text: every two minutes normally, or the calibration cell's 15 s.
    if bench_load:
        # The bench's T7: 35 texts over 2 h, every 2-5 min, from a random archive.
        times = []
        at = 120.0
        for _ in range(35):
            times.append(at)
            at += rng.uniform(120.0, 300.0)
        for at in times:
            origin = rng.choice([authority, *followers])

            def send(o=origin, when=at * 1000.0):
                message_hash = _inject(c, o)
                hashes.append(message_hash)
                text_events.append((when, message_hash))

            c.mesh.at(at * 1000.0, send)
    else:
        step_s = float(spacing_s) if spacing_s else 120.0
        for second in range(int(step_s), int(hours * 3600), int(step_s)):
            origin = (
                authority
                if calibration
                else (authority, *followers)[(second // int(step_s)) % (1 + len(followers))]
            )

            def send(o=origin, at=second * 1000.0):
                message_hash = _inject(c, o)
                hashes.append(message_hash)
                text_events.append((at, message_hash))

            c.mesh.at(second * 1000.0, send)
    # Random outages of 2-12 minutes, every 10 minutes, on one follower.
    outage_states = []
    if outages:
        for minute in range(10, int(hours * 60) - 15, 10):
            follower = rng.choice(followers)
            down = minute * 60_000.0
            up = down + rng.uniform(2.0, 12.0) * 60_000.0
            state = {"down": down, "up": up}

            def poll(f=follower, u=up, d=down, st=state):
                missed = [h for t, h in text_events if d <= t < u]
                if not missed:
                    return
                if all(h in _node_text(c, f) for h in missed):
                    st.setdefault("catchup_s", (c.mesh.now - u) / 1000.0)
                    return
                c.mesh.at(c.mesh.now + 1_000.0, poll)

            outage_states.append(state)
            c.mesh.at(down, lambda f=follower: c.mesh.take_down(f))
            c.mesh.at(up, lambda f=follower: c.mesh.bring_up(f))
            c.mesh.at(up + 1_000.0, poll)
    result = _result(
        c,
        "T7",
        arm,
        preset,
        authority=authority,
        followers=followers,
        no_absence=not outages,
    )
    result["injected"] = len(hashes)
    catchups = [
        state["catchup_s"] for state in outage_states if "catchup_s" in state
    ]
    result["m13_catchup_s_p50"] = (
        round(sorted(catchups)[len(catchups) // 2], 1) if catchups else None
    )
    result["m13_catchup_s_max"] = round(max(catchups), 1) if catchups else None
    result["roles"] = {
        "authority": authority,
        "followers": followers,
        "archives": archives,
        "absent": sorted(c.absent_servers),
        "ordinary": [i for i in range(len(c.mesh.nodes)) if i not in c.servers],
    }
    return result


SCENARIOS = {
    "T2": scenario_t2,
    "T6": scenario_t6,
    "T16": scenario_t16,
    "T17": scenario_t17,
    "T7": scenario_t7,
}


def build_parser():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--length-defaults", choices=("legacy", "capture"), default="legacy")
    ap.add_argument("--traffic-profile", choices=sorted(T.PROFILES))
    ap.add_argument("--scenario", required=True, choices=sorted(SCENARIOS))
    ap.add_argument("--arm", default="chain", choices=ARMS)
    ap.add_argument("--preset", default="SHORT_FAST", choices=BENCH_PRESETS)
    ap.add_argument("--n", type=int, default=5, help="T2/T6 texts")
    ap.add_argument("--k", type=int, default=5, help="T16 texts")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--hours", type=float, default=None)
    ap.add_argument("--out")
    ap.add_argument(
        "--frame-trace",
        default=None,
        help="write one ndjson line per transmission from the delivery model",
    )
    ap.add_argument(
        "--signature-policy",
        default=None,
        choices=("COMPATIBLE", "BALANCED", "STRICT"),
        help="send/receive signature policy for the mesh; passed to the campaign",
    )
    ap.add_argument(
        "--archive-signature-policy",
        default=None,
        choices=("COMPATIBLE", "BALANCED", "STRICT"),
        help="signature policy for the archives alone; passed to the campaign",
    )
    ap.add_argument("--signing-policy-map", default="")
    ap.add_argument("--broadcast-interval-s", type=float, default=None)
    ap.add_argument("--short-id-salt", default="none", choices=("none", "per-advert"))
    ap.add_argument("--ground-collision", action="store_true")
    ap.add_argument(
        "--bucket-mode",
        default="local",
        choices=("global", "local", "window", "content", "time"),
    )
    ap.add_argument("--capacity", type=int, default=4)
    ap.add_argument("--scratch-promotion", default="on", choices=("on", "off"))
    ap.add_argument("--window-size", type=int, default=32)
    ap.add_argument("--pacer-budget", default="firmware", choices=("firmware", "d11"))
    ap.add_argument(
        "--pacer-interval-s",
        type=float,
        default=None,
        help="pass through to the campaign's per-archive served-frame interval (firmware 20 s)",
    )
    ap.add_argument("--behind", type=int, default=0, help="T2 nodes taken off-air")
    ap.add_argument("--coordination", default="leaderless", choices=("leaderless", "authority"))
    ap.add_argument("--absent-busiest", action="store_true")
    ap.add_argument(
        "--provide-transport", default="dm", choices=("dm", "broadcast", "addressed")
    )
    ap.add_argument(
        "--overhear-fraction",
        type=float,
        default=1.0,
        help="share of ordinary nodes that file an overheard SF++ frame; archives always do",
    )
    ap.add_argument("--no-d19-baseline", action="store_true")
    ap.add_argument("--cadence", default="bench", choices=("bench", "production"))
    ap.add_argument("--bucket-slots", type=int, default=0)
    ap.add_argument("--chain-scratch", default="on", choices=("on", "off"))
    ap.add_argument("--chain-link-bytes", type=int, default=0)
    ap.add_argument(
        "--advert-rotation",
        default="round-robin",
        choices=("round-robin", "newest", "8f"),
        help="pass through to the campaign's advert rotation",
    )
    ap.add_argument(
        "--busy-adverts",
        default="firmware",
        choices=("firmware", "8g"),
        help="pass through to the campaign's mid-exchange advert policy",
    )
    ap.add_argument("--baseline", action="store_true")
    ap.add_argument("--roles-from", help="replay the roles recorded in an on-run result JSON")
    ap.add_argument("--calibration", action="store_true", help="3-node mutually-in-range bench shape")
    ap.add_argument("--spacing", type=float, default=None, help="seconds between injected texts")
    ap.add_argument("--bench-load", action="store_true", help="bench T7's 35 texts over 2 h")
    ap.add_argument("--preload-buckets", type=int, default=0)
    ap.add_argument(
        "--preload-drop",
        type=float,
        default=0.0,
        help="share of the shared warm start each archive drops, seeded per archive; 0 is off",
    )
    ap.add_argument("--return-after-h", type=float, default=None)
    ap.add_argument(
        "--return-at-h",
        type=float,
        default=None,
        help="bring the absent targets up at this absolute hour instead of a delay",
    )
    ap.add_argument(
        "--text-span-h",
        type=float,
        default=None,
        help="spread the injected texts evenly across this many hours from t=120 s",
    )
    ap.add_argument("--second-absence-after-h", type=float, default=None)
    ap.add_argument("--second-absence-hours", type=float, default=1.0)
    ap.add_argument("--second-n", type=int, default=0)
    ap.add_argument("--text-lengths-csv", default=None)
    ap.add_argument("--frame-body-max", type=int, default=168, choices=(168, 128, 96, 64))
    ap.add_argument("--client-base-mode", default="develop", choices=("current", "develop", "pr12545"))
    ap.add_argument("--rebroadcast-timing", default="current", choices=("current", "pr12544"))
    ap.add_argument("--opaque-hop-cost", default="current", choices=("current", "pr12459"))
    ap.add_argument("--zero-hop-relay", default="current", choices=("current", "pr12289"))
    ap.add_argument("--frame-ids-per-listing", type=int, default=None, choices=(40, 20, 10))
    ap.add_argument("--frame-ids-per-request", type=int, default=None, choices=(40, 20, 10))
    ap.add_argument("--length-loss-model", default="sim", choices=("sim", "none", "steep"))
    ap.add_argument("--steep-loss-tau-s", type=float, default=2.0)
    ap.add_argument("--steep-loss-exponent", type=float, default=1.0)
    ap.add_argument("--no-outages", action="store_true")
    ap.add_argument(
        "--no-absence",
        action="store_true",
        help="T2 and T7: nobody is away, whatever else says so (T7: no power cycles). The control "
        "for what an absence costs",
    )
    ap.add_argument("--extra-loss", type=float, default=0.0)
    ap.add_argument("--snr-jitter", action="store_true")
    ap.add_argument(
        "--snr-jitter-default-sd",
        type=float,
        default=M.SNR_JITTER_DEFAULT_SD_DB,
    )
    ap.add_argument("--reorder-ms", type=float, default=0.0)
    ap.add_argument("--clock-skew-ms", type=float, default=0.0)
    ap.add_argument("--object-time", default="rx", choices=("rx", "stamped"))
    ap.add_argument("--retention-hours", default="")
    ap.add_argument("--retention-rows", type=int, default=None)
    ap.add_argument("--window-hours", type=float, default=0.0)
    ap.add_argument("--window-margin-s", type=float, default=300.0)
    ap.add_argument(
        "--advert-interval-s",
        type=float,
        default=None,
        help="override the campaign advert interval (default comes from --cadence)",
    )
    ap.add_argument("--sketch-capacity", type=int, default=0)
    ap.add_argument("--pull-retry", action="store_true")
    ap.add_argument("--sfpp-relay-dedupe", action="store_true")
    ap.add_argument("--sfpp-hop-by-reach", action="store_true")
    ap.add_argument("--resend-missing-only", action="store_true")
    ap.add_argument("--overheard-recheck", action="store_true")
    ap.add_argument("--queue-busy-advert", action="store_true")
    ap.add_argument(
        "--window-summary",
        default="off",
        choices=("off", "directed", "broadcast"),
    )
    ap.add_argument("--listen-only-archives", type=int, default=0)
    ap.add_argument("--range-arm", default="off", choices=("off", "A", "B"))
    ap.add_argument(
        "--fallback",
        default="listing",
        choices=("listing", "range-split", "staged", "extension", "interval"),
        help="whole-window mismatch fallback (analysis §2.3-§2.6)",
    )
    ap.add_argument("--fallback-capacity", type=int, default=0)
    ap.add_argument(
        "--request-advert",
        action="store_true",
        help="request the gap with the requester's sketch instead of a listing; forwarded",
    )
    ap.add_argument(
        "--reply-seq",
        action="store_true",
        help="number item-frame replies x of y; forwarded",
    )
    ap.add_argument("--range-capacity", default="32", choices=("32", "adaptive"))
    ap.add_argument("--passive-bystander", type=int, default=0)
    ap.add_argument("--advert-arm", default="B", choices=("B", "W"))
    ap.add_argument("--window-exchange", default="per-node", choices=("per-node", "per-node-suppress", "global"),
                    help="whole-window exchange state; per-node-suppress reproduces sim 1.53.0, "
                    "global results before it")
    ap.add_argument("--advert-window-capacity", default="48")
    ap.add_argument("--item-dedupe", action="store_true")
    ap.add_argument("--shrink-on-loss", action="store_true")
    ap.add_argument("--elapsed-windows", action="store_true")
    ap.add_argument("--wage", action="store_true")
    ap.add_argument("--wage-tomb", action="store_true")
    ap.add_argument("--wage-standard-tiers", default="")
    ap.add_argument("--wage-window-hours", default="from-retention")
    ap.add_argument("--tomb-margin-s", type=float, default=None)
    ap.add_argument("--stamp-noise-s", type=float, default=0.0)
    ap.add_argument("--joiner-after-h", type=float, default=None)
    ap.add_argument("--joiner-old-h", type=float, default=24.0)
    ap.add_argument("--joiner-past-w-h", type=float, default=6.0)
    ap.add_argument("--joiner-objects", type=int, default=64)
    ap.add_argument("--joiner-window-h", type=float, default=24.0)
    ap.add_argument(
        "--joiner-retention-h",
        type=float,
        default=None,
        help="joiner retention when it differs from its window",
    )
    ap.add_argument(
        "--joiner-edge-h",
        type=float,
        default=0.0,
        help="place the joiner's packets in a dense band on each side of its window edge",
    )
    ap.add_argument("--passive-share", default="0", choices=("0", "50", "most"))
    ap.add_argument("--holdoff-adverts", type=int, default=0, choices=(0, 1, 4))
    ap.add_argument("--area", type=float, default=0.0)
    ap.add_argument("--min-dist", type=float, default=0.0)
    ap.add_argument("--change-adverts", action="store_true")
    ap.add_argument("--servers", type=int, default=0)
    ap.add_argument(
        "--topology",
        default=None,
        choices=("uniform", "clustered", "corridor", "hub", "chain", "line", "mixed"),
    )
    ap.add_argument(
        "--topology-file",
        default=None,
        help="an anonymised topology JSON from sfpp.topology_real; the place decides the nodes, "
        "geometry and archives",
    )
    ap.add_argument(
        "--replay-texts",
        default=None,
        help="T2 sends from this replay CSV (t_s,src_index,dst_index,payload_len) instead of "
        "synthetic texts",
    )
    ap.add_argument(
        "--away-archive",
        type=int,
        default=None,
        help="T2 replay: the ordinal of the archive to take off-air, 0 being the first",
    )
    ap.add_argument(
        "--away-h",
        default=None,
        help="T2 replay: the away window as <start>,<end> hours",
    )
    ap.add_argument("--region", default="EU_868")
    ap.add_argument(
        "--conf",
        action="append",
        default=[],
        metavar="NAME=VALUE",
        help="set a Config attribute for the cell, repeatable; forwarded to the campaign",
    )
    ap.add_argument("--client-requests-per-hour", type=float, default=0.0)
    ap.add_argument("--client-fraction", type=float, default=0.1)
    ap.add_argument(
        "--client-request-selection",
        default="nearest",
        choices=("nearest", "broadcast", "claim"),
    )
    ap.add_argument("--client-outage-hours", type=float, default=0.0)
    ap.add_argument("--client-outages", type=int, default=1)
    ap.add_argument("--client-page-cap", type=int, default=50, choices=(20, 50))
    ap.add_argument("--pacer-max-frames", type=int, default=0)
    ap.add_argument("--client-lane", default="none", choices=("none", "10", "20"))

    ap.add_argument(
        "--capture-collision",
        action="store_true",
        help="use the capture-aware collision model; forwarded to the campaign",
    )
    ap.add_argument(
        "--archive-class",
        action="append",
        default=[],
        choices=("position", "telemetry", "nodeinfo"),
        help="archive one more content class beside text; repeatable, forwarded to the campaign",
    )
    ap.add_argument(
        "--advertise-class",
        action="store_true",
        help="send routine adverts for the archived second class; forwarded to the campaign",
    )
    ap.add_argument(
        "--capture-threshold-db",
        type=float,
        default=None,
        help="capture margin in dB; forwarded to the campaign",
    )
    ap.add_argument(
        "--payload-overlap-loss",
        type=float,
        default=None,
        help="payload-tail overlap loss under capture; forwarded to the campaign",
    )
    ap.add_argument(
        "--util-gate",
        action="store_true",
        help="apply the firmware's SF++ utilisation gate (25%% polite, 40%% send, half duty)",
    )
    ap.add_argument(
        "--mvp",
        action="store_true",
        help="turn on the shipped MVP mechanics as one preset (ledger, serve-once, cooldowns, "
        "window-aware capacity, over-capacity skip, addressed items, the gate)",
    )
    ap.add_argument(
        "--hole-ledger",
        action="store_true",
        help="schedule repair from the firmware's hole ledger",
    )
    ap.add_argument(
        "--retry-jitter",
        action="store_true",
        help="jitter the hole ledger's retry backoff inside [base, max]",
    )
    ap.add_argument(
        "--reply-hop-limit",
        default="fixed",
        choices=("fixed", "request-plus-1", "request-plus-2"),
        help="broadcast item-frame replies at the operator's fixed hop limit, or at the request's "
        "hops taken plus one or two (SfppExchange.cpp:201-202 against the routing rule)",
    )
    ap.add_argument(
        "--window-aware-capacity",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="size the sketch from the window it covers; --no-window-aware-capacity is the "
        "write-driven control",
    )
    ap.add_argument(
        "--serve-once",
        default=None,
        choices=("off", "skip", "broadcast-once"),
        help="the firmware's serve-once rule, or the broadcast-once variant",
    )
    ap.add_argument("--serve-cooldown-s", type=float, default=900.0)
    ap.add_argument("--listing-cooldown-s", type=float, default=900.0)
    ap.add_argument(
        "--advert-cadence",
        default="fixed",
        choices=("fixed", "scaled"),
        help="scaled doubles the advert interval up to 8x while peers match and no hole is open",
    )
    ap.add_argument("--track-detection", action="store_true")
    ap.add_argument(
        "--enum-advert-sketch", action=argparse.BooleanOptionalAction, default=True
    )
    ap.add_argument(
        "--first-held-out",
        default=None,
        help="write every node's first-held times, with the path each text came by, to this "
        "gzip JSON file; `auto` puts it beside --out",
    )
    ap.add_argument(
        "--allow-dirty",
        action="store_true",
        help="run from a dirty tree; the result records dirty=true so it is never quoted as frozen",
    )
    ap.add_argument(
        "--allow-python-decoder",
        action="store_true",
        help="fall back to the Python sketch decoder when the native one cannot be built or "
        "loaded; without it that failure stops the run",
    )
    ap.add_argument(
        "--decoder",
        choices=("native", "python"),
        default=None,
        help="which PinSketch decoder to use; native is the default",
    )
    return ap


def main(argv=None):
    args = build_parser().parse_args(argv)
    commit, dirty = _git_state()
    if dirty and not args.allow_dirty:
        raise SystemExit(
            "bench.py refuses a dirty tree: commit or use a frozen worktree, or pass --allow-dirty"
        )
    # Build/ensure the decoder before the start stamp: the stamp covers the oracle.
    from . import native_sketch

    decoder = native_sketch.activate(
        allow_fallback=args.allow_python_decoder and args.decoder != "native",
        force_python=args.decoder == "python",
    )
    global _STAMP_START
    _STAMP_START = ST.compute()
    manifest = os.environ.get("SFPP_CAMPAIGN_MANIFEST")
    if manifest:
        mismatch = ST.manifest_mismatch(manifest, _STAMP_START)
        if mismatch:
            raise SystemExit(
                f"the campaign manifest stamp does not match this tree: {mismatch}"
            )
    extra = ["--length-defaults", args.length_defaults]
    if args.traffic_profile:
        extra += ["--traffic-profile", args.traffic_profile]
    for override in args.conf:
        extra += ["--conf", override]
    if args.client_requests_per_hour:
        extra += ["--client-requests-per-hour", str(args.client_requests_per_hour)]
    if args.client_fraction != 0.1:
        extra += ["--client-fraction", str(args.client_fraction)]
    if args.client_request_selection != "nearest":
        extra += ["--client-request-selection", args.client_request_selection]
    if args.client_outage_hours:
        extra += ["--client-outage-hours", str(args.client_outage_hours)]
    if args.client_outages != 1:
        extra += ["--client-outages", str(args.client_outages)]
    if args.client_page_cap != 50:
        extra += ["--client-page-cap", str(args.client_page_cap)]
    if args.pacer_max_frames:
        extra += ["--pacer-max-frames", str(args.pacer_max_frames)]
    if args.client_lane != "none":
        extra += ["--client-lane", args.client_lane]
    if args.capture_collision:
        extra.append("--capture-collision")
    if args.signature_policy:
        extra += ["--signature-policy", args.signature_policy]
    if args.archive_signature_policy:
        extra += ["--archive-signature-policy", args.archive_signature_policy]
    if args.signing_policy_map:
        extra += ["--signing-policy-map", args.signing_policy_map]
    if args.broadcast_interval_s is not None:
        extra += ["--broadcast-interval-s", str(args.broadcast_interval_s)]
    for cls in args.archive_class:
        extra += ["--archive-class", cls]
    if args.advertise_class:
        extra.append("--advertise-class")
    if args.capture_threshold_db is not None:
        extra += ["--capture-threshold-db", str(args.capture_threshold_db)]
    if args.payload_overlap_loss is not None:
        extra += ["--payload-overlap-loss", str(args.payload_overlap_loss)]
    if args.short_id_salt != "none":
        extra += ["--short-id-salt", args.short_id_salt]
    if args.ground_collision:
        extra.append("--ground-collision")
    if args.bucket_mode != "local":
        extra += ["--bucket-mode", args.bucket_mode, "--window-size", str(args.window_size)]
    if args.extra_loss:
        extra += ["--extra-loss", str(args.extra_loss)]
    if args.snr_jitter:
        extra.append("--snr-jitter")
    if args.snr_jitter_default_sd != M.SNR_JITTER_DEFAULT_SD_DB:
        extra += ["--snr-jitter-default-sd", str(args.snr_jitter_default_sd)]
    if args.frame_trace:
        extra += ["--frame-trace", args.frame_trace]
    if args.frame_body_max != 168:
        extra += ["--frame-body-max", str(args.frame_body_max)]
    if args.client_base_mode != "develop":
        extra += ["--client-base-mode", args.client_base_mode]
    if args.rebroadcast_timing != "current":
        extra += ["--rebroadcast-timing", args.rebroadcast_timing]
    if args.opaque_hop_cost != "current":
        extra += ["--opaque-hop-cost", args.opaque_hop_cost]
    if args.zero_hop_relay != "current":
        extra += ["--zero-hop-relay", args.zero_hop_relay]
    if args.frame_ids_per_listing is not None:
        extra += ["--frame-ids-per-listing", str(args.frame_ids_per_listing)]
    if args.frame_ids_per_request is not None:
        extra += ["--frame-ids-per-request", str(args.frame_ids_per_request)]
    if args.length_loss_model != "sim":
        extra += ["--length-loss-model", args.length_loss_model]
    if args.steep_loss_tau_s != 2.0:
        extra += ["--steep-loss-tau-s", str(args.steep_loss_tau_s)]
    if args.steep_loss_exponent != 1.0:
        extra += ["--steep-loss-exponent", str(args.steep_loss_exponent)]
    if args.text_lengths_csv:
        extra += ["--text-lengths-csv", args.text_lengths_csv]
    if args.reorder_ms:
        extra += ["--reorder-ms", str(args.reorder_ms)]
    if args.clock_skew_ms:
        extra += ["--clock-skew-ms", str(args.clock_skew_ms)]
    if args.object_time != "rx":
        extra += ["--object-time", args.object_time]
    if args.retention_hours:
        extra += ["--retention-hours", args.retention_hours]
    if args.retention_rows is not None:
        extra += ["--retention-rows", str(args.retention_rows)]
    if args.window_hours:
        extra += ["--window-hours", str(args.window_hours)]
    if args.window_margin_s != 300.0:
        extra += ["--window-margin-s", str(args.window_margin_s)]
    if args.advert_interval_s is not None:
        extra += ["--advert-interval-s", str(args.advert_interval_s)]
    if args.sketch_capacity:
        extra += ["--sketch-capacity", str(args.sketch_capacity)]
    if args.pull_retry:
        extra.append("--pull-retry")
    if args.sfpp_relay_dedupe:
        extra.append("--sfpp-relay-dedupe")
    if args.sfpp_hop_by_reach:
        extra.append("--sfpp-hop-by-reach")
    if args.range_arm != "off":
        extra += ["--range-arm", args.range_arm]
    if args.fallback != "listing":
        extra += ["--fallback", args.fallback]
    if args.fallback_capacity:
        extra += ["--fallback-capacity", str(args.fallback_capacity)]
    if args.request_advert:
        extra.append("--request-advert")
    if args.reply_seq:
        extra.append("--reply-seq")
    if args.range_capacity != "32":
        extra += ["--range-capacity", args.range_capacity]
    if args.passive_bystander:
        extra += ["--passive-bystander", str(args.passive_bystander)]
    if args.advert_arm != "B":
        extra += ["--advert-arm", args.advert_arm]
    if args.window_exchange != "per-node":
        extra += ["--window-exchange", args.window_exchange]
    if str(args.advert_window_capacity) != "48":
        extra += ["--advert-window-capacity", str(args.advert_window_capacity)]
    if args.item_dedupe:
        extra.append("--item-dedupe")
    if args.shrink_on_loss:
        extra.append("--shrink-on-loss")
    if args.elapsed_windows:
        extra.append("--elapsed-windows")
    if args.wage:
        extra.append("--wage")
    if args.wage_tomb:
        extra.append("--wage-tomb")
    if args.wage_standard_tiers:
        extra += ["--wage-standard-tiers", args.wage_standard_tiers]
    if args.wage_window_hours != "from-retention":
        extra += ["--wage-window-hours", str(args.wage_window_hours)]
    if args.tomb_margin_s is not None:
        extra += ["--tomb-margin-s", str(args.tomb_margin_s)]
    if args.stamp_noise_s:
        extra += ["--stamp-noise-s", str(args.stamp_noise_s)]
    if args.joiner_after_h is not None:
        extra += ["--joiner-after-h", str(args.joiner_after_h)]
        if args.joiner_old_h != 24.0:
            extra += ["--joiner-old-h", str(args.joiner_old_h)]
        if args.joiner_past_w_h != 6.0:
            extra += ["--joiner-past-w-h", str(args.joiner_past_w_h)]
        if args.joiner_objects != 64:
            extra += ["--joiner-objects", str(args.joiner_objects)]
        if args.joiner_window_h != 24.0:
            extra += ["--joiner-window-h", str(args.joiner_window_h)]
        if args.joiner_retention_h is not None:
            extra += ["--joiner-retention-h", str(args.joiner_retention_h)]
    if args.passive_share != "0":
        extra += ["--passive-share", args.passive_share]
    if args.holdoff_adverts:
        extra += ["--holdoff-adverts", str(args.holdoff_adverts)]
    if args.window_summary != "off":
        extra += ["--window-summary", args.window_summary]
    if args.listen_only_archives:
        extra += ["--listen-only-archives", str(args.listen_only_archives)]
    if args.area:
        extra += ["--area", str(args.area)]
    if args.min_dist:
        extra += ["--min-dist", str(args.min_dist)]
    if args.change_adverts:
        extra.append("--change-adverts")
    if args.servers:
        extra += ["--servers", str(args.servers)]
    if args.topology:
        extra += ["--topology", args.topology]
    if not args.enum_advert_sketch:
        extra.append("--no-enum-advert-sketch")
    if args.capacity != 4:
        extra += ["--capacity", str(args.capacity)]
    if args.scratch_promotion != "on":
        extra += ["--scratch-promotion", args.scratch_promotion]
    if args.pacer_budget != "firmware":
        extra += ["--pacer-budget", args.pacer_budget]
    if args.pacer_interval_s is not None:
        extra += ["--pacer-interval-s", str(args.pacer_interval_s)]
    if args.coordination != "leaderless":
        extra += ["--coordination", args.coordination]
    if args.absent_busiest:
        extra.append("--absent-busiest")
    if args.provide_transport != "dm":
        extra += ["--provide-transport", args.provide_transport]
    if args.overhear_fraction != 1.0:
        extra += ["--overhear-fraction", str(args.overhear_fraction)]
    if args.bucket_slots:
        extra += ["--bucket-slots", str(args.bucket_slots)]
    if args.chain_scratch != "on":
        extra += ["--chain-scratch", args.chain_scratch]
    if args.chain_link_bytes:
        extra += ["--chain-link-bytes", str(args.chain_link_bytes)]
    if args.bucket_slots:
        extra += ["--bucket-slots", str(args.bucket_slots)]
    if args.chain_scratch != "on":
        extra += ["--chain-scratch", args.chain_scratch]
    if args.chain_link_bytes:
        extra += ["--chain-link-bytes", str(args.chain_link_bytes)]
    if args.advert_rotation != "round-robin":
        extra += ["--advert-rotation", args.advert_rotation]
    if args.busy_adverts != "firmware":
        extra += ["--busy-adverts", args.busy_adverts]
    if args.resend_missing_only:
        extra.append("--resend-missing-only")
    if args.overheard_recheck:
        extra.append("--overheard-recheck")
    if args.queue_busy_advert:
        extra.append("--queue-busy-advert")
    if args.no_d19_baseline:
        extra.append("--no-d19-baseline")
    if args.util_gate:
        extra.append("--util-gate")
    if args.mvp:
        extra.append("--mvp")
    if args.hole_ledger:
        extra.append("--hole-ledger")
    if args.retry_jitter:
        extra.append("--retry-jitter")
    if args.reply_hop_limit != "fixed":
        extra += ["--reply-hop-limit", args.reply_hop_limit]
    if args.window_aware_capacity is True:
        extra.append("--window-aware-capacity")
    elif args.window_aware_capacity is False:
        extra.append("--no-window-aware-capacity")
    if args.serve_once is not None:
        extra += ["--serve-once", args.serve_once]
    if args.serve_cooldown_s != 900.0:
        extra += ["--serve-cooldown-s", str(args.serve_cooldown_s)]
    if args.listing_cooldown_s != 900.0:
        extra += ["--listing-cooldown-s", str(args.listing_cooldown_s)]
    if args.advert_cadence != "fixed":
        extra += ["--advert-cadence", args.advert_cadence]
    if args.track_detection:
        extra.append("--track-detection")
    if args.baseline:
        extra.append("--baseline")
    roles = None
    if args.roles_from:
        with open(args.roles_from, encoding="utf-8") as handle:
            roles = json.load(handle).get("roles")
    kwargs = {}
    if args.hours is not None:
        kwargs["hours"] = args.hours
    if extra:
        kwargs["extra"] = extra
    if args.scenario in ("T2", "T6", "T17"):
        kwargs["n"] = args.n
    if args.scenario in ("T2", "T6", "T7"):
        kwargs["cadence"] = args.cadence
        if args.behind:
            kwargs["behind"] = args.behind
    if args.scenario == "T2" and args.behind:
        kwargs["behind"] = args.behind
    if (
        args.topology_file
        or args.replay_texts
        or args.away_archive is not None
        or args.away_h
        or args.region != "EU_868"
    ) and args.scenario != "T2":
        raise SystemExit("--topology-file, --replay-texts, --away-* and --region are T2 options")
    if args.no_absence and args.scenario not in ("T2", "T7"):
        raise SystemExit("--no-absence is a T2 and T7 option")
    if args.scenario == "T2":
        kwargs["region"] = args.region
        if args.no_absence:
            kwargs["no_absence"] = True
        if args.topology_file:
            kwargs["topology_file"] = args.topology_file
        if args.replay_texts:
            kwargs["replay_texts"] = args.replay_texts
        if args.away_archive is not None:
            kwargs["away_archive"] = args.away_archive
        if args.away_h:
            kwargs["away_h"] = args.away_h
    if args.scenario == "T16":
        kwargs["k"] = args.k
    if roles is not None:
        kwargs["roles"] = roles
    if args.calibration:
        kwargs["calibration"] = True
    if args.spacing is not None:
        kwargs["spacing_s"] = args.spacing
    if args.bench_load and args.scenario == "T7":
        kwargs["bench_load"] = True
    if args.preload_buckets:
        kwargs["preload_buckets"] = args.preload_buckets
    if args.preload_drop != 0.0:
        extra += ["--preload-drop", str(args.preload_drop)]
    if args.return_after_h is not None and args.scenario == "T2":
        kwargs["return_after_h"] = args.return_after_h
    if args.return_at_h is not None and args.scenario == "T2":
        kwargs["return_at_h"] = args.return_at_h
    if args.text_span_h is not None and args.scenario == "T2":
        kwargs["text_span_h"] = args.text_span_h
    if args.second_absence_after_h is not None and args.scenario == "T2":
        kwargs["second_absence_after_h"] = args.second_absence_after_h
        kwargs["second_absence_hours"] = args.second_absence_hours
        kwargs["second_n"] = args.second_n
    if args.joiner_after_h is not None and args.scenario == "T2":
        kwargs["joiner_after_h"] = args.joiner_after_h
        kwargs["joiner_old_h"] = args.joiner_old_h
        kwargs["joiner_past_w_h"] = args.joiner_past_w_h
        kwargs["joiner_objects"] = args.joiner_objects
        kwargs["joiner_window_h"] = args.joiner_window_h
        if args.joiner_retention_h is not None:
            kwargs["joiner_retention_h"] = args.joiner_retention_h
        if args.joiner_edge_h:
            kwargs["joiner_edge_h"] = args.joiner_edge_h
    if (args.no_outages or args.no_absence) and args.scenario == "T7":
        kwargs["outages"] = False
    global _FIRST_HELD_OUT
    if args.first_held_out == "auto":
        if not args.out:
            raise SystemExit("--first-held-out auto needs --out")
        _FIRST_HELD_OUT = str(Path(args.out).with_suffix("")) + ".firstheld.json.gz"
    else:
        _FIRST_HELD_OUT = args.first_held_out
    # Cells build Campaign directly, so campaign.main()'s native decoder switch never ran here.
    result = SCENARIOS[args.scenario](
        arm=args.arm, preset=args.preset, seed=args.seed, **kwargs
    )
    result["decoder"] = decoder
    result["calibration"] = bool(args.calibration)
    result["preload_buckets"] = args.preload_buckets
    result["chain_scratch"] = args.chain_scratch
    result["chain_link_bytes"] = args.chain_link_bytes
    if args.out:
        result["cell"] = Path(args.out).stem
    text = json.dumps(result, indent=2, sort_keys=True)
    if args.out:
        tmp = f"{args.out}.tmp.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(tmp, args.out)
    print(text)
    if result.get("invalid"):
        print(
            f"invalid run: {result.get('invalid_reason', 'code stamp mismatch')}",
            file=sys.stderr,
        )
        raise SystemExit(75)


if __name__ == "__main__":
    main()
