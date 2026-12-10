"""What a run says about coverage, repair and cost.

Two readers share one set of definitions. `live_fields(campaign)` reads a finished campaign and
returns the `scorecard` section a bench result carries. `python -m sfpp.scorecard stored DIR`
reads results already on disk (and the event trace beside them, when there is one) and prints the
same figures for cells that predate that section.

Everything here is output only. It reads what the run recorded and never feeds a decision a node
makes. A figure that needs something the run did not record is None, never a guess.

Vocabulary. The scored texts are the texts the scenario composed, preloaded objects left out. A
node holds a text when it is in the archive's store (an archive) or heard by the node (any other
node). Archives are the nodes running the protocol, or in a run with it switched off the nodes it
would have run on. A node's path to a text is how it first came by it: `live` (heard on the air),
`own` (composed at that archive), `promoted` (moved out of scratch), `requested` (a frame sent to
that node in reply to its request) or `overheard` (a frame sent to someone else).
"""

import argparse
import glob
import json
import math
import os
import statistics
import sys

from . import utilgate as UG
from .sketchindex import BUCKET_OBJECTS

# What the firmware's send gate compares against for SF++ traffic: channel utilisation under 25%
# for adverts and exchange starts and under 40% for any send, and the last hour's TX under half
# the region duty cycle.
GATE_POLITE_CHANNEL_PERCENT = UG.POLITE_CHANNEL_PERCENT
GATE_CHANNEL_PERCENT = UG.CHANNEL_PERCENT
GATE_DUTY_SHARE = UG.DUTY_SHARE

PATHS = ("live", "own", "promoted", "requested", "overheard")
HEARD_ON_AIR = ("live", "own", "promoted")


def percentile(values, q):
    """Nearest rank, `v[int(q * (n - 1))]`: the rule the campaign report's distributions use."""
    ordered = sorted(values)
    if not ordered:
        return None
    return ordered[min(len(ordered) - 1, int(q * (len(ordered) - 1)))]


def dist(values, places=4):
    """Min, p10, median, mean, p90, max of a list, or None when it is empty."""
    values = [v for v in values if v is not None]
    if not values:
        return None
    ordered = sorted(values)
    return {
        "n": len(ordered),
        "min": round(ordered[0], places),
        "p10": round(percentile(ordered, 0.10), places),
        "median": round(statistics.median(ordered), places),
        "mean": round(statistics.mean(ordered), places),
        "p90": round(percentile(ordered, 0.90), places),
        "max": round(ordered[-1], places),
    }


def spread(values):
    """Mean, standard deviation, coefficient of variation, min and max over seeds."""
    clean = [v for v in values if v is not None]
    if not clean:
        return None
    mean = statistics.mean(clean)
    sd = statistics.stdev(clean) if len(clean) > 1 else 0.0
    return {
        "n": len(clean),
        "mean": mean,
        "sd": sd,
        "cv": (sd / mean) if mean else None,
        "min": min(clean),
        "max": max(clean),
    }


def _share(count, total, places=4):
    return round(count / total, places) if total else None


def _share_or_none(values, reduce):
    """Apply a reducer to a possibly empty list of shares, rounded, or None."""
    return round(reduce(values), 4) if values else None


# ---- a plain-data view of a finished run ---------------------------------------------------------


def view_from_campaign(c):
    """Everything the figures need, copied out of a finished campaign into plain data."""
    objects = c.generator.objects
    preload = c.preload_hashes
    scored = [h for h in dict.fromkeys(c.generator.text_order) if h not in preload]
    nodes = len(c.mesh.nodes)
    archives = sorted(c.servers) or sorted(c.designated)
    archive_set = set(archives)
    if c.servers:
        final_held = {a: set(c.servers[a].held) for a in archives}
    else:
        final_held = {a: set(c.heard_text[a]) for a in archives}
    ordinary = [i for i in range(nodes) if i not in archive_set]
    filing = (
        set(c.overhear_nodes())
        if hasattr(c, "overhear_nodes")
        else set(ordinary)
    )
    return {
        "scored": scored,
        "compose_ms": {h: float(objects[h].rx_time) for h in scored},
        "sender": {h: objects[h].sender for h in scored},
        "nodes": nodes,
        "archives": archives,
        "ordinary": ordinary,
        "overhear_nodes": filing,
        "running": bool(c.servers),
        "first_held": c.first_held,
        "final_held": final_held,
        "live": {a: set(c.live_text[a]) for a in archives},
        "heard": {i: set(c.heard_text[i]) for i in ordinary},
        "outages": [
            [(down, up) for down, up in log] for log in c.mesh.outage_log
        ],
        "duration_ms": float(c.duration_ms),
        "end_ms": float(c.mesh.now),
        "returns": list(c.session_returns),
        "class_returns": {
            kind: list(rows) for kind, rows in getattr(c, "class_returns", {}).items()
        },
        "class_first_held": {
            kind: proxy.first_held
            for kind, proxy in getattr(c, "class_campaigns", {}).items()
        },
        "hops_to_archive": c.mesh.hops_from(archives) if archives else {},
        "archive_reach": {
            a: set(c.mesh.hops_from([a])) for a in archives
        } if archives else {},
        "preload": set(c.preload_hashes),
        "preload_initial": {
            a: set(row) for a, row in getattr(c, "preload_initial_held", {}).items()
        },
        "preload_repairable": {
            a: set(row) for a, row in getattr(c, "preload_repairable", {}).items()
        },
        "preload_dropped": dict(getattr(c, "preload_dropped", {})),
    }


def _offline_at(outages, when_ms):
    for down, up in outages:
        if down <= when_ms and (up is None or when_ms < up):
            return True
    return False


def _outage_end_at(outages, when_ms):
    """False when the node was on the air at that time, else when the outage ended (None: never)."""
    for down, up in outages:
        if down <= when_ms and (up is None or when_ms < up):
            return up
    return False


def _offline_ms(outages, end_ms):
    total = 0.0
    for down, up in outages:
        stop = end_ms if up is None else min(up, end_ms)
        if stop > down:
            total += stop - down
    return total


# ---- coverage ------------------------------------------------------------------------------------


def archive_coverage(view):
    """Per archive, what it heard on the air and what it holds at the end, over the scored texts.

    The denominator is the scored texts alone: the preloaded objects every archive starts with
    are not counted. The ceiling is the share of scored texts held by at least one archive at the
    end, which no repair between archives can exceed.
    """
    scored = view["scored"]
    if not scored or not view["archives"]:
        return None
    scored_set = set(scored)
    total = len(scored)
    per = {}
    union = set()
    held_shares, live_shares = [], []
    for a in view["archives"]:
        held = view["final_held"][a] & scored_set
        live = view["live"][a] & scored_set
        union |= held
        own = sum(
            1
            for h, (_, path) in view["first_held"].get(a, {}).items()
            if path == "own" and h in scored_set
        )
        per[str(a)] = {
            "live_texts": len(live),
            "held_texts": len(held),
            "own_texts": own,
            "live_share": _share(len(live), total),
            "held_share": _share(len(held), total),
            "offline_s": round(
                _offline_ms(view["outages"][a], view["duration_ms"]) / 1000.0, 1
            ),
        }
        held_shares.append(len(held) / total)
        live_shares.append(len(live) / total)
    return {
        "texts": total,
        "protocol_running": view["running"],
        "archives": per,
        "live": dist(live_shares),
        "held": dist(held_shares),
        "ceiling": _share(len(union), total),
        "in_no_archive": total - len(union),
    }


def ordinary_coverage(view):
    """Per node that is not an archive, how many scored texts it holds and by which path.

    Reported over every ordinary node, over those online for at least half the run (a node that
    was away most of the run could not have heard much) and over those with a link path to some
    archive (a node the topology leaves isolated hears nothing whatever the protocol does), with
    the online-half cut split again by whether the node runs the overhearing logic. The per-node
    vectors let a reader cut them by distance to an archive or any other way.

    The possible set of a reachable node is what it could hold at all: the scored texts any archive
    it can reach holds at the end, plus the texts it heard live. `held_share_possible` is the held
    share over that set, so an unreachable text no longer dilutes the coverage figure.
    """
    scored = view["scored"]
    if not scored or not view["ordinary"]:
        return None
    scored_set = set(scored)
    total = len(scored)
    duration = view["duration_ms"]
    nodes = view["ordinary"]
    archives = view["archives"]
    archive_reach = view.get("archive_reach") or {}
    holders = {node: [] for node in nodes}
    for a in archives:
        for node in archive_reach.get(a, ()):  # archive a's reach set: a holds for these nodes
            if node in holders:
                holders[node].append(a)
    filing = (
        set(view["overhear_nodes"])
        if view.get("overhear_nodes") is not None
        else set(nodes)
    )
    live, overheard, requested, offline, hops, held_counts = [], [], [], [], [], []
    share_all, share_online, share_reachable = [], [], []
    share_possible = []
    possible_counts, held_possible_counts, possible_shares = [], [], []
    filing_online, not_filing_online = [], []
    lags_by_path = {"overheard": [], "requested": []}
    first_any = _first_any(view)
    for node in nodes:
        rows = view["first_held"].get(node, {})
        counts = {"live": 0, "overheard": 0, "requested": 0}
        live_hashes = set()
        for h, (t, path) in rows.items():
            if h not in scored_set:
                continue
            counts[path if path in counts else "live"] += 1
            if path == "live":
                live_hashes.add(h)
            if path in lags_by_path and h in first_any:
                lags_by_path[path].append((t - first_any[h]) / 1000.0)
        held_set = view["heard"][node] & scored_set
        held = len(held_set)
        off = _offline_ms(view["outages"][node], duration)
        live.append(counts["live"])
        overheard.append(counts["overheard"])
        requested.append(counts["requested"])
        held_counts.append(held)
        offline.append(round(off / 1000.0, 1))
        hops.append(view["hops_to_archive"].get(node))
        share = held / total
        share_all.append(share)
        online = off <= duration / 2.0
        if online:
            share_online.append(share)
            (filing_online if node in filing else not_filing_online).append(share)
        if hops[-1] is not None:
            share_reachable.append(share)
            targets = holders[node] if archive_reach else archives
            possible = set(live_hashes)
            for a in targets:
                possible |= view["final_held"].get(a, set()) & scored_set
            possible_count = len(possible)
            held_possible = len(held_set & possible)
            possible_counts.append(possible_count)
            held_possible_counts.append(held_possible)
            if possible_count:
                possible_share = held_possible / possible_count
                share_possible.append(possible_share)
                possible_shares.append(possible_share)
            else:
                possible_shares.append(None)
        else:
            possible_counts.append(None)
            held_possible_counts.append(None)
            possible_shares.append(None)
    return {
        "texts": total,
        "nodes": len(nodes),
        "duration_s": round(duration / 1000.0, 1),
        "held_share_all": dist(share_all),
        "held_share_online_half": dist(share_online),
        "held_share_online_half_filing": dist(filing_online),
        "held_share_online_half_not_filing": dist(not_filing_online),
        "held_share_reachable": dist(share_reachable),
        "held_share_possible": dist(share_possible),
        "nodes_possible": len(share_possible),
        "nodes_unreachable": sum(1 for h in hops if h is None),
        "nodes_holding_none": sum(1 for s in share_all if s == 0),
        "nodes_running_overhear_logic": sum(1 for node in nodes if node in filing),
        "nodes_filing_overheard": sum(1 for n in overheard if n > 0),
        "texts_by_path": {
            "live": sum(live),
            "overheard": sum(overheard),
            "requested": sum(requested),
        },
        "overheard_lag_s": dist(lags_by_path["overheard"], 1),
        "requested_lag_s": dist(lags_by_path["requested"], 1),
        "per_node": {
            "node": nodes,
            "live": live,
            "overheard": overheard,
            "requested": requested,
            "held": held_counts,
            "offline_s": offline,
            "hops_to_archive": hops,
            "possible": possible_counts,
            "held_possible": held_possible_counts,
            "held_share_possible": possible_shares,
            "files_overheard": [node in filing for node in nodes],
            "node_texts": {
                "unit": "node-texts",
                "live": sum(live),
                "overheard": sum(overheard),
                "requested": sum(requested),
                "nodes_filing_overheard": sum(1 for n in overheard if n > 0),
            },
        },
    }


def _first_any(view):
    """The first time any archive held each scored text."""
    scored = set(view["scored"])
    out = {}
    rows = view["first_held"]
    for a in view["archives"]:
        for h, (t, _) in rows.get(a, {}).items():
            if h not in scored:
                continue
            if h in out:
                if t < out[h]:
                    out[h] = t
            else:
                out[h] = t
    return out


# ---- repair --------------------------------------------------------------------------------------


def _lag_group(lags, unrepaired_pairs, pairs, end_ms):
    """Summary of one group of (archive, text) holes. `pairs` lists (first_any_ms, lag_ms or None)."""
    out = {
        "pairs": len(pairs),
        "repaired": len(lags),
        "unrepaired": unrepaired_pairs,
        "p50_s": None,
        "p90_s": None,
        "p99_s": None,
        "max_s": None,
    }
    if lags:
        seconds = sorted(v / 1000.0 for v in lags)
        out["p50_s"] = round(percentile(seconds, 0.50), 1)
        out["p90_s"] = round(percentile(seconds, 0.90), 1)
        out["p99_s"] = round(percentile(seconds, 0.99), 1)
        out["max_s"] = round(seconds[-1], 1)
    for label, horizon_ms in (("missing_after_1h", 3600_000.0), ("missing_after_6h", 6 * 3600_000.0)):
        judged = [p for p in pairs if p[0] + horizon_ms <= end_ms]
        late = [p for p in judged if p[1] is None or p[1] > horizon_ms]
        out[label] = _share(len(late), len(judged))
        out[label + "_of"] = len(judged)
    return out


def repair_lag(view):
    """How long an archive that did not hear a text on the air waited to hold it.

    For each archive and scored text the archive did not hear live or compose itself, the lag is
    the time from the text first being held by any archive to this archive holding it. A hole is
    a packet hole when the archive was on the air when the text was composed, and a session hole
    when it was away; both are timed from the first time any archive held the text, as the metric
    defines it. Archives that never got the text count as unrepaired; the shares still missing
    after one and six hours judge only holes old enough to be judged by the run's end.
    """
    archives = view["archives"]
    scored = view["scored"]
    if not scored or not archives:
        return None
    first_any = _first_any(view)
    end_ms = view["duration_ms"]
    lag_lists = {"packet": [], "session": []}
    unrepaired = {"packet": 0, "session": 0}
    pair_lists = {"packet": [], "session": []}
    for a in archives:
        rows = view["first_held"].get(a, {})
        held = view["final_held"][a]
        for h in scored:
            if h not in first_any:
                continue
            row = rows.get(h)
            if row is not None and row[1] in HEARD_ON_AIR:
                continue
            away_until = _outage_end_at(view["outages"][a], view["compose_ms"][h])
            kind = "packet" if away_until is False else "session"
            if row is None and h in held:
                continue  # held without a record: not a hole whose lag can be read
            if kind == "session" and away_until is None:
                continue  # still away at the end of the run: not judged
            # Both kinds wait from the text first being held by any archive. The metric does not carve
            # the outage out of a session hole's lag; M13 is the catch-up timing that starts at
            # the return.
            start = first_any[h]
            if row is None:
                unrepaired[kind] += 1
                pair_lists[kind].append((start, None))
            else:
                lag = row[0] - start
                lag_lists[kind].append(lag)
                pair_lists[kind].append((start, lag))
    return {
        kind: _lag_group(lag_lists[kind], unrepaired[kind], pair_lists[kind], end_ms)
        for kind in ("packet", "session")
    }


def archive_backlog(view, step_ms=300_000.0):
    """Each archive's backlog over the run: the scored texts an online archive holds that it does not.

    Sampled every `step_ms`, leaving out the times the archive was away and counting only the
    archives online at that sample, as the metric defines the union. Read from the times each
    archive first held each scored text, so it needs no trace and no preloaded object.
    """
    archives = view["archives"]
    scored = view["scored"]
    if not scored or not archives:
        return None
    duration = view["duration_ms"]
    grid = []
    t = step_ms
    while t <= duration:
        grid.append(t)
        t += step_ms
    scored_set = set(scored)
    held_times = {
        a: sorted(
            (t, h)
            for h, (t, _) in view["first_held"].get(a, {}).items()
            if h in scored_set
        )
        for a in archives
    }
    out = {}
    for a in archives:
        series = []
        for when in grid:
            if _offline_at(view["outages"][a], when):
                continue
            online = [
                b for b in archives if not _offline_at(view["outages"][b], when)
            ]
            target = set()
            for b in online:
                for held_at, h in held_times[b]:
                    if held_at > when:
                        break
                    target.add(h)
            own = {h for held_at, h in held_times[a] if held_at <= when}
            series.append(len(target - own))
        if not series:
            out[str(a)] = None
            continue
        out[str(a)] = {
            "mean": round(statistics.mean(series), 2),
            "p90": percentile(series, 0.90),
            "max": max(series),
            "end": series[-1],
            "samples": len(series),
        }
    return {"step_s": step_ms / 1000.0, "archives": out}


def history_repair(view, step_ms=3_600_000.0):
    """The damaged warm start repaired on its own: preload held over the repairable set, by time.

    The preloaded objects are not scored texts, so this block is the only place their repair is
    measured. Each archive's repairable set was fixed when the run started: the objects it held
    plus the objects any archive reachable from it held, so every hole in it has a reachable peer
    holding what is missing. `series` reports the held count and share at the start, every
    `step_s` thereafter, and at the run's end. The end figure also reads the store directly, so a
    repaired object the first-held record missed cannot read as still missing.
    """
    preload = set(view.get("preload") or ())
    archives = view["archives"]
    initial = view.get("preload_initial") or {}
    repairable_sets = view.get("preload_repairable") or {}
    if not preload or not archives or not initial:
        return None
    duration = view["duration_ms"]
    grid = [0.0]
    t = step_ms
    while t < duration:
        grid.append(t)
        t += step_ms
    if duration > grid[-1]:
        grid.append(duration)
    per = {}
    end_shares = []
    for a in archives:
        repairable = repairable_sets.get(a) or set(initial.get(a) or ())
        if not repairable:
            per[str(a)] = None
            continue
        own = set(initial.get(a) or ())
        dropped = repairable - own
        rows = view["first_held"].get(a, {})
        repaired_at = {
            h: rows[h][0]
            for h in dropped
            if h in rows
        }
        held_end = set(view["final_held"].get(a) or ()) & repairable
        series = []
        for when in grid:
            if when >= duration:
                held = held_end
            else:
                held = own | {
                    h for h, at in repaired_at.items() if at <= when
                }
                held &= repairable
            series.append(
                {
                    "t_s": round(when / 1000.0, 1),
                    "held": len(held),
                    "share": _share(len(held), len(repairable)),
                }
            )
        share_end = _share(len(held_end), len(repairable))
        per[str(a)] = {
            "repairable": len(repairable),
            "initial_held": len(own),
            "dropped": len(dropped),
            "held_end": len(held_end),
            "share_end": share_end,
            "series": series,
        }
        end_shares.append(share_end)
    return {
        "objects": len(preload),
        "step_s": step_ms / 1000.0,
        "archives": per,
        "share_end": dist(end_shares),
    }


# ---- sessions ------------------------------------------------------------------------------------


def session_catchup(view):
    """For each registered return of an archive, how fast it caught up on what it could get.

    The recoverable set is fixed at the return: the scored texts some other archive on the air held
    and the returning archive did not. `tau_50`, `tau_90` and `tau_100` are the seconds from the
    return until the archive held half, 90% and all of that set; None means the run ended first.
    Texts that arrive after the return do not enter the set.
    """
    out = []
    for item in view["returns"]:
        archive = item["archive"]
        t_return = item["t_return_ms"]
        recoverable = item["recoverable"]
        rows = view["first_held"].get(archive, {})
        waits = sorted(
            rows[h][0] - t_return
            for h in recoverable
            if h in rows and rows[h][0] >= t_return
        )
        size = len(recoverable)
        entry = {
            "archive": archive,
            "t_return_s": round(t_return / 1000.0, 1),
            "recoverable": size,
            "missed": item.get("missed"),
            "held_by_end": len(waits),
        }
        for label, share in (("tau_50_s", 0.5), ("tau_90_s", 0.9), ("tau_100_s", 1.0)):
            need = math.ceil(share * size - 1e-9)
            if size == 0:
                entry[label] = None
            elif len(waits) >= need:
                entry[label] = round(waits[need - 1] / 1000.0, 1)
            else:
                entry[label] = None
        entry["censored"] = size > 0 and entry["tau_100_s"] is None
        out.append(entry)
    return out


def class_session_catchup(view):
    """`session_catchup` per archived non-text class, from the same first-held times."""
    out = {}
    for kind, returns in (view.get("class_returns") or {}).items():
        part = dict(view)
        part["returns"] = returns
        part["first_held"] = (view.get("class_first_held") or {}).get(kind, {})
        out[kind] = session_catchup(part)
    return out


def register_return(c, archive):
    """Note that an archive is about to return, and what it can and cannot recover.

    Call just before the archive comes back on the air. Reads sets and changes nothing.
    """
    scored = [h for h in dict.fromkeys(c.generator.text_order) if h not in c.preload_hashes]
    held = c.servers[archive].held
    others = set()
    for index, server in c.servers.items():
        if index != archive and index not in c.absent_servers:
            others.update(server.held)
    missed = [h for h in scored if h not in held]
    recoverable = [h for h in missed if h in others]
    c.session_returns.append(
        {
            "archive": archive,
            "t_return_ms": float(c.mesh.now),
            "missed": len(missed),
            "recoverable": recoverable,
        }
    )
    # The same registration for each archived non-text class: a class arm's M13 is its own set.
    for kind, order in getattr(c.generator, "class_order", {}).items():
        if kind == "text":
            continue
        scored = [h for h in dict.fromkeys(order) if h not in c.preload_hashes]
        missed = [h for h in scored if h not in held]
        recoverable = [h for h in missed if h in others]
        c.class_returns.setdefault(kind, []).append(
            {
                "archive": archive,
                "t_return_ms": float(c.mesh.now),
                "missed": len(missed),
                "recoverable": recoverable,
            }
        )


# ---- cost ----------------------------------------------------------------------------------------


def node_cost(view, samples):
    """Per node peak and mean TX share of the last hour, channel utilisation, and the gate.

    `samples` carries the per-node 30 s samples the run took (`chutil`, `tx`), the airtime per
    node (`tx_ms`, `sfpp_tx_ms`), refused sends (`duty_blocked`) and the region's duty cycle. The
    shares of samples at or over a threshold are the share of the run a gate set at that threshold
    would have been closed.
    """
    nodes = view["nodes"]
    chutil = samples["chutil"]
    tx = samples["tx"]
    duty = samples.get("duty_cycle_percent")
    gate_tx = None if duty is None or duty >= 100.0 else duty * GATE_DUTY_SHARE
    per = {
        key: []
        for key in (
            "tx_mean",
            "tx_peak",
            "tx_ge_gate_share",
            "tx_ge_cap_share",
            "chutil_mean",
            "chutil_p90",
            "chutil_peak",
            "chutil_ge_polite_share",
            "chutil_ge_max_share",
            "polite_closed_share",
            "send_closed_share",
        )
    }
    duty_nodes = samples.get("duty_by_node") or [duty] * nodes
    for node in range(nodes):
        t_series = tx[node] if node < len(tx) else []
        c_series = chutil[node] if node < len(chutil) else []
        duty_node = duty_nodes[node] if node < len(duty_nodes) else duty
        per["tx_mean"].append(round(statistics.mean(t_series), 3) if t_series else None)
        per["tx_peak"].append(round(max(t_series), 3) if t_series else None)
        per["tx_ge_gate_share"].append(
            _share(sum(1 for v in t_series if v >= gate_tx), len(t_series))
            if t_series and gate_tx is not None
            else None
        )
        per["tx_ge_cap_share"].append(
            _share(sum(1 for v in t_series if v >= duty), len(t_series))
            if t_series and duty is not None
            else None
        )
        per["chutil_mean"].append(round(statistics.mean(c_series), 3) if c_series else None)
        per["chutil_p90"].append(
            round(percentile(c_series, 0.90), 3) if c_series else None
        )
        per["chutil_peak"].append(round(max(c_series), 3) if c_series else None)
        per["chutil_ge_polite_share"].append(
            _share(sum(1 for v in c_series if v >= GATE_POLITE_CHANNEL_PERCENT), len(c_series))
            if c_series
            else None
        )
        per["chutil_ge_max_share"].append(
            _share(sum(1 for v in c_series if v >= GATE_CHANNEL_PERCENT), len(c_series))
            if c_series
            else None
        )
        per["polite_closed_share"].append(
            UG.closed_share(c_series, t_series, True, duty_node)
        )
        per["send_closed_share"].append(
            UG.closed_share(c_series, t_series, False, duty_node)
        )
    per["main_tx_s"] = [round(v / 1000.0, 1) for v in samples["tx_ms"]]
    per["sfpp_tx_s"] = [round(v / 1000.0, 1) for v in samples["sfpp_tx_ms"]]
    per["duty_blocked"] = list(samples["duty_blocked"])

    def over(values, limit):
        return sum(1 for v in values if v is not None and limit is not None and v >= limit)

    archive_set = set(view["archives"])
    tx_peaks = per["tx_peak"]
    hottest = max(range(nodes), key=lambda n: (tx_peaks[n] or 0.0, -n)) if nodes else None
    total_s = sum(per["main_tx_s"])
    sfpp_s = sum(per["sfpp_tx_s"])
    top = sorted(range(nodes), key=lambda n: (-per["sfpp_tx_s"][n], n))[:5]
    polite_archive = [
        per["polite_closed_share"][n]
        for n in sorted(archive_set)
        if n < nodes and per["polite_closed_share"][n] is not None
    ]
    send_archive = [
        per["send_closed_share"][n]
        for n in sorted(archive_set)
        if n < nodes and per["send_closed_share"][n] is not None
    ]
    summary = {
        "tx_peak_max": None if hottest is None else tx_peaks[hottest],
        "tx_peak_max_node": hottest,
        "nodes_tx_peak_ge_gate": over(tx_peaks, gate_tx),
        "nodes_tx_peak_ge_cap": over(tx_peaks, duty),
        "chutil_p90_max": max((v for v in per["chutil_p90"] if v is not None), default=None),
        "chutil_peak_max": max((v for v in per["chutil_peak"] if v is not None), default=None),
        "nodes_chutil_p90_ge_polite": over(per["chutil_p90"], GATE_POLITE_CHANNEL_PERCENT),
        "nodes_chutil_p90_ge_max": over(per["chutil_p90"], GATE_CHANNEL_PERCENT),
        "duty_blocked_total": sum(per["duty_blocked"]),
        "polite_closed_mean": _share_or_none(
            [v for v in per["polite_closed_share"] if v is not None], statistics.mean
        ),
        "send_closed_mean": _share_or_none(
            [v for v in per["send_closed_share"] if v is not None], statistics.mean
        ),
        "polite_closed_max": _share_or_none(
            [v for v in per["polite_closed_share"] if v is not None], max
        ),
        "send_closed_max": _share_or_none(
            [v for v in per["send_closed_share"] if v is not None], max
        ),
        "polite_closed_archive_mean": _share_or_none(polite_archive, statistics.mean),
        "send_closed_archive_mean": _share_or_none(send_archive, statistics.mean),
        "polite_closed_archive_max": _share_or_none(polite_archive, max),
        "send_closed_archive_max": _share_or_none(send_archive, max),
        "archive_nodes": len(archive_set),
        "sfpp_share_of_airtime": _share(sfpp_s, total_s),
        "top_sfpp_senders": [
            {
                "node": n,
                "sfpp_tx_s": per["sfpp_tx_s"][n],
                "sfpp_share": _share(per["sfpp_tx_s"][n], per["main_tx_s"][n]),
                "archive": n in archive_set,
                "tx_peak": tx_peaks[n],
            }
            for n in top
        ],
    }
    return {
        "samples_every_s": samples.get("every_s", 30.0),
        "gate": {
            "polite_channel_percent": GATE_POLITE_CHANNEL_PERCENT,
            "channel_percent": GATE_CHANNEL_PERCENT,
            "tx_percent": gate_tx,
            "duty_cycle_percent": duty,
        },
        "summary": summary,
        "per_node": per,
    }


def transmission_counting(view, records, duplicate_serves=0):
    """Each SF++ transmission once, never per receiver, and SF++ copies per distinct text.

    A text frame is `useful` when at least one node filed a new scored text from that very
    transmission, `redundant` when none did, and `relay` when the mesh forwarded a copy of someone
    else's frame (the relay bucket takes precedence, so the three do not overlap). A frame that
    only recovered a preloaded object is not useful work on the scored texts and is counted in
    `preload_useful_frames` beside the redundant bucket. Frames that carry no text (adverts,
    requests, listings) are counted as `no_text` and named by kind. Copies are counted only for
    item frames, which carry one text whole: a coded frame recovers several at once, so a
    per-text copy count is not defined for it.
    """
    scored = set(view["scored"])
    ordered = sorted(records.values(), key=lambda r: (r["t"], r["uid"]))
    order = {rec["uid"]: i for i, rec in enumerate(ordered)}
    counts = {"useful": 0, "redundant": 0, "relay": 0, "no_text": 0}
    by_kind = {}
    carrying = {}
    delivered = {}
    preload_useful = 0
    total_airtime = 0.0
    for rec in ordered:
        air = max(0.0, rec["end"] - rec["t"]) / 1000.0
        total_airtime += air
        row = by_kind.setdefault(
            rec["kind"],
            {"frames": 0, "airtime_s": 0.0, "useful": 0, "redundant": 0, "relay": 0, "no_text": 0},
        )
        row["frames"] += 1
        row["airtime_s"] += air
        text_frame = rec["kind"] in ("sr:item_frame", "sr:coded")
        if not text_frame:
            bucket = "no_text"
        elif rec["relay"]:
            bucket = "relay"
        elif any(h in scored for _node, h, _path in rec["new"]):
            bucket = "useful"
        else:
            bucket = "redundant"
            if rec["new"]:
                preload_useful += 1
        counts[bucket] += 1
        row[bucket] += 1
        if rec["kind"] == "sr:item_frame" and rec["texts"]:
            for h in dict.fromkeys(rec["texts"]):
                if h in scored:
                    carrying.setdefault(h, []).append(rec["uid"])
                    delivered.setdefault(h, None)
        for _node, h, _path in rec["new"]:
            if h in scored and delivered.get(h) is None:
                delivered[h] = rec["uid"]
    copies, never = [], []
    for h in view["scored"]:
        uids = carrying.get(h)
        if not uids:
            continue
        first = delivered.get(h)
        if first is None:
            never.append(len(uids))
            continue
        copies.append(sum(1 for uid in uids if order[uid] > order[first]))
    copies_dist = dist(copies, 2) or {
        "n": 0,
        "min": None,
        "p10": None,
        "median": None,
        "mean": None,
        "p90": None,
        "max": None,
    }
    copies_dist["total"] = sum(copies)
    copies_dist["per_text"] = copies
    return {
        "total": len(ordered),
        "text_frames": len(ordered) - counts["no_text"],
        "preload_useful_frames": preload_useful,
        "duplicate_serves": int(duplicate_serves or 0),
        **counts,
        "by_kind": {
            kind: {
                **row,
                "airtime_s": round(row["airtime_s"], 1),
            }
            for kind, row in sorted(by_kind.items())
        },
        "airtime_s": round(total_airtime, 1),
        "texts_carried": len(carrying),
        "texts_delivered": sum(1 for h, uid in delivered.items() if uid is not None),
        "copies_after_first": copies_dist,
        "never_delivered_texts": len(never),
        "never_delivered_transmissions": sum(never),
    }


def overhearing_bonus(view):
    """M14, in distinct texts: what ordinary nodes got from SF++ frames they did not ask for.

    A text counts once when at least one ordinary node lacking it filed it from an overheard SF++
    frame; `nodes_per_text` is the distribution of how many such nodes each text reached. Lags run
    from the original send to the filing. Requested texts are M1's R1/R2 path, not M14, and are
    reported only as a count beside the metric. Reported as an upper bound until the share of
    ordinary nodes that file overheard frames is modelled.
    """
    scored = set(view["scored"])
    ordinary = set(view["ordinary"])
    nodes_by_text = {}
    requested = set()
    lags = []
    for node in ordinary:
        for h, (t, path) in view["first_held"].get(node, {}).items():
            if h not in scored:
                continue
            if path == "requested":
                requested.add(h)
                continue
            if path != "overheard":
                continue
            nodes_by_text.setdefault(h, set()).add(node)
            lags.append((t - view["compose_ms"][h]) / 1000.0)
    reached = [len(nodes) for nodes in nodes_by_text.values()]
    return {
        "unit": "distinct-texts",
        "upper_bound": True,
        "texts_reached": len(nodes_by_text),
        "texts_reached_overheard": len(nodes_by_text),
        "texts_reached_requested": len(requested),
        "nodes_per_text": dist(reached, 2),
        "lag_s": dist(lags, 1),
        "overheard_lag_s": dist(lags, 1),
    }


def airtime_by_node(view, samples, kinds, phases, preset):
    """M21: per node, SF++ airtime by channel and by preset, one bucket each today.

    The simulator models one channel and one preset, so both splits equal the per-node SF++ airtime.
    The by-kind and phase figures stay beside them for M3. The old main/catch-up ledger is gone:
    no catch-up preset or second radio is modelled.
    """
    sfpp_s = [round(v / 1000.0, 1) for v in samples["sfpp_tx_ms"]]
    all_s = [round(v / 1000.0, 1) for v in samples["tx_ms"]]

    def seconds(by_kind):
        return {
            str(kind): round(ms / 1000.0, 1)
            for kind, ms in sorted(by_kind.items(), key=lambda kv: str(kv[0]))
        }

    sfpp_kinds = {k: v for k, v in kinds.items() if str(k).startswith(("sr:", "chain:"))}
    out = {
        "channels": ["0"],
        "presets": [preset] if preset else [],
        "one_bucket": True,
        "per_node": {
            "node": list(range(len(sfpp_s))),
            "sfpp_s": sfpp_s,
            "all_s": all_s,
            "sfpp_by_channel_s": {"0": list(sfpp_s)},
            "sfpp_by_preset_s": {preset: list(sfpp_s)} if preset else {},
        },
        "by_kind_s": seconds(kinds),
        "sfpp_by_kind_s": seconds(sfpp_kinds),
    }
    edges = phases["edges_ms"]
    if edges:
        names = phases["names"]
        out["phases"] = {
            "names": names,
            "edges_s": [round(e / 1000.0, 1) for e in edges],
            "sfpp_by_kind_s": [
                seconds({k: v for k, v in by_kind.items() if str(k).startswith(("sr:", "chain:"))})
                for by_kind in phases["airtime_ms"]
            ],
            "sfpp_s": [
                round(
                    sum(v for k, v in by_kind.items() if str(k).startswith(("sr:", "chain:")))
                    / 1000.0,
                    1,
                )
                for by_kind in phases["airtime_ms"]
            ],
        }
    return out


# ---- the section a bench result carries ----------------------------------------------------------

MESH_COUNTER_KEYS = (
    "transmissions",
    "airtime_ms",
    "bytes_on_air",
    "duty_blocked_sends",
    "sends_while_offline",
    "queue_drops",
    "dropped_to_backoff_cap",
    "lost_to_collision",
    "lost_to_phy",
    "lost_to_half_duplex",
    "dropped_unsigned_strict",
    "nodes_taken_down",
    "nodes_brought_up",
)


def sfpp_load_share(hourly):
    """M18: SF++ airtime and bytes over all of them, over the run and in the busiest hour.

    Hours are the simulator's own clock-hour buckets, so the last one may be partial. The busiest
    hour is the one with the most airtime of any traffic, which is the load the gate and the duty
    cap actually see.
    """
    rows = []
    for hour in sorted(hourly or {}):
        value = hourly[hour]
        air = value.get("airtime_ms", 0.0) / 1000.0
        sfpp_air = value.get("sfpp_airtime_ms", 0.0) / 1000.0
        total_bytes = value.get("bytes", 0)
        sfpp_bytes = value.get("sfpp_bytes", 0)
        rows.append(
            {
                "start_h": hour,
                "airtime_s": round(air, 1),
                "sfpp_airtime_s": round(sfpp_air, 1),
                "airtime_share": _share(sfpp_air, air),
                "bytes": total_bytes,
                "sfpp_bytes": sfpp_bytes,
                "bytes_share": _share(sfpp_bytes, total_bytes),
            }
        )
    if not rows:
        return None
    total_air = sum(row["airtime_s"] for row in rows)
    total_sfpp_air = sum(row["sfpp_airtime_s"] for row in rows)
    total_bytes = sum(row["bytes"] for row in rows)
    total_sfpp_bytes = sum(row["sfpp_bytes"] for row in rows)
    busiest = max(rows, key=lambda row: (row["airtime_s"], -row["start_h"]))
    return {
        "run": {
            "airtime_s": round(total_air, 1),
            "sfpp_airtime_s": round(total_sfpp_air, 1),
            "airtime_share": _share(total_sfpp_air, total_air),
            "bytes": total_bytes,
            "sfpp_bytes": total_sfpp_bytes,
            "bytes_share": _share(total_sfpp_bytes, total_bytes),
        },
        "busiest_hour": busiest,
        "hours": rows,
    }


def samples_from_campaign(c):
    mesh = c.mesh
    hours = getattr(c.opts, "hours", None)
    hourly = dict(getattr(mesh, "hourly_load", {}))
    if hours is not None:
        # A packet landing exactly on the run's end boundary is not an hour of the run.
        hourly = {hour: value for hour, value in hourly.items() if hour < float(hours)}
    return {
        "chutil": c._util_samples,
        "tx": c._tx_util_samples,
        "tx_ms": mesh.tx_airtime_ms_by_node,
        "sfpp_tx_ms": mesh.sr_tx_airtime_ms_by_node,
        "duty_blocked": mesh.duty_blocked_by_node,
        "duty_cycle_percent": mesh.duty_cycle_percent,
        "duty_by_node": [
            UG.effective_duty_percent(mesh, node)
            for node in range(len(mesh.nodes))
        ],
        "hourly_load": hourly,
        "every_s": 30.0,
    }


def gate_activity(c):
    """M19: refusals by traffic kind and node, and how often each node's gate was closed.

    The refusal counts are what the gate actually did in this run; the closed shares in
    `node_cost` are sampled from the same two airtime rings the gate reads.
    """
    refusals = getattr(c, "gate_refusals", {}) or {}
    by_kind = {}
    by_reason = {}
    by_node = {}
    for node in sorted(refusals):
        kinds = refusals[node]
        node_kinds = {}
        node_reasons = {}
        for kind, reasons in sorted(kinds.items()):
            count = sum(reasons.values())
            node_kinds[kind] = count
            by_kind[kind] = by_kind.get(kind, 0) + count
            for reason, n in reasons.items():
                node_reasons[reason] = node_reasons.get(reason, 0) + n
                by_reason[reason] = by_reason.get(reason, 0) + n
        by_node[str(node)] = {
            "total": sum(node_kinds.values()),
            "by_kind": node_kinds,
            "by_reason": node_reasons,
        }
    return {
        "enabled": bool(getattr(c, "util_gate", False)),
        "refusals_total": sum(by_kind.values()),
        "refusals_by_kind": by_kind,
        "refusals_by_reason": by_reason,
        "refusals_by_node": by_node,
        "drain_retries": int(getattr(c, "gate_retries", 0)),
        "polite_channel_percent": GATE_POLITE_CHANNEL_PERCENT,
        "channel_percent": GATE_CHANNEL_PERCENT,
        "duty_share": GATE_DUTY_SHARE,
    }


def live_fields(c, phase_names=None):
    """The `scorecard` section of a finished campaign. Reads state; changes nothing."""
    view = view_from_campaign(c)
    samples = samples_from_campaign(c)
    kinds = dict(c.mesh.airtime_by_kind)
    phases = {
        "edges_ms": list(c.mesh.phase_edges_ms),
        "names": phase_names or [],
        "airtime_ms": c.mesh.phase_airtime_ms,
    }
    stats = c.mesh.stats
    preset = getattr(c.opts, "preset", None)
    out = {
        "scored_texts": len(view["scored"]),
        "archives": view["archives"],
        "archive_coverage": archive_coverage(view),
        "ordinary_coverage": ordinary_coverage(view),
        "overhearing_bonus": overhearing_bonus(view),
        "repair_lag": repair_lag(view),
        "archive_backlog": archive_backlog(view),
        "history_repair": history_repair(view),
        "session_catchup": session_catchup(view),
        "node_cost": node_cost(view, samples),
        "gate_activity": gate_activity(c),
        "transmissions": transmission_counting(
            view,
            c.sr_transmissions,
            duplicate_serves=getattr(c.counters, "duplicate_serves", 0),
        ),
        "mesh_counters": {k: stats[k] for k in MESH_COUNTER_KEYS if k in stats},
        "airtime": airtime_by_node(view, samples, kinds, phases, preset),
        "sfpp_share": sfpp_load_share(samples.get("hourly_load")),
    }
    if getattr(c, "archive_class", "none") != "none":
        out["class_session_catchup"] = class_session_catchup(view)
    return out


PATH_CODE = {"live": "L", "own": "O", "promoted": "P", "requested": "R", "overheard": "H"}


def write_first_held(c, path):
    """Write every node's first-held times to a gzip JSON file, for cuts the section cannot hold.

    `texts` lists the scored texts in the order they were composed, with when and where; each node
    lists the indexes of the texts it held, the seconds it first held them and a letter for the
    path: L live, O own, P promoted, R requested, H overheard.
    """
    import gzip

    view = view_from_campaign(c)
    index = {h: i for i, h in enumerate(view["scored"])}
    nodes = {}
    for node, rows in sorted(c.first_held.items()):
        picked = sorted(
            ((index[h], t, p) for h, (t, p) in rows.items() if h in index),
            key=lambda row: (row[1], row[0]),
        )
        if picked:
            nodes[str(node)] = {
                "text": [row[0] for row in picked],
                "t_s": [round(row[1] / 1000.0, 1) for row in picked],
                "path": "".join(PATH_CODE[row[2]] for row in picked),
            }
    payload = {
        "texts": [
            {"compose_s": round(view["compose_ms"][h] / 1000.0, 1), "sender": view["sender"][h]}
            for h in view["scored"]
        ],
        "archives": view["archives"],
        "nodes": nodes,
    }
    with gzip.open(path, "wt", encoding="utf-8") as handle:
        json.dump(payload, handle, separators=(",", ":"))


# ---- reading results already on disk -------------------------------------------------------------


def read_trace(path):
    """The trace as a list of records, or None when there is no trace."""
    if path is None or not os.path.exists(path):
        return None
    rows = []
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


def find_trace(result_path):
    """The trace beside a result file, under either name the studies used."""
    stem = result_path[: -len(".json")] if result_path.endswith(".json") else result_path
    for candidate in (stem + ".ndjson", stem + ".trace.ndjson"):
        if os.path.exists(candidate):
            return candidate
    return None


def preload_objects(result):
    """Objects every archive held before the first text: the preloaded buckets."""
    return int(result.get("preload_buckets") or 0) * BUCKET_OBJECTS


def stored_archive_coverage(result, trace=None):
    """The archive figures for a result with no `scorecard` section, from `replay` and the trace.

    `archive_channels` divides by every composed object including the preloaded ones; this
    divides by the replayed texts alone. The ceiling needs the trace's last `held` sample.
    """
    replay = result.get("replay") or {}
    texts = replay.get("texts")
    channels = result.get("archive_channels") or {}
    if not texts or not channels:
        return None
    preload = preload_objects(result)
    live_by = replay.get("live_text_by_archive") or {}
    per = {}
    for archive, row in channels.items():
        held = (row.get("held_texts") or 0) - preload
        per[archive] = {"live": (live_by.get(archive) or {}).get("share"), "held": held / texts}
    held_shares = [row["held"] for row in per.values()]
    live_shares = [row["live"] for row in per.values() if row["live"] is not None]
    ceiling = None
    if trace:
        samples = [row for row in trace if row.get("e") == "held"]
        if samples:
            ceiling = (samples[-1]["union"] - preload) / texts
    return {
        "texts": texts,
        "archives": per,
        "live_mean": statistics.mean(live_shares) if live_shares else None,
        "live_min": min(live_shares) if live_shares else None,
        "held_mean": statistics.mean(held_shares),
        "held_min": min(held_shares),
        "ceiling": ceiling,
        "in_no_archive": None if ceiling is None else round(texts * (1.0 - ceiling)),
    }


def stored_archive_backlog(trace):
    """Each archive's backlog over the run from the trace's `held` samples, away samples left out."""
    if not trace:
        return None
    series = {}
    for row in trace:
        if row.get("e") != "held":
            continue
        away = {str(i) for i in row.get("absent", [])}
        for archive, missing in row["missing"].items():
            if archive in away:
                continue
            series.setdefault(archive, []).append(missing)
    return {
        archive: {
            "mean": statistics.mean(values),
            "p90": percentile(values, 0.9),
            "max": max(values),
            "samples": len(values),
        }
        for archive, values in series.items()
    }


def stored_airtime_by_phase(result, trace):
    """SF++ airtime, relays included, before, during and after the absence, from the trace."""
    if not trace:
        return None
    away = (result.get("replay") or {}).get("away_h")
    hours = result.get("hours")
    if hours is None:
        meta = [row for row in trace if row.get("e") == "meta"]
        hours = meta[0]["duration_ms"] / 3600_000.0 if meta else None
    if hours is None:
        return None
    if away:
        edges = [0.0, away[0] * 3600_000.0, away[1] * 3600_000.0, float(hours) * 3600_000.0]
        names = ["steady", "absent", "return"]
    else:
        edges = [0.0, float(hours) * 3600_000.0]
        names = ["steady"]
    seconds = [0.0] * len(names)
    for row in trace:
        if row.get("e") != "tx":
            continue
        for index in range(len(names)):
            if edges[index] <= row["t"] < edges[index + 1]:
                seconds[index] += (row["end"] - row["t"]) / 1000.0
                break
    out = {}
    for index, name in enumerate(names):
        length_h = (edges[index + 1] - edges[index]) / 3600_000.0
        out[name] = {
            "airtime_s": seconds[index],
            "hours": length_h,
            "airtime_s_per_hour": seconds[index] / length_h if length_h else None,
        }
    out["total_s"] = sum(seconds)
    return out


def stored_node_cost(result):
    """The hottest nodes against the duty cycle and the gate, from what an older result carries."""
    last_hour = {
        int(node): value
        for node, value in (result.get("follower_airtime_percent") or {}).items()
    }
    tx_bytes = result.get("node_tx_bytes") or []
    sr_bytes = result.get("node_sr_tx_bytes") or []
    archives = [int(a) for a in (result.get("roles") or {}).get("archives", [])]
    channels = result.get("archive_channels") or {}
    tx_means = {
        a: row["air_util_tx_percent"]
        for a, row in channels.items()
        if row.get("air_util_tx_percent") is not None
    }
    chutil = [
        row["channel_util_percent"]
        for row in channels.values()
        if row.get("channel_util_percent") is not None
    ]
    out = {
        "last_hour_tx_max": max(last_hour.values()) if last_hour else None,
        "last_hour_tx_max_node": max(last_hour, key=last_hour.get) if last_hour else None,
        "archive_tx_mean_max": max(tx_means.values()) if tx_means else None,
        "archive_tx_mean_max_node": max(tx_means, key=tx_means.get) if tx_means else None,
        "archive_chutil_mean": statistics.mean(chutil) if chutil else None,
        "busiest_node_chutil_p90": (result.get("d19") or {}).get("busiest_node_channel_util_p90"),
    }
    if tx_bytes and sr_bytes and len(tx_bytes) == len(sr_bytes):
        total = sum(tx_bytes)
        out["sfpp_share_of_bytes"] = (sum(sr_bytes) / total) if total else None
        shares = {n: sr_bytes[n] / tx_bytes[n] for n in range(len(tx_bytes)) if tx_bytes[n]}
        top = sorted(shares, key=lambda n: (-sr_bytes[n], n))[:5]
        out["top_sfpp_senders"] = [
            {
                "node": n,
                "sfpp_share": shares[n],
                "archive": n in archives,
                "last_hour_tx": last_hour.get(n),
            }
            for n in top
        ]
    return out


def analyse_cell(result, trace=None):
    """Every figure this module can read from one stored cell."""
    return {
        "cell": result.get("cell"),
        "seed": result.get("seed"),
        "sim_version": result.get("sim_version"),
        "scorecard": result.get("scorecard"),
        "coverage": stored_archive_coverage(result, trace),
        "backlog": stored_archive_backlog(trace),
        "phases": stored_airtime_by_phase(result, trace),
        "cost": stored_node_cost(result),
    }


def headline(analysis):
    """The scalars of one cell that are compared across seeds."""
    coverage = analysis.get("coverage") or {}
    backlog = analysis.get("backlog") or {}
    phases = analysis.get("phases") or {}
    cost = analysis.get("cost") or {}
    card = analysis.get("scorecard") or {}
    bonus = card.get("overhearing_bonus") or {}
    transfers = card.get("transmissions") or {}
    gate = card.get("gate_activity") or {}
    node_cost = card.get("node_cost") or {}
    gate_summary = node_cost.get("summary") or {}
    worst = max(backlog.values(), key=lambda row: row["mean"]) if backlog else None
    steady = (phases.get("steady") or {}).get("airtime_s_per_hour")
    return {
        "archive_held_mean": coverage.get("held_mean"),
        "archive_held_min": coverage.get("held_min"),
        "archive_live_mean": coverage.get("live_mean"),
        "capture_ceiling": coverage.get("ceiling"),
        "texts_in_no_archive": coverage.get("in_no_archive"),
        "worst_backlog_mean": None if worst is None else worst["mean"],
        "worst_backlog_max": (
            None if not backlog else max(row["max"] for row in backlog.values())
        ),
        "sfpp_airtime_s_total": phases.get("total_s"),
        "sfpp_airtime_s_per_hour_steady": steady,
        "sfpp_text_frames": transfers.get("text_frames"),
        "sfpp_useful_frames": transfers.get("useful"),
        "sfpp_redundant_frames": transfers.get("redundant"),
        "sfpp_relay_frames": transfers.get("relay"),
        "sfpp_copies_after_first_mean": (
            transfers.get("copies_after_first") or {}
        ).get("mean"),
        "overhear_texts_reached": bonus.get("texts_reached"),
        "overhear_nodes_per_text_mean": (bonus.get("nodes_per_text") or {}).get("mean"),
        "overhear_lag_p50_s": (bonus.get("lag_s") or {}).get("median"),
        "last_hour_tx_max": cost.get("last_hour_tx_max"),
        "archive_tx_mean_max": cost.get("archive_tx_mean_max"),
        "busiest_node_chutil_p90": cost.get("busiest_node_chutil_p90"),
        "sfpp_share_of_bytes": cost.get("sfpp_share_of_bytes"),
        "gate_enabled": gate.get("enabled"),
        "gate_refusals_total": gate.get("refusals_total"),
        "gate_polite_closed_mean": gate_summary.get("polite_closed_mean"),
        "gate_send_closed_mean": gate_summary.get("send_closed_mean"),
        "gate_polite_closed_archive_mean": gate_summary.get(
            "polite_closed_archive_mean"
        ),
        "gate_send_closed_archive_mean": gate_summary.get("send_closed_archive_mean"),
    }


def group_name(path):
    """A cell's name with its seed removed, so seeds of one cell group together."""
    name = os.path.basename(path)[: -len(".json")]
    parts = name.split("__")
    kept = [p for p in parts if not (p.startswith("s") and p[1:].isdigit())]
    name = "__".join(kept)
    tokens = name.split("-")
    cleaned = [t for t in tokens if not (t.startswith("s") and t[1:].isdigit() and len(t) <= 4)]
    return "-".join(cleaned)


def stored_directory(directory):
    """Analyse every result in a directory and group the seeds of each cell."""
    groups = {}
    for path in sorted(glob.glob(os.path.join(directory, "*.json"))):
        try:
            with open(path, encoding="utf-8") as handle:
                result = json.load(handle)
        except (OSError, ValueError):
            continue
        if not isinstance(result, dict) or "sim_version" not in result:
            continue
        if result.get("baseline") is True:
            continue
        trace = read_trace(find_trace(path))
        analysis = analyse_cell(result, trace)
        groups.setdefault(group_name(path), []).append(
            {"path": path, "analysis": analysis, "headline": headline(analysis)}
        )
    return groups


def summarise_groups(groups):
    """Per cell group: each headline scalar's spread over seeds."""
    out = {}
    for name, cells in groups.items():
        keys = sorted({key for cell in cells for key in cell["headline"]})
        out[name] = {
            "seeds": len(cells),
            **{key: spread([cell["headline"].get(key) for cell in cells]) for key in keys},
        }
    return out


def _fmt(value, places=3):
    if value is None:
        return "-"
    if isinstance(value, float):
        return f"{value:.{places}f}"
    return str(value)


def print_groups(summary, out=sys.stdout):
    for name, rows in sorted(summary.items()):
        print(f"## {name}  ({rows['seeds']} seeds)", file=out)
        print("| figure | mean | sd | cv | min | max |", file=out)
        print("| --- | ---: | ---: | ---: | ---: | ---: |", file=out)
        for key, row in rows.items():
            if key == "seeds" or row is None:
                continue
            print(
                f"| {key} | {_fmt(row['mean'])} | {_fmt(row['sd'])} | {_fmt(row['cv'], 2)} "
                f"| {_fmt(row['min'])} | {_fmt(row['max'])} |",
                file=out,
            )
        print(file=out)


# ---- paired differences against the controls -----------------------------------------------------

# Two-sided 95% t critical values, enough for ten seeds and a little beyond.
_T95 = {
    1: 12.706, 2: 4.303, 3: 3.182, 4: 2.776, 5: 2.571, 6: 2.447, 7: 2.365, 8: 2.306,
    9: 2.262, 10: 2.228, 11: 2.201, 12: 2.179, 13: 2.160, 14: 2.145, 15: 2.131,
    16: 2.120, 17: 2.110, 18: 2.101, 19: 2.093, 20: 2.086, 21: 2.080, 22: 2.074,
    23: 2.069, 24: 2.064, 25: 2.060, 26: 2.056, 27: 2.052, 28: 2.048, 29: 2.045,
    30: 2.042,
}


def _t95(df):
    return _T95.get(int(df), 1.96)


def _interval(values, places=4):
    """Mean of the per-seed values with a two-sided 95% t-interval."""
    clean = [v for v in values if isinstance(v, (int, float))]
    if not clean:
        return None
    mean = statistics.mean(clean)
    if len(clean) == 1:
        return {"n": 1, "mean": round(mean, places), "sd": None, "lo": None, "hi": None}
    sd = statistics.stdev(clean)
    half = _t95(len(clean) - 1) * sd / math.sqrt(len(clean))
    return {
        "n": len(clean),
        "mean": round(mean, places),
        "sd": round(sd, places),
        "lo": round(mean - half, places),
        "hi": round(mean + half, places),
    }


def _identity_fields(result):
    """What makes a world, before any absence: a shared control must agree on all of it."""
    inputs = result.get("inputs") or {}

    def ident(name):
        row = inputs.get(name) or {}
        return (row.get("path"), row.get("sha256"), row.get("bytes"))

    roles = result.get("roles") or {}
    return (
        result.get("scenario"),
        result.get("preset"),
        result.get("seed"),
        result.get("region"),
        result.get("hours"),
        result.get("preload_buckets"),
        result.get("n"),
        ident("topology_file"),
        ident("replay_texts"),
        tuple(roles.get("archives") or []),
    )


def world_key(result):
    """A run's world and absence. The off control shares all of it with the arm it controls."""
    replay = result.get("replay") or {}
    roles = result.get("roles") or {}
    return _identity_fields(result) + (
        replay.get("away_archive"),
        tuple(replay.get("away_h") or ()),
        tuple(roles.get("absent") or []),
        tuple(roles.get("targets") or []),
        result.get("behind"),
    )


def noabs_key(result):
    """A world without its absence: the no-absence control is the same world with everyone up."""
    return _identity_fields(result)


def _group_base(result):
    """The world fields a pooled arm groups on before the gate arm is added."""
    fields = _identity_fields(result)
    return fields[:2] + fields[3:]


def group_identity(result):
    """The world fields a pooled arm groups on: everything in `_identity_fields` but the seed.

    Seeds of one cell pool; controls are still selected by the seed-bearing `world_key` and
    `noabs_key`, so each on arm is paired with the control run on its own seed. The gate is part
    of the identity, so gated and ungated runs are never pooled into one arm.
    """
    return _group_base(result) + (bool(result.get("util_gate")),)


def _is_noabs(path, result):
    return bool(result.get("no_absence")) or os.path.basename(path).endswith("-noabs.json")


def looks_like_result(result):
    """A run's JSON, not a campaign manifest or other metadata that happens to sit beside it."""
    if not isinstance(result, dict) or "sim_version" not in result:
        return False
    if "seed" not in result:
        return False
    return any(
        key in result
        for key in ("mesh", "scorecard", "baseline", "traffic", "sfpp", "d19")
    )


def load_results(directory):
    """Every valid result in a directory, tagged on, off or no-absence."""
    items = []
    for path in sorted(glob.glob(os.path.join(directory, "*.json"))):
        try:
            with open(path, encoding="utf-8") as handle:
                result = json.load(handle)
        except (OSError, ValueError):
            continue
        if not looks_like_result(result):
            continue
        if result.get("baseline") is True:
            kind = "off"
        elif _is_noabs(path, result):
            kind = "noabs"
        else:
            kind = "on"
        items.append({"path": path, "result": result, "kind": kind})
    return items


def check_stamps(items):
    """Refuse to pool invalid results or results from more than one code stamp."""
    from . import stamp as ST

    invalid = [
        (item.get("path", ""), ST.result_invalid(item.get("result", item)))
        for item in items
        if ST.result_invalid(item.get("result", item))
    ]
    if invalid:
        rendered = "\n".join(f"  {path or '-'}: {reason}" for path, reason in invalid)
        raise SystemExit("refusing to pool invalid results:\n" + rendered)
    rows = ST.stamp_mismatches(items)
    if not rows:
        return
    rendered = "\n".join(f"  {path or '-'}: {stamp or 'no stamp'}" for path, stamp in rows)
    raise SystemExit(
        "refusing to pool results with different code stamps:\n" + rendered
    )


def paired_groups(directory):
    """On arms pooled across seeds, each paired with its own off and no-absence controls."""
    controls, noabs, ons = {}, {}, []
    items = load_results(directory)
    check_stamps(items)
    for item in items:
        result = item["result"]
        if item["kind"] == "off":
            controls.setdefault(world_key(result), item)
        elif item["kind"] == "noabs":
            noabs.setdefault(noabs_key(result), []).append(item)
        else:
            ons.append(item)
    # A gated arm's control is the same seed's ungated run, not the SF++-off baseline.
    ungated = {}
    for item in ons:
        result = item["result"]
        if not result.get("util_gate"):
            ungated[
                (
                    _group_base(result),
                    result.get("arm"),
                    result.get("provide_transport", "dm"),
                    result.get("seed"),
                )
            ] = item
    groups = {}
    for item in ons:
        result = item["result"]
        arm = result.get("arm")
        transport = result.get("provide_transport", "dm")
        key = (group_identity(result), arm, transport)
        group = groups.setdefault(
            key, {"on": [], "offs": {}, "noabs": {}, "gate_controls": {}}
        )
        group["on"].append(item)
        group["offs"][result.get("seed")] = controls.get(world_key(result))
        if result.get("util_gate"):
            group["gate_controls"][result.get("seed")] = ungated.get(
                (_group_base(result), arm, transport, result.get("seed"))
            )
    for (key, arm, transport), group in groups.items():
        for item in group["on"]:
            result = item["result"]
            candidates = noabs.get(noabs_key(result), [])
            exact = [
                row
                for row in candidates
                if row["result"].get("arm") == arm
                and row["result"].get("provide_transport", "dm") == transport
            ]
            group["noabs"][result.get("seed")] = exact[0] if exact else None
    return groups


def _node_coverage(result):
    card = (result.get("scorecard") or {}).get("ordinary_coverage") or {}
    per = card.get("per_node") or {}
    nodes = per.get("node") or []
    held = per.get("held")
    if held is None:
        live = per.get("live") or []
        overheard = per.get("overheard") or []
        requested = per.get("requested") or []
        held = [
            (live[i] if i < len(live) else 0)
            + (overheard[i] if i < len(overheard) else 0)
            + (requested[i] if i < len(requested) else 0)
            for i in range(len(nodes))
        ]
    offline = per.get("offline_s") or [0.0] * len(nodes)
    return (
        {node: (held[i], offline[i] if i < len(offline) else 0.0) for i, node in enumerate(nodes)},
        card.get("texts"),
        card.get("duration_s"),
    )


def _m1_seed(on, off):
    """One seed's per-node share of scored texts on minus off, online at least half the run."""
    on_nodes, on_texts, on_duration = _node_coverage(on)
    off_nodes, off_texts, off_duration = _node_coverage(off)
    if not on_nodes or not off_nodes or not on_texts or not off_texts:
        return None
    duration = max(on_duration or 0.0, off_duration or 0.0)
    diffs = []
    for node in sorted(set(on_nodes) & set(off_nodes)):
        held_on, offline_on = on_nodes[node]
        held_off, offline_off = off_nodes[node]
        if duration and (offline_on > duration / 2.0 or offline_off > duration / 2.0):
            continue
        diffs.append(held_on / on_texts - held_off / off_texts)
    if not diffs:
        return None
    return {
        "nodes": len(diffs),
        "mean": round(statistics.mean(diffs), 4),
        "p10": round(percentile(diffs, 0.10), 4),
        "p50": round(statistics.median(diffs), 4),
        "p90": round(percentile(diffs, 0.90), 4),
        "share_no_gain": _share(sum(1 for d in diffs if d <= 0), len(diffs)),
        "min": round(min(diffs), 4),
        "max": round(max(diffs), 4),
    }


def _node_possible(result):
    """Per reachable node, its held-over-possible counts and offline time, or None."""
    card = (result.get("scorecard") or {}).get("ordinary_coverage") or {}
    per = card.get("per_node") or {}
    nodes = per.get("node") or []
    possible = per.get("possible")
    held_possible = per.get("held_possible")
    if possible is None or held_possible is None:
        return None
    offline = per.get("offline_s") or [0.0] * len(nodes)
    return {
        node: (
            held_possible[i] if i < len(held_possible) else None,
            possible[i] if i < len(possible) else None,
            offline[i] if i < len(offline) else 0.0,
        )
        for i, node in enumerate(nodes)
    }


def _m1_possible_seed(on, off):
    """One seed's per-node possible-set coverage on minus off, reachable nodes only.

    Each run divides by its own possible set (the scored texts a reachable archive holds at the
    end plus what the node heard live), so the difference compares recovery against what each run
    could have delivered. Nodes away for half the run in either run are left out.
    """
    on_nodes = _node_possible(on)
    off_nodes = _node_possible(off)
    if not on_nodes or not off_nodes:
        return None
    on_card = (on.get("scorecard") or {}).get("ordinary_coverage") or {}
    off_card = (off.get("scorecard") or {}).get("ordinary_coverage") or {}
    duration = max(on_card.get("duration_s") or 0.0, off_card.get("duration_s") or 0.0)
    diffs = []
    for node in sorted(set(on_nodes) & set(off_nodes)):
        held_on, possible_on, offline_on = on_nodes[node]
        held_off, possible_off, offline_off = off_nodes[node]
        if not possible_on or not possible_off:
            continue
        if duration and (offline_on > duration / 2.0 or offline_off > duration / 2.0):
            continue
        diffs.append(held_on / possible_on - held_off / possible_off)
    if not diffs:
        return None
    return {
        "nodes": len(diffs),
        "mean": round(statistics.mean(diffs), 4),
        "p10": round(percentile(diffs, 0.10), 4),
        "p50": round(statistics.median(diffs), 4),
        "p90": round(percentile(diffs, 0.90), 4),
        "share_no_gain": _share(sum(1 for d in diffs if d <= 0), len(diffs)),
        "min": round(min(diffs), 4),
        "max": round(max(diffs), 4),
    }


def _sfpp_total(result):
    air = (result.get("scorecard") or {}).get("airtime") or {}
    per = air.get("per_node") or {}
    values = per.get("sfpp_s")
    if values is not None:
        return round(sum(values), 1)
    ms = result.get("sr_airtime_ms")
    if ms is None:
        ms = (result.get("sfpp") or {}).get("sr_airtime_ms")
    return None if ms is None else round(ms / 1000.0, 1)


def _live_shares(result):
    """Per ordinary node online at least half the run, its share of scored texts heard live."""
    card = (result.get("scorecard") or {}).get("ordinary_coverage") or {}
    per = card.get("per_node") or {}
    nodes = per.get("node") or []
    live = per.get("live")
    texts = card.get("texts")
    if live is None or not texts:
        return None
    duration = card.get("duration_s") or 0.0
    offline = per.get("offline_s") or [0.0] * len(nodes)
    shares = []
    for index in range(len(nodes)):
        if duration and index < len(offline) and offline[index] > duration / 2.0:
            continue
        shares.append(live[index] / texts)
    return shares


def _collateral_seed(on, off):
    """M4: live reception p10 and mean, and the busiest node's utilisation p90, on minus off."""
    out = {}
    on_live, off_live = _live_shares(on), _live_shares(off)
    if on_live and off_live:
        out["live_text_p10"] = round(
            percentile(on_live, 0.10) - percentile(off_live, 0.10), 4
        )
        out["live_text_mean"] = round(
            statistics.mean(on_live) - statistics.mean(off_live), 4
        )
    else:
        on_d19 = on.get("d19") or {}
        off_d19 = off.get("d19") or {}
        for label in ("live_text_p10", "live_text_mean"):
            a, b = on_d19.get(label), off_d19.get(label)
            if a is not None and b is not None:
                out[label] = round(a - b, 4)
    on_d19 = on.get("d19") or {}
    off_d19 = off.get("d19") or {}
    a, b = (
        on_d19.get("busiest_node_channel_util_p90"),
        off_d19.get("busiest_node_channel_util_p90"),
    )
    if a is not None and b is not None:
        out["busiest_node_channel_util_p90"] = round(a - b, 4)
    return out


def _across(per_seed, key, worst):
    rows = [row for row in per_seed if row.get(key) is not None]
    out = dict(_interval([row[key] for row in rows]) or {})
    chosen = None
    if rows:
        pick = min if worst == "min" else max
        row = pick(rows, key=lambda r: r[key])
        chosen = {"seed": row.get("seed"), "value": row[key]}
    out["worst_seed"] = chosen
    return out


GATE_EFFECT_LABELS = (
    ("m15_held_mean", "M15 archive held mean"),
    ("m15_held_p10", "M15 archive held p10"),
    ("m15_ceiling", "M15 capture ceiling"),
    ("m13_tau50_s", "M13 tau50 s"),
    ("m13_tau90_s", "M13 tau90 s"),
    ("m13_tau100_s", "M13 tau100 s"),
    ("m16_packet_p90_s", "M16 packet p90 s"),
    ("m16_session_p90_s", "M16 session p90 s"),
    ("m3_sfpp_s", "M3 SF++ airtime s"),
    ("m19_polite_closed_archive", "M19 archive polite closed (gate arm)"),
    ("m19_send_closed_archive", "M19 archive send closed (gate arm)"),
)


def _at(result, path):
    """A nested value from a result, or None when any step is missing."""
    node = result
    for key in path:
        if not isinstance(node, dict):
            return None
        node = node.get(key)
    return node


def _delta(a, b):
    if not isinstance(a, (int, float)) or not isinstance(b, (int, float)):
        return None
    return round(a - b, 4)


def _mean_values(values):
    clean = [v for v in values if isinstance(v, (int, float))]
    return statistics.mean(clean) if clean else None


def _session_tau(result, key):
    rows = _at(result, ("scorecard", "session_catchup")) or []
    return _mean_values([row.get(key) for row in rows])


def _gate_pair_seed(on, off):
    """M19's paired change in M15, M13, M16 and M3 for one seed, gated minus ungated."""
    return {
        "m15_held_mean": _delta(
            _at(on, ("scorecard", "archive_coverage", "held", "mean")),
            _at(off, ("scorecard", "archive_coverage", "held", "mean")),
        ),
        "m15_held_p10": _delta(
            _at(on, ("scorecard", "archive_coverage", "held", "p10")),
            _at(off, ("scorecard", "archive_coverage", "held", "p10")),
        ),
        "m15_ceiling": _delta(
            _at(on, ("scorecard", "archive_coverage", "ceiling")),
            _at(off, ("scorecard", "archive_coverage", "ceiling")),
        ),
        "m13_tau50_s": _delta(
            _session_tau(on, "tau_50_s"), _session_tau(off, "tau_50_s")
        ),
        "m13_tau90_s": _delta(
            _session_tau(on, "tau_90_s"), _session_tau(off, "tau_90_s")
        ),
        "m13_tau100_s": _delta(
            _session_tau(on, "tau_100_s"), _session_tau(off, "tau_100_s")
        ),
        "m16_packet_p90_s": _delta(
            _at(on, ("scorecard", "repair_lag", "packet", "p90_s")),
            _at(off, ("scorecard", "repair_lag", "packet", "p90_s")),
        ),
        "m16_session_p90_s": _delta(
            _at(on, ("scorecard", "repair_lag", "session", "p90_s")),
            _at(off, ("scorecard", "repair_lag", "session", "p90_s")),
        ),
        "m3_sfpp_s": _delta(_sfpp_total(on), _sfpp_total(off)),
        "m19_polite_closed_archive": _at(
            on, ("scorecard", "node_cost", "summary", "polite_closed_archive_mean")
        ),
        "m19_send_closed_archive": _at(
            on, ("scorecard", "node_cost", "summary", "send_closed_archive_mean")
        ),
    }


def paired_summary(groups):
    """The paired differences of each on arm against its controls, pooled over seeds."""
    summary = {}
    for (_world, arm, transport), group in groups.items():
        first = group["on"][0]["result"]
        label = f"{first.get('scenario')} {first.get('preset')} {arm} {transport}"
        if first.get("util_gate"):
            label += " [gate]"
        offs = group.get("offs") or {}
        noabs_by_seed = group.get("noabs") or {}
        gate_controls = group.get("gate_controls") or {}
        gated = bool(first.get("util_gate"))
        m1, m1_possible, collateral = [], [], {
            "live_text_p10": [],
            "live_text_mean": [],
            "busiest_node_channel_util_p90": [],
        }
        session = []
        gate_rows = []
        for item in group["on"]:
            on = item["result"]
            seed = on.get("seed")
            if gated:
                control = gate_controls.get(seed)
                if control is not None:
                    gate_rows.append(
                        {"seed": seed, **_gate_pair_seed(on, control["result"])}
                    )
            off_item = offs.get(seed)
            off = off_item["result"] if off_item else None
            if off is not None:
                row = _m1_seed(on, off)
                if row is not None:
                    m1.append({"seed": seed, **row})
                possible_row = _m1_possible_seed(on, off)
                if possible_row is not None:
                    m1_possible.append({"seed": seed, **possible_row})
                col = _collateral_seed(on, off)
                if col:
                    collateral["live_text_p10"].append(
                        {"seed": seed, "value": col.get("live_text_p10")}
                    )
                    collateral["live_text_mean"].append(
                        {"seed": seed, "value": col.get("live_text_mean")}
                    )
                    collateral["busiest_node_channel_util_p90"].append(
                        {"seed": seed, "value": col.get("busiest_node_channel_util_p90")}
                    )
            noabs_item = noabs_by_seed.get(seed)
            noabs = noabs_item["result"] if noabs_item else None
            if noabs is not None:
                a, b = _sfpp_total(on), _sfpp_total(noabs)
                if a is not None and b is not None:
                    session.append({"seed": seed, "value": round(a - b, 1)})
        off_names = sorted(
            os.path.basename(row["path"]) for row in offs.values() if row is not None
        )
        noabs_names = sorted(
            os.path.basename(row["path"])
            for row in noabs_by_seed.values()
            if row is not None
        )
        gate_effect = None
        if gated and gate_rows:
            gate_effect = {"per_seed": gate_rows}
            for key, _label in GATE_EFFECT_LABELS:
                gate_effect[key] = _interval(
                    [row[key] for row in gate_rows if row.get(key) is not None]
                )
        summary[label] = {
            "arm": arm,
            "transport": transport,
            "gate": gated,
            "gate_controls": sorted(
                os.path.basename(row["path"])
                for row in gate_controls.values()
                if row is not None
            ),
            "gate_effect": gate_effect,
            "seeds": len(group["on"]),
            "off": off_names,
            "noabs": noabs_names,
            "m1": {
                "per_seed": m1,
                "mean": _across(m1, "mean", "min"),
            },
            "m1_possible": {
                "per_seed": m1_possible,
                "mean": _across(m1_possible, "mean", "min"),
            },
            "m3_session": {
                "per_seed": session,
                "value": _across(session, "value", "max"),
            },
            "m4_collateral": {
                metric: {
                    "per_seed": rows,
                    "value": _across(
                        rows,
                        "value",
                        "max" if metric == "busiest_node_channel_util_p90" else "min",
                    ),
                }
                for metric, rows in collateral.items()
            },
        }
    return summary


def print_paired(summary, out=sys.stdout):
    for name, rows in sorted(summary.items()):
        print(f"## {name}  ({rows.get('seeds', 1)} seeds)", file=out)
        off = ", ".join(rows.get("off") or []) or "-"
        noabs = ", ".join(rows.get("noabs") or []) or "-"
        print(f"off: {off}   no-absence: {noabs}", file=out)
        print("| metric | mean | 95% lo | 95% hi | worst seed | worst |", file=out)
        print("| --- | ---: | ---: | ---: | --- | ---: |", file=out)
        _row(out, "M1 per-node coverage", rows["m1"]["mean"])
        _row(out, "M1 reachable possible-set coverage", rows["m1_possible"]["mean"])
        _row(out, "M3 session airtime s", rows["m3_session"]["value"])
        for label, block in rows["m4_collateral"].items():
            _row(out, f"M4 {label}", block["value"])
        if rows.get("gate"):
            controls = ", ".join(rows.get("gate_controls") or []) or "-"
            print(f"gate effect (gated minus same-seed ungated); control: {controls}", file=out)
            gate_effect = rows.get("gate_effect")
            if not gate_effect:
                print("| no same-seed ungated control | - | - | - | - | - |", file=out)
            else:
                print("| metric | mean | 95% lo | 95% hi | worst seed | worst |", file=out)
                print("| --- | ---: | ---: | ---: | --- | ---: |", file=out)
                for key, label in GATE_EFFECT_LABELS:
                    _row(out, label, gate_effect.get(key))
        print(file=out)


def _row(out, label, block):
    block = block or {}
    worst = block.get("worst_seed") or {}
    seed = worst.get("seed")
    print(
        f"| {label} | {_fmt(block.get('mean'))} | {_fmt(block.get('lo'))} "
        f"| {_fmt(block.get('hi'))} | {seed if seed is not None else '-'} "
        f"| {_fmt(worst.get('value'))} |",
        file=out,
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    stored = sub.add_parser("stored", help="read stored results and traces")
    stored.add_argument("directories", nargs="+")
    stored.add_argument("--json", help="also write every cell's analysis here")
    paired = sub.add_parser("paired", help="paired differences of each arm against its controls")
    paired.add_argument("directories", nargs="+")
    paired.add_argument("--json", help="also write the paired summary here")
    args = parser.parse_args(argv)
    if args.command == "paired":
        everything = {}
        for directory in args.directories:
            print(f"# {directory}")
            summary = paired_summary(paired_groups(directory))
            print_paired(summary, out=sys.stdout)
            everything[directory] = summary
        if args.json:
            with open(args.json, "w", encoding="utf-8") as handle:
                json.dump(everything, handle, indent=1, sort_keys=True)
        return
    everything = {}
    for directory in args.directories:
        groups = stored_directory(directory)
        everything[directory] = {
            name: [cell["analysis"] for cell in cells] for name, cells in groups.items()
        }
        print(f"# {directory}")
        print_groups(summarise_groups(groups), out=sys.stdout)
    if args.json:
        with open(args.json, "w", encoding="utf-8") as handle:
            json.dump(everything, handle, indent=1, sort_keys=True)


if __name__ == "__main__":
    main()
