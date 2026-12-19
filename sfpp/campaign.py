"""SF++ set reconciliation over a real mesh: server placement, the protocol, and what it costs.

Every message the protocol sends is a packet on the transport in mesh.py: an advert contends for the
channel, is relayed by nodes that gain nothing from it, and is lost when it collides. What this
measures is what the protocol costs and where the servers should go.

Three arms are swept independently:

  trigger   when an advert is worth sending    bucket-close / fixed interval / AIMD
  resolve   how a difference is resolved       sketch-as-request / explicit enumeration / hybrid
  place     where the servers are              spread / routers / every other router / beside a
                                               router / a fixed number of hops apart

Usage, from sim/:
    python3 -m sfpp.campaign --hours 6 --place spread --servers 3 --capacity 32
    python3 -m sfpp.campaign --baseline            # no SF++ at all: what does the mesh alone lose?
"""

import argparse
import hashlib
import json
import math
import os
import random
import shutil
import statistics
from dataclasses import replace
import sys
import tempfile
import time
import types
from pathlib import Path

from . import autochart as AC
from . import report as R
from . import reach as reach_mod
from . import chain as CH
from . import hole_ledger as HL
from . import mesh as M
from . import peer_link as PL
from . import reference_world as RW
from . import terrain as TR
from . import setup as SETUP
from . import traffic as T
from . import windowing as WD
from . import utilgate as UG
from .sketchindex import BUCKET_OBJECTS, bucket_of, checksum_contribution, short_id
from .version import SIM_VERSION
from .store import SfppStore

CONTENT_PREFIX_BYTES = 1
# SketchWire's content class. Text is class 1 and travels as the absent field; archived_classes bit
# 0 is text. At this firmware only text is archived, and the mask is absent for a text-only store.
CONTENT_CLASS_TEXT = 1
ARCHIVED_CLASS_TEXT_MASK = 1
# SfppInternal.h:120: one requester's queued listing pages.
ENUM_TX_QUEUE_MAX = 256
# SketchWire's class value is the portnum; archived_classes uses the fixed table's bit.
CONTENT_CLASS = {"text": 1, "position": 3, "nodeinfo": 4, "telemetry": 67}
ARCHIVED_CLASS_BIT = {1: 1, 3: 2, 4: 4, 67: 8}
ORIGIN_ACCOUNTING_SCHEMA = "sfpp-origin-accounting-v1"
ORIGIN_CLASSES = ("in_world", "no_bit", "proxy", "tail", "synthetic", "invisible",
                  "hidden")
HIDDEN_POPULATION_SCALE = 0.56
HIDDEN_POPULATION_CENSUS_GAP = 834
HIDDEN_POPULATION_OLD_OFFSET = 314 - 290
HIDDEN_OVERLAY_PATH = (
    Path(__file__).resolve().parent / "fixtures" / "hidden-population-v43.json"
)


def _origin_bucket():
    return {
        "total": 0,
        "by_origin": {},
        "by_origin_kind": {},
        "by_source": {},
    }


def _origin_add(bucket, origin_class, kind, source=None, amount=1):
    bucket["total"] += amount
    bucket["by_origin"][origin_class] = (
        bucket["by_origin"].get(origin_class, 0) + amount
    )
    by_kind = bucket["by_origin_kind"].setdefault(origin_class, {})
    by_kind[kind] = by_kind.get(kind, 0) + amount
    if source is not None:
        key = str(source)
        bucket["by_source"][key] = bucket["by_source"].get(key, 0) + amount


def check_run_coverage(hours, warmup_hours, replay_window=None, mask_window=None):
    """Coverage of [0, hours) by the replay and the observer mask; refuse any gap.

    `--hours` is the whole run, warm-up included, so a replay or mask must span all of it.
    """
    hours, warmup_hours = float(hours), float(warmup_hours)
    if not (math.isfinite(hours) and math.isfinite(warmup_hours)):
        raise ValueError(f"run hours must be finite (hours {hours}, warm-up {warmup_hours})")
    if hours <= 0.0 or warmup_hours < 0.0 or warmup_hours >= hours:
        raise ValueError(
            f"run needs hours > warm-up >= 0 and a measured period (hours {hours}, "
            f"warm-up {warmup_hours})")
    need_s = hours * 3600.0
    out = {"run_h": hours, "warmup_h": warmup_hours, "measured_h": hours - warmup_hours}
    for name, window in (("replay", replay_window), ("mask", mask_window)):
        if window is None:
            out[f"{name}_coverage_h"] = None
            continue
        if len(window) != 2 or not all(math.isfinite(float(x)) for x in window):
            raise ValueError(f"{name} window is malformed: {window!r}")
        span_s = float(window[1]) - float(window[0])
        if span_s < need_s - 1e-6:
            raise ValueError(
                f"{name} covers {span_s / 3600.0:.3f} h of a {hours:g} h run "
                f"(warm-up {warmup_hours:g} h): its packet history must cover the whole run")
        out[f"{name}_coverage_h"] = round(min(span_s, need_s) / 3600.0, 6)
    return out


def _packet_origin_class(packet, mesh=None):
    cls = getattr(packet, "origin_class", None)
    if cls:
        return cls
    if getattr(packet, "invisible", False):
        return "invisible"
    if getattr(packet, "proxy", False):
        return "proxy"
    if getattr(packet, "tail", False):
        return "tail"
    if getattr(packet, "synthetic", False):
        return "synthetic"
    composer = getattr(packet, "composer", None)
    if composer is None:
        composer = getattr(packet, "origin", 0)
    if mesh is not None and hasattr(mesh, "node_origin_class"):
        return mesh.node_origin_class(composer)
    return "in_world"


def _round_numbers(value, digits=6):
    if isinstance(value, float):
        return round(value, digits)
    if isinstance(value, dict):
        return {key: _round_numbers(item, digits) for key, item in value.items()}
    if isinstance(value, list):
        return [_round_numbers(item, digits) for item in value]
    return value


def _account_per_node(campaign, node_index, kind, packet):
    buckets = getattr(campaign, "_oa_per_node", None)
    if buckets is None:
        return
    bucket = buckets.setdefault(str(node_index), _origin_bucket())
    _origin_add(
        bucket,
        _packet_origin_class(packet, getattr(campaign, "mesh", None)),
        kind,
        getattr(packet, "source_ref", None),
    )


def _account_gateway_heard(campaign, node_index, kind, packet):
    heard = getattr(campaign, "_oa_heard", None)
    gateways = getattr(campaign, "_oa_gateways", None)
    if heard is None or gateways is None:
        return
    origin_class = _packet_origin_class(packet, getattr(campaign, "mesh", None))
    source = getattr(packet, "source_ref", None)
    _origin_add(heard, origin_class, kind, source)
    gateway = gateways.setdefault(str(node_index), _origin_bucket())
    _origin_add(gateway, origin_class, kind, source)


def _xor(values):
    out = 0
    for value in values:
        out ^= value
    return out


def content_bucket(message_hash):
    """D18 content-derived bucket: the first CONTENT_PREFIX_BYTES of the object hash."""
    return int.from_bytes(message_hash[:CONTENT_PREFIX_BYTES], "big")


# Wire sizes from the frozen format. See sfpp-sr-wire-format.md.
SR_ENVELOPE = 18
SR_CHECKSUM = 9
MAX_PAYLOAD = 233
# Framed replay, from src/modules/Native/SfppFrame.h at sfpp-vectors ebb2ef477. An ITEM_FRAME's
# encoded body is held to 168 B so an XEdDSA signature still fits (R-sign); the key is the first
# eight bytes of the message hash, up to four frames are allowed, and reassembly is all or nothing.
FRAME_BODY_MAX = 168
# With the corrected signed-Data envelope the item-frame body cap is 166 B, not 168.
FRAME_BODY_MAX_SIGNED = 166
FRAME_MAX = 4
FRAME_HASH_BYTES = 8
# Body overhead for the first frame (type, key, frame field, to/from/id, heard_ago_s, verified) and
# for the rest (type, key, frame field, message). The plan's envelope is ~25 B, leaving ~143 B of
# ciphertext in the first frame; the rest carry less.
FRAME_ENVELOPE_META = 25
FRAME_ENVELOPE_REST = 17
# Whole-set reconciliation by declared age: the scope packs retention, window and row count into
# four bytes, replacing the one-byte version, and the carried age becomes a two-byte minifloat.
WAGE_SCOPE_EXTRA_BYTES = 3
AGE_MINIFLOAT_BYTES = 2
# Peer-archive table: an advert sequence byte for the loss rule, and the loss estimate's decay and
# sample floor. Ported from sim-buddy-push's buddy table, which measures advert gaps the same way.
ADVERT_SEQ_BYTES = 1
# SketchWire's signature_overhead field: a 2-byte tag plus a 1-byte value for 0 or 66.
SIGNATURE_OVERHEAD_BYTES = 3
SIGNATURE_OVERHEAD_XEDDSA = 66
BUDDY_LOSS_ALPHA = 0.1
BUDDY_MIN_SAMPLES = 6
# A peer archive not heard for this long is gone from the table and cannot set an advert hop limit.
PEER_EXPIRY_S = 7200.0


def varint_len(value):
    """Bytes a non-negative integer takes as a protobuf varint."""
    value = max(0, int(value))
    length = 1
    while value >= 0x80:
        value >>= 7
        length += 1
    return length


def age_field_bytes(age_s):
    """The firmware's field 17: a two-byte tag plus the age seconds as a varint."""
    return 2 + varint_len(max(0, int(age_s)))


def encode_age_minifloat(age_s):
    """A 4-bit exponent and 10-bit mantissa, in whole seconds."""
    age = max(0, int(age_s))
    exponent = 0
    while (age >> exponent) > 0x3FF and exponent < 15:
        exponent += 1
    return (exponent << 10) | ((age >> exponent) & 0x3FF)


def decode_age_minifloat(code):
    exponent = (int(code) >> 10) & 0xF
    mantissa = int(code) & 0x3FF
    return mantissa << exponent


def drain_to_pacing_code(drain_ms):
    """SketchWire.cpp's drainToPacingCode: the nearest class at or above the drain, 7 saturates."""
    for code in range(1, 7):
        if pacing_code_to_drain_ms(code) >= drain_ms:
            return code
    return 7


def pacing_code_to_drain_ms(code):
    """SketchWire.cpp's pacingCodeToDrainMs: 0 is unknown, class c is 1000 ms << c."""
    code = int(code)
    return 0 if code == 0 else 1000 << code


# Q2i Wsf: one level per step through (advert cap, item-frame body max). The floors are the last
# level, so a smaller body still fits the envelope and a 4-frame set covers the traffic mix.
SHRINK_LEVELS = ((48, 168), (32, 128), (16, 96), (8, 64))
SHRINK_WINDOW_INTERVALS = 8
SHRINK_STEP_COOLDOWN = 4
SHRINK_STEP_DOWN_FAILURES = 2
SHRINK_STEP_DOWN_RATE = 0.20
SHRINK_STEP_UP_RATE = 0.05
FRAME_DEADLINE_MS = 120_000.0
FRAME_REQUEST_DELAY_MS = 5_000.0
FRAME_SLOTS_ARCHIVE = 2  # the firmware's archive reassembler default
FRAME_SLOTS_EMBEDDED = 2
# SfppInternal.h:124-126: one bounded maintenance slice per tick, ten minutes apart unless a sweep
# is still advancing; the host clock is probed at most this often while below NTP.
MAINTENANCE_INTERVAL_MS = 10 * 60 * 1000.0
MAINTENANCE_SLICE_MS = 100.0
MAINTENANCE_SLICE_ROWS = 32
HOST_CLOCK_PROBE_MS = 10 * 60 * 1000.0
# Refactor step 9 deleted the firmware's scratch, direct-message, bucket and retired S&F paths. The
# sim keeps these older-arm paths, but they have no firmware counterpart at dfeda13d9. They are
# legacy and must not be read as parity.
LEGACY_ONLY_PATHS = (
    "per-bucket members and (peer, bucket) exchanges",
    "per-bucket short-ID salt path",
    "archive_dms",
    "dm_sent",
)
RETENTION_ROWS_DEFAULT = 1000
STORE_FORWARD_PLUSPLUS_APP = 35
# An AdminMessage request and its reply. Both small; the multi-packet config payloads a real session
# carries are not modelled, so this is the deliverability of the round trip rather than its cost.
ADMIN_REQUEST_BYTES = 32
ADMIN_REPLY_BYTES = 48
# How long each leg is given before it is judged. Generous against the retry ladder's own budget.
ADMIN_LEG_TIMEOUT_MS = 120_000.0
# AdminModule.h:109, kOutstandingAdminRequestMs. The whole round trip must land inside it or the
# firmware stops accepting the response - its slot has expired. MODEL.md.
ADMIN_SESSION_TIMEOUT_MS = 300_000.0
# What a person does when a change does not take: presses it again, twice, then stops. An
# assumption about the operator, not a firmware constant, and adjustable. MODEL.md.
ADMIN_DEFAULT_ATTEMPTS = 3
# R1 window request: scope is not on the wire here; since/max/cursor and the requester's have-set.
CLIENT_REQUEST_BYTES = SR_ENVELOPE + 12
CLIENT_REQUEST_MAX_ITEMS = 50
CLIENT_REQUEST_PAGE_DELAY_MS = 2_000.0
# G10's bounded retry: one more ENUM_REQUEST, and ITEM_REQUEST for still-missing IDs twice.
ENUM_RETRY_MS = 30_000.0
ENUM_EXCHANGE_TIMEOUT_MS = 900_000.0
ENUM_PROBE_IDLE_MS = 30_000.0
ENUM_ITEM_RETRIES = 2
# SfppServe.cpp: one archive may serve 30 frames in any rolling 10 minutes, and a queued
# requester gets no more than 30 divided by the number of active requesters in its own window.
SERVE_WINDOW_FRAMES = 30
SERVE_WINDOW_MS = 600_000.0
SERVE_REQUESTER_TTL_MS = 30 * 60 * 1000
# SfppInternal.h kAdvertRetryMs: a gate-refused advert is tried again soon, not a whole interval on.
ADVERT_RETRY_MS = 60_000.0
# SfppExchange.cpp: the comparison window is anchored to this quantum, and an advert is matched
# one quantum either side so two archives that straddle an edge still compare the same set.
WINDOW_QUANTUM_MS = 300_000.0

# Above this node count the per-node reach vectors are summarised and dropped rather than kept: a
# distribution is the honest reading of a large mesh anyway, and one vector per class per cell is
# what a 500-node sweep does not need in every report.
PER_NODE_DETAIL_MAX_NODES = 256

def parse_role_assign(value):
    """A `degree:<share>` role assignment, or SpecError. Off is the empty string."""
    kind, sep, share = str(value).partition(":")
    if not sep or kind != "degree":
        raise ValueError(f"role-assign must be degree:<share>, got {value!r}")
    try:
        fraction = float(share)
    except ValueError:
        raise ValueError(f"role-assign share must be a number, got {share!r}") from None
    if not 0.0 < fraction < 1.0:
        raise ValueError(f"role-assign share must be between 0 and 1, got {fraction}")
    return fraction


def _central_body(scenario, mesh, mode):
    """Identify the largest two-way live component and optionally restrict a topology run to it.

    `all` keeps every node but records what a central-body run would exclude. `central` filters the
    scenario before the mesh is built, so all per-node structures and traffic are sized from the
    included set. The component is read from the mesh's built link graph - after terrain, link
    calibration and `--conf` overrides - rather than from a second link rule. A node stays in the
    body only when both directions of its link are live; on the 713-node world that removes the
    one-way nodes that would otherwise keep the 0th percentile stranded.
    """
    if scenario is None:
        return scenario, {
            "mode": mode, "applied": False, "nodes_before": None, "nodes_included": None,
            "nodes_excluded": None, "central_body_nodes": None, "excluded_if_central": [],
            "excluded_reasons": {}, "components_before": None, "largest_before": None,
            "isolated_before": None, "components_included": None, "largest_included": None,
            "min_degree_included": None, "threshold_db": None, "sf": None, "bw": None,
            "jitter_enabled": False, "post_jitter_isolated": None,
        }
    n = len(scenario.points)
    if not scenario.fixed_geometry or not scenario.links or mesh is None:
        return scenario, {
            "mode": mode, "applied": False, "nodes_before": n, "nodes_included": n,
            "nodes_excluded": 0, "central_body_nodes": None, "excluded_if_central": [],
            "excluded_reasons": {}, "components_before": None, "largest_before": None,
            "isolated_before": None, "components_included": None, "largest_included": None,
            "min_degree_included": None, "threshold_db": None, "sf": None, "bw": None,
            "jitter_enabled": bool(getattr(mesh, "snr_jitter", False)),
            "post_jitter_isolated": None,
        }
    directed = [set(row) for row in mesh.neighbours]
    incoming = {i: set() for i in range(n)}
    for i in range(n):
        for j in directed[i]:
            if 0 <= j < n:
                incoming[j].add(i)
    # A topology file whose links are listed in one direction only is a directed fixture, not a
    # mesh with sparse reverse observations: the line and fork tests are that shape. Applying the
    # strong rule there would keep one node and silently throw the fixture away. Use the weak
    # component for such a table and record the fallback loudly in the metadata.
    undirected = {tuple(sorted((i, j))) for i in range(n) for j in directed[i]}
    reciprocal = sum(1 for a, b in undirected if b in directed[a] and a in directed[b])
    one_way_table = bool(undirected) and reciprocal / len(undirected) < 0.25
    if one_way_table:
        weak = {i: set(directed[i]) | set(incoming[i]) for i in range(n)}
        adj = weak
        rule = "weak"
    else:
        adj = directed
        rule = "strong"
    # Strongly connected components: a node stays only when the body can reach it and it can
    # reach the body. A single live direction is not enough, which is what stranded the 713 world.
    if one_way_table:
        seen = set()
        comps = []
        for start in range(n):
            if start in seen:
                continue
            stack, comp = [start], []
            seen.add(start)
            while stack:
                u = stack.pop()
                comp.append(u)
                for v in adj[u]:
                    if v not in seen:
                        seen.add(v)
                        stack.append(v)
            comps.append(comp)
    else:
        seen = set()
        order = []
        for start in range(n):
            if start in seen:
                continue
            stack = [(start, False)]
            while stack:
                u, done = stack.pop()
                if done:
                    order.append(u)
                    continue
                if u in seen:
                    continue
                seen.add(u)
                stack.append((u, True))
                for v in sorted(directed[u], reverse=True):
                    if v not in seen:
                        stack.append((v, False))
        assigned = set()
        comps = []
        for start in reversed(order):
            if start in assigned:
                continue
            stack, comp = [start], []
            assigned.add(start)
            while stack:
                u = stack.pop()
                comp.append(u)
                for v in incoming[u]:
                    if v not in assigned:
                        assigned.add(v)
                        stack.append(v)
            comps.append(comp)
    comps.sort(key=lambda c: (-len(c), min(c) if c else n))
    central = sorted(comps[0])
    keep = set(central)
    excluded = [i for i in range(n) if i not in keep]
    def reason(i):
        if not directed[i] and not incoming[i]:
            return "isolated"
        if not (directed[i] & incoming[i]):
            return "one_way"
        return "small_component"
    reasons = {str(i): reason(i) for i in excluded}
    current = mesh.conf.current_preset
    meta = {
        "mode": mode,
        "link_rule": rule,
        "one_way_table": one_way_table,
        "warning": (
            "one-way link table: central-body filtering used the weak component"
            if one_way_table and mode == "central" else None
        ),
        "applied": mode == "central" and len(central) < n,
        "threshold_db": round(float(M._phy().effective_sensitivity(mesh.conf)), 3),
        "sf": current.get("sf"),
        "bw": current.get("bw"),
        "nodes_before": n,
        "nodes_included": len(central) if mode == "central" else n,
        "nodes_excluded": len(excluded) if mode == "central" else 0,
        "central_body_nodes": len(central),
        "excluded_if_central": excluded,
        "excluded_reasons": reasons,
        "components_before": len(comps),
        "largest_before": len(comps[0]),
        "isolated_before": sum(
            1 for i in range(n) if not directed[i] and not incoming[i]
        ),
        "components_included": 1,
        "largest_included": len(central),
        "min_degree_included": min((len(directed[i]) for i in central), default=0),
        "jitter_enabled": bool(getattr(mesh, "snr_jitter", False)),
        "post_jitter_isolated": None,
    }
    if mode != "central":
        return scenario, meta

    archives = [i for i in scenario.archives if i not in keep]
    if archives:
        raise SystemExit(
            "central-body inclusion would exclude archive/gateway nodes "
            f"{archives}; refusing to silently change the archive count"
        )
    remap = {old: new for new, old in enumerate(central)}
    def pick(values):
        return [values[i] for i in central] if values else values
    def remap_ignored(values):
        if not values:
            return values
        return [[remap[j] for j in values[i] if j in remap] for i in central]
    filtered_links = {}
    for (a, b), snr in scenario.links.items():
        if a in keep and b in keep:
            filtered_links[(remap[a], remap[b])] = snr
    filtered_spread = {
        (remap[a], remap[b]): value
        for (a, b), value in (scenario.link_spread or {}).items()
        if a in keep and b in keep
    }
    filtered_ignored = {
        (remap[a], remap[b]): value
        for (a, b), value in (scenario.link_samples_ignored or {}).items()
        if a in keep and b in keep
    }
    filtered = replace(
        scenario,
        points=pick(scenario.points),
        antenna_height=pick(scenario.antenna_height),
        absolute_altitude=pick(scenario.absolute_altitude),
        roles=pick(scenario.roles),
        relay_only=pick(scenario.relay_only),
        hop_limits=pick(scenario.hop_limits),
        antenna_gain=pick(scenario.antenna_gain),
        noise_level=pick(scenario.noise_level),
        terrain_rows=pick(scenario.terrain_rows),
        archives=[remap[i] for i in scenario.archives],
        links=filtered_links,
        link_spread=filtered_spread,
        ignore_relays=remap_ignored(scenario.ignore_relays),
        link_samples_ignored=filtered_ignored,
        foreign=pick(scenario.foreign),
        nobit=pick(scenario.nobit),
    )
    return filtered, meta

# The traffic mix. NodeInfo is every three hours in the firmware's defaults, not hourly.
MIX = (
    T.Class("position", T.POSITION_APP, 1.0, 20, 4, 1.0, router_per_hour=1.0 / 12),
    T.Class("telemetry", T.TELEMETRY_APP, 1.0, 24, 6, 1.0, router_per_hour=1.0 / 12),
    T.Class("nodeinfo", T.NODEINFO_APP, 0.33, 40, 8, 1.0, congestion_scaled=False),
    T.Class("text", T.TEXT_MESSAGE_APP, 1.2, 53, 20, 0.4, archived=True),
    # Rate filled in from --dm-per-hour; zero here so a run that does not ask for DMs is identical
    # to every run made before they existed.
    T.Class("dm", T.TEXT_MESSAGE_APP, 0.0, 53, 20, 0.4, directed=True, congestion_scaled=False),
)


def _availability_k_by_role(opts):
    """Per-receiver-role availability exponent; routers near-perfect, clients at the base k.

    CLIENT_BASE can be stepped on its own: it is a client role whose polite device-telemetry gate
    is 25 %, and grouping it with ROUTER made the 44-observer audience too broad.
    """
    kr = getattr(opts, "availability_k_router", None)
    kc = getattr(opts, "availability_k_client", None)
    kcb = getattr(opts, "availability_k_client_base", None)
    if kr is None and kc is None and kcb is None:
        return None
    base = getattr(opts, "availability_k", None)
    client = kc if kc is not None else base

    def pick(role):
        if role in ("ROUTER", "ROUTER_LATE"):
            return kr if kr is not None else base
        if role == "CLIENT_BASE":
            return kcb if kcb is not None else (kr if kr is not None else client)
        return client

    roles = ("ROUTER", "ROUTER_LATE", "CLIENT_BASE", "CLIENT", "CLIENT_MUTE",
             "TRACKER", "SENSOR", "TAK")
    return {r: pick(r) for r in roles}


def _availability_class_scale(opts):
    """Per-source availability multipliers from repeatable `SOURCE=M` arguments."""
    values = getattr(opts, "availability_class_scale", None)
    if not values:
        return None
    parsed = {}
    for entry in values:
        label, sep, value = entry.partition("=")
        if not sep or not label or not value:
            raise ValueError(
                f"--availability-class-scale wants SOURCE=M, not {entry!r}")
        try:
            parsed[label] = float(value)
        except ValueError:
            raise ValueError(
                f"--availability-class-scale wants a number for {label!r}, not {value!r}")
    return parsed


def _availability_evidence_scale(opts):
    """Per-evidence-class availability multipliers from repeatable `EVIDENCE=M` arguments."""
    entries = getattr(opts, "availability_evidence_scale", None)
    return _parse_evidence_scale(entries)


def _parse_evidence_scale(entries):
    """Parse and validate repeatable `EVIDENCE=M` entries (or an already parsed mapping)."""
    if not entries:
        return None
    if isinstance(entries, dict):
        items = list(entries.items())
    else:
        items = []
        for entry in entries:
            label, sep, value = str(entry).partition("=")
            if not sep or not label or not value:
                raise ValueError(
                    f"--availability-evidence-scale wants EVIDENCE=M, not {entry!r}")
            items.append((label, value))
    parsed = {}
    for label, value in items:
        try:
            number = float(value)
        except (TypeError, ValueError):
            raise ValueError(
                "--availability-evidence-scale wants a number for "
                f"{label!r}, not {value!r}") from None
        if not math.isfinite(number) or number <= 0.0:
            raise ValueError(
                "--availability-evidence-scale must be a finite number greater than 0, "
                f"not {value!r} for {label!r}")
        parsed[str(label)] = number
    return parsed


def _relay_presence_base_value(opts):
    """The validated relay-presence base factor; default off returns None."""
    value = getattr(opts, "relay_presence_base", None)
    if value is None:
        return None
    try:
        value = float(value)
    except (TypeError, ValueError):
        raise ValueError(
            f"--relay-presence-base must be a number, not {value!r}") from None
    if not math.isfinite(value) or value <= 0.0:
        raise ValueError(
            f"--relay-presence-base must be a finite number greater than 0, not {value!r}")
    return value


def _scale_presence(value, factor):
    """Scale a stored availability, clamping to 0.02-0.98 inside that range only."""
    original = float(value)
    scaled = original * float(factor)
    low = 0.02 if original >= 0.02 else 0.0
    high = max(0.98, original)
    return min(high, max(low, scaled))


class _SnrStretchPivotAction(argparse.Action):
    """Store the pivot and mark it explicit so a pivot without a stretch is refused."""

    def __call__(self, parser, namespace, values, option_string=None):
        setattr(namespace, self.dest, values)
        setattr(namespace, "_snr_stretch_pivot_given", True)


def _snr_stretch_values(opts):
    """The validated (stretch, pivot) pair; default off returns (None, None)."""
    stretch = getattr(opts, "snr_stretch_s", None)
    pivot = getattr(opts, "snr_stretch_pivot", -12.0)
    if stretch is None:
        if getattr(opts, "_snr_stretch_pivot_given", False):
            raise ValueError("--snr-stretch-pivot needs --snr-stretch")
        if pivot is not None and float(pivot) != -12.0:
            raise ValueError("--snr-stretch-pivot needs --snr-stretch")
        return None, None
    try:
        stretch = float(stretch)
    except (TypeError, ValueError):
        raise ValueError(f"--snr-stretch must be a number, not {stretch!r}") from None
    if not math.isfinite(stretch) or stretch <= 0.0:
        raise ValueError(
            f"--snr-stretch must be a finite number greater than 0, not {stretch!r}")
    pivot = -12.0 if pivot is None else float(pivot)
    if not math.isfinite(pivot):
        raise ValueError(f"--snr-stretch-pivot must be finite, not {pivot!r}")
    return stretch, pivot


def validate_snr_stretch_options(opts):
    """SNR stretch is a positive factor; a pivot without the stretch is refused."""
    _snr_stretch_values(opts)


def validate_outside_entry_options(opts):
    """Outside entry mode is replay (default off), hop0 (first in-world hearer) or direct."""
    mode = getattr(opts, "outside_entry_mode", "replay")
    if mode not in ("replay", "hop0", "direct"):
        raise ValueError(
            f"--outside-entry-mode must be replay, hop0 or direct, not {mode!r}")
    orphan = getattr(opts, "outside_orphan_tail_hop", None)
    if orphan is not None:
        if isinstance(orphan, bool) or not isinstance(orphan, int) or orphan < 0:
            raise ValueError(
                f"--outside-orphan-tail-hop must be an integer >= 0, not {orphan!r}")


def _hidden_population_scale_value(opts):
    """The validated hidden-population scale; absent is None and 0 is the explicit identity."""
    value = getattr(opts, "hidden_population_scale", None)
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(
            f"--hidden-population-scale must be a finite number >= 0, not {value!r}")
    try:
        value = float(value)
    except (TypeError, ValueError):
        raise ValueError(
            f"--hidden-population-scale must be a finite number >= 0, not {value!r}") from None
    if not math.isfinite(value) or value < 0.0:
        raise ValueError(
            f"--hidden-population-scale must be a finite number >= 0, not {value!r}")
    return value


def validate_hidden_population_options(opts):
    """The hidden-population scale is non-negative; H=0 is the explicit identity control."""
    _hidden_population_scale_value(opts)


def load_hidden_population_overlay(path=None):
    """Load the frozen hidden overlay and return (document, file sha256)."""
    overlay_path = Path(path) if path is not None else HIDDEN_OVERLAY_PATH
    raw = overlay_path.read_bytes()
    doc = json.loads(raw)
    if doc.get("schema") != "sfpp-hidden-population-v1":
        raise ValueError(f"not a hidden-population overlay: {overlay_path}")
    nodes = doc.get("nodes") or []
    links = doc.get("links") or []
    if len(nodes) != int(doc.get("hidden_node_count") or -1):
        raise ValueError("hidden-population overlay node count mismatch")
    if len(links) != int(doc.get("hidden_link_count") or -1):
        raise ValueError("hidden-population overlay link count mismatch")
    return doc, hashlib.sha256(raw).hexdigest()


def select_hidden_active_nodes(indices, scale):
    """Nested active hidden senders: lowest SHA-256 digest of hidden-population-v1|<index>."""
    ordered = sorted({int(index) for index in indices})
    count = min(
        len(ordered),
        int(round(HIDDEN_POPULATION_SCALE * HIDDEN_POPULATION_CENSUS_GAP * float(scale))),
    )
    if count <= 0:
        return []
    ranked = sorted(ordered, key=lambda index: (
        hashlib.sha256(f"hidden-population-v1|{index}".encode("utf-8")).digest(),
        index,
    ))
    return sorted(ranked[:count])


def _hidden_base_table(scenario):
    return T.node_table_hash(
        [{"index": index, "role": role}
         for index, role in enumerate(scenario.roles)])


def apply_hidden_population(scenario, scale, overlay_path=None):
    """Apply the frozen hidden-node overlay at scale H; off/H=0 returns the scenario untouched."""
    if scale is None:
        return scenario, None
    if isinstance(scale, bool):
        raise ValueError(
            f"--hidden-population-scale must be a finite number >= 0, not {scale!r}")
    value = float(scale)
    if not math.isfinite(value) or value < 0.0:
        raise ValueError(
            f"--hidden-population-scale must be a finite number >= 0, not {scale!r}")
    if value == 0.0:
        return scenario, None
    if scenario is None or not getattr(scenario, "points", None):
        raise ValueError("--hidden-population-scale needs a topology world")
    if getattr(scenario, "hidden_node_start", 0):
        raise ValueError("hidden-population overlay is already applied")
    doc, digest = load_hidden_population_overlay(overlay_path)
    base_count = len(scenario.points)
    if (base_count != int(doc["base_node_count"])
            or _hidden_base_table(scenario) != doc["base_node_table"]):
        raise ValueError(
            "--hidden-population-scale overlay is for "
            f"{doc['base_world']} ({doc['base_node_count']} nodes, "
            f"table {doc['base_node_table']})")
    hidden_nodes = sorted(doc["nodes"], key=lambda row: int(row["index"]))
    start = int(doc["hidden_node_start"])
    if start != base_count or [int(row["index"]) for row in hidden_nodes] != list(
            range(start, start + len(hidden_nodes))):
        raise ValueError("hidden-population overlay node indices are not contiguous from base")
    indices = [int(row["index"]) for row in hidden_nodes]
    active_list = select_hidden_active_nodes(indices, value)
    active = set(active_list)
    points = list(scenario.points) + [
        (float(row["x"]), float(row["y"])) for row in hidden_nodes]
    roles = list(scenario.roles) + [str(row["role"]) for row in hidden_nodes]
    relay_only = list(scenario.relay_only) + [
        int(row["index"]) not in active for row in hidden_nodes]
    antenna_height = list(scenario.antenna_height) + [
        float(row.get("height_m") or 0.0) for row in hidden_nodes]
    antenna_gain = list(scenario.antenna_gain) + [
        float(row.get("gain_db") or 0.0) for row in hidden_nodes]
    noise_level = list(scenario.noise_level) + [
        float(row.get("noise_dbm") if row.get("noise_dbm") is not None else -109.5)
        for row in hidden_nodes]
    links = dict(scenario.links)
    availability = dict(scenario.link_availability)
    availability_source = dict(scenario.link_availability_source)
    availability_base = dict(scenario.link_availability_base)
    availability_base_kind = dict(scenario.link_availability_base_kind)
    evidence = dict(scenario.link_evidence_class)
    for row in doc["links"]:
        pair = (int(row["a"]), int(row["b"]))
        if pair in links:
            raise ValueError(f"hidden-population overlay duplicates link {pair}")
        links[pair] = float(row["snr"])
        if row.get("avail") is not None:
            avail = float(row["avail"])
            availability[pair] = avail
            availability_source[pair] = str(row.get("avail_source") or "")
            availability_base[pair] = float(row.get("avail_base", avail))
            availability_base_kind[pair] = str(
                row.get("avail_base_kind") or "hidden-frozen")
        if row.get("evidence_class") is not None:
            evidence[pair] = str(row["evidence_class"])
    added = len(hidden_nodes)
    out = replace(
        scenario,
        points=points,
        antenna_height=antenna_height,
        absolute_altitude=(
            list(scenario.absolute_altitude) + [None] * added
            if scenario.absolute_altitude else scenario.absolute_altitude),
        roles=roles,
        relay_only=relay_only,
        antenna_gain=antenna_gain,
        noise_level=noise_level,
        links=links,
        link_availability=availability,
        link_availability_source=availability_source,
        link_availability_base=availability_base,
        link_availability_base_kind=availability_base_kind,
        link_evidence_class=evidence,
        rebroadcast_modes=(
            list(scenario.rebroadcast_modes) + [None] * added
            if scenario.rebroadcast_modes else scenario.rebroadcast_modes),
        position_change_share=(
            list(scenario.position_change_share) + [0.0] * added
            if scenario.position_change_share else scenario.position_change_share),
        nobit=list(scenario.nobit) + [False] * added if scenario.nobit else scenario.nobit,
        ignore_relays=(
            list(scenario.ignore_relays) + [[] for _ in range(added)]
            if scenario.ignore_relays else scenario.ignore_relays),
        foreign=(
            list(scenario.foreign) + [{} for _ in range(added)]
            if scenario.foreign else scenario.foreign),
        hidden_node_start=start,
    )
    meta = {
        "scale": value,
        "active_count": len(active_list),
        "active_nodes_sha256": hashlib.sha256(
            ",".join(str(index) for index in active_list).encode("utf-8")
        ).hexdigest(),
        "hidden_node_start": start,
        "hidden_node_count": added,
        "hidden_link_count": len(doc["links"]),
        "hidden_links_with_availability": int(
            doc.get("hidden_links_with_availability") or 0),
        "overlay": "sfpp/fixtures/hidden-population-v43.json",
        "overlay_sha256": digest,
        "origin_class": "hidden",
    }
    return out, meta


def _snr_stretch_links(links, stretch=None, pivot=-12.0):
    """Scale every directed link's SNR about `pivot`; default off returns `links` untouched."""
    if stretch is None:
        return links
    if links is None:
        return None
    stretch = float(stretch)
    if not math.isfinite(stretch) or stretch <= 0.0:
        raise ValueError(
            f"--snr-stretch must be a finite number greater than 0, not {stretch!r}")
    pivot = float(pivot)
    if not math.isfinite(pivot):
        raise ValueError(f"--snr-stretch-pivot must be finite, not {pivot!r}")
    return {
        pair: round(pivot + stretch * (float(snr) - pivot), 3)
        for pair, snr in links.items()
    }


def _apply_forward_avail_factor(values, kinds, factor):
    """Directional dial for synthesised-forward rows: factor times the reverse pair's value.

    `factor` None is the legacy behaviour and returns the topology mapping untouched. Explicit
    steps 0..1 replace every pair whose basis label is `synthesised-forward` with
    `factor * values[(b, a)]` (the reverse pair's value in the selected field), leaving all other
    rows unchanged. Factor 1.0 equals the reverse value (the cap to the reverse pair), which is
    not the legacy identity unless the topology already carried that value; only leaving the
    flag unset keeps the legacy topology values byte-identical. A missing reverse row is
    refused rather than silently inventing a value.
    """
    if factor is None:
        return values
    factor = float(factor)
    if not 0.0 <= factor <= 1.0:
        raise ValueError("--forward-avail-factor must be between 0 and 1")
    out = dict(values)
    for pair in values:
        if kinds.get(pair) != "synthesised-forward":
            continue
        reverse = values.get((pair[1], pair[0]))
        if reverse is None:
            raise ValueError(
                "--forward-avail-factor needs a reverse availability value for "
                f"synthesised-forward link {pair}"
            )
        out[pair] = factor * float(reverse)
    return out


def _availability_field_pair(scenario, field="avail", forward_factor=None,
                             relay_presence_base=None, evidence_scale=None):
    """The per-pair values and source labels for the requested availability field.

    `avail` is the presence-model value every v4 world carries. `avail_base` is the optional
    three-step value (`avail_base` / `avail_base_kind`) beside it. The class label stays the
    presence `avail_source` on both fields, so the table exemption and the class scale see the
    same links; `avail_base_kind` is carried for reporting only. `forward_factor`, when not
    None, scales synthesised-forward rows to that factor of their reverse pair's value in the
    selected field; `relay_presence_base` scales router-touching links; `evidence_scale` scales
    links of matching topology evidence class. The default leaves the topology values untouched.
    """
    sources = getattr(scenario, "link_availability_source", None) or {}
    if field != "avail_base":
        values = getattr(scenario, "link_availability", None) or {}
        if forward_factor is not None:
            values = _apply_forward_avail_factor(values, sources, forward_factor)
    else:
        values = getattr(scenario, "link_availability_base", None) or {}
        present = getattr(scenario, "link_availability", None) or {}
        if not values:
            name = getattr(scenario, "name", None) or "the world"
            raise ValueError(
                f"--availability-field avail_base needs a world that carries avail_base; "
                f"{name} has none"
            )
        missing = [pair for pair in present if pair not in values]
        if missing:
            name = getattr(scenario, "name", None) or "the world"
            raise ValueError(
                f"--availability-field avail_base needs avail_base on every link: {name} has "
                f"{len(missing)} of {len(present)} links without it"
            )
        if forward_factor is not None:
            kinds = getattr(scenario, "link_availability_base_kind", None) or sources
            values = _apply_forward_avail_factor(values, kinds, forward_factor)
    if relay_presence_base is not None:
        base = _relay_presence_base_value(
            argparse.Namespace(relay_presence_base=relay_presence_base))
        roles = getattr(scenario, "roles", None) or ()
        router_roles = ("ROUTER", "ROUTER_LATE")

        def touches_router(pair):
            return any(
                0 <= int(node) < len(roles) and roles[int(node)] in router_roles
                for node in pair
            )

        values = {
            pair: _scale_presence(value, base) if touches_router(pair) else value
            for pair, value in values.items()
        }
    if evidence_scale is not None:
        scales = _parse_evidence_scale(evidence_scale)
        classes = getattr(scenario, "link_evidence_class", None) or {}

        values = {
            pair: _scale_presence(value, scales[classes[pair]])
            if classes.get(pair) in scales else value
            for pair, value in values.items()
        }
    return values, sources


def validate_availability_options(opts):
    """The availability flags a plain parser cannot check against each other."""
    forward = getattr(opts, "forward_avail_factor", None)
    if forward is not None and not 0.0 <= float(forward) <= 1.0:
        raise ValueError("--forward-avail-factor must be between 0 and 1")
    _relay_presence_base_value(opts)
    _availability_evidence_scale(opts)
    M.validate_availability(
        availability_k=getattr(opts, "availability_k", None),
        availability_k_by_role=_availability_k_by_role(opts),
        availability_first_hop_only=getattr(opts, "availability_first_hop_only", False),
        availability_after_first_hop=getattr(opts, "availability_after_first_hop", False),
        availability_k_first_hop=getattr(opts, "availability_k_first_hop", None),
        availability_k_after_first_hop=getattr(opts, "availability_k_after_first_hop", None),
        availability_h_first_hop=getattr(opts, "availability_h_first_hop", None),
        availability_j_after_first_hop=getattr(opts, "availability_j_after_first_hop", None),
        availability_model=getattr(opts, "availability_model", "exponent"),
        snr_jitter=getattr(opts, "snr_jitter", False),
        snr_jitter_default_sd=getattr(
            opts, "snr_jitter_default_sd", M.SNR_JITTER_DEFAULT_SD_DB),
        availability_uniform_sources=getattr(opts, "availability_uniform_sources", False),
        availability_scale=getattr(opts, "availability_scale", 1.0),
        availability_constant=getattr(opts, "availability_constant", None),
        availability_class_scale=_availability_class_scale(opts),
    )


def _rx_crc_share(text):
    try:
        value = float(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"not a number: {text!r}") from exc
    if not 0.0 <= value <= 1.0:
        raise argparse.ArgumentTypeError(f"must be in 0..1, not {text!r}")
    return value


def validate_source_fit_options(opts):
    """A source hop map only means something together with --source-fit."""
    if getattr(opts, "source_hop_map", None) and not getattr(opts, "source_fit", None):
        raise ValueError("--source-hop-map needs --source-fit")


def validate_rx_busy_options(opts):
    """Validate the receive busy-mode switches before a run starts."""
    M.validate_rx_busy(
        getattr(opts, "rx_busy_mode", "legacy"),
        getattr(opts, "rx_crc_share", 0.0),
    )
    M.validate_busy_union(getattr(opts, "busy_union", "exact"))


def _unseen_traffic_scale(text):
    try:
        value = float(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"not a number: {text!r}") from exc
    if not 0.0 <= value <= 1.0:
        raise argparse.ArgumentTypeError(f"must be in 0..1, not {text!r}")
    return value


def load_unseen_traffic_targets(path):
    """Load the per-node unseen-traffic target map (channel-time points at scale 1)."""
    if not path:
        raise ValueError("--unseen-traffic-scale > 0 needs --unseen-traffic-target-file")
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except OSError as exc:
        raise ValueError(f"cannot read unseen-traffic target file {path}: {exc}") from exc
    except ValueError as exc:
        raise ValueError(f"invalid unseen-traffic target file {path}: {exc}") from exc
    raw = data.get("targets") if isinstance(data, dict) and "targets" in data else data
    if not isinstance(raw, dict) or not raw:
        raise ValueError("unseen-traffic target file must carry a non-empty targets map")
    targets = {}
    for key, value in raw.items():
        try:
            index = int(key)
        except (TypeError, ValueError):
            raise ValueError(f"unseen-traffic target node index is not an integer: {key!r}")
        try:
            val = float(value)
        except (TypeError, ValueError):
            raise ValueError(f"unseen-traffic target for node {index} is not a number")
        if not math.isfinite(val) or not 0.0 <= val <= 100.0:
            raise ValueError(
                f"unseen-traffic target for node {index} must be in 0..100, not {value!r}"
            )
        targets[index] = val
    return targets


def _unseen_targets_for(opts):
    scale = float(getattr(opts, "unseen_traffic_scale", 0.0) or 0.0)
    if scale <= 0.0:
        return M.validate_unseen_traffic(scale, {})
    targets = load_unseen_traffic_targets(
        getattr(opts, "unseen_traffic_target_file", None)
    )
    return M.validate_unseen_traffic(scale, targets)


def validate_unseen_traffic_options(opts):
    """Validate the load-only unseen-traffic dial before a run starts."""
    _unseen_targets_for(opts)


def _nonnegative_float(text):
    try:
        value = float(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"not a number: {text!r}") from exc
    if not math.isfinite(value) or value < 0.0:
        raise argparse.ArgumentTypeError(f"must be a non-negative finite number, not {text!r}")
    return value


def validate_unmeasured_options(opts):
    """Validate the load-only unmeasured-link dials before a run starts."""
    M.validate_unmeasured_links(
        getattr(opts, "unmeasured_links", False),
        getattr(opts, "unmeasured_density", 1.0),
        getattr(opts, "unmeasured_fade_db", 2.0),
        getattr(opts, "unmeasured_shadow_db", M.UNMEASURED_SHADOW_SD_DB),
    )


def _hidden_population_mix():
    """The outside census profile's classes with per-node rates on hidden indices 290..1047."""
    doc = T.profile_document("westcoast-capture-outside")
    out = []
    for row in doc.get("classes") or []:
        row = dict(row)
        rates = row.get("node_rates") or {}
        if rates:
            remapped = {}
            for key, rate in rates.items():
                old = int(key)
                if old >= 314:
                    remapped[str(old - HIDDEN_POPULATION_OLD_OFFSET)] = float(rate)
            row["node_rates"] = remapped
        out.append(T._class_from_json(row))
    return tuple(out)


LENGTH_DEFAULTS_MODE = "capture"


def fill_length_defaults(opts):
    mode = getattr(opts, "length_defaults", "legacy")
    opts.length_defaults = mode
    if mode == "capture":
        for name, value in (("paired_demand", True), ("length_model", "empirical"),
                            ("replay_text_identity", "on"), ("payload_free_texts", "count"),
                            ("firmware_lengths", True)):
            if not hasattr(opts, name):
                setattr(opts, name, value)
    else:
        for name, value in (("payload_free_texts", "ignore"), ("firmware_lengths", False),
                            ("hidden_dm_model", None)):
            if not hasattr(opts, name):
                setattr(opts, name, value)
    return opts


class LengthDefaultsParser(argparse.ArgumentParser):
    def parse_known_args(self, args=None, namespace=None):
        opts, remaining = super().parse_known_args(args, namespace)
        return fill_length_defaults(opts), remaining


def resolve_capture_inputs(opts, profile_name):
    if getattr(opts, "length_defaults", LENGTH_DEFAULTS_MODE) != "capture":
        return
    if not T.profile_exists(profile_name) or not T.profile_document(profile_name).get("length_model"):
        raise ValueError("capture defaults require a profile with a linked length model")
    root = Path(__file__).resolve().parent
    cwd = Path.cwd()

    def input_path(path):
        return str(path.relative_to(cwd) if path.is_relative_to(cwd) else path)

    v44 = profile_name == "westcoast-v4-4-relays-measured"
    if not hasattr(opts, "hidden_dm_model"):
        opts.hidden_dm_model = input_path(root/"profiles/hidden-dm-v44.json") if v44 else None
    if not v44:
        return
    for flag in ("replay", "source_fit"):
        value = getattr(opts, flag, None)
        if not value:
            continue
        path = Path(value).resolve()
        if path.parent not in (root/"replays", root/"fidelity"):
            continue
        stem = path.stem.removesuffix("-legacy").removesuffix("-pplen")
        candidate = root/"fidelity-v2"/(stem+"-pplen.json")
        if candidate.is_file():
            setattr(opts, flag, input_path(candidate))
    value = getattr(opts, "observer_uptime_mask", None)
    if value:
        path = Path(value).resolve()
        world = root/"worlds/275_westcoast-v4-4"
        if path.parent == world:
            if path.name.endswith("-mask-all44.json"):
                opts.observer_uptime_mask = input_path(root/"fidelity/fidelity-mask-all.json")
            elif path in sorted(world.glob("*-mask-heldout-*.json")):
                index = sorted(world.glob("*-mask-heldout-*.json")).index(path)+1
                opts.observer_uptime_mask = input_path(root/f"fidelity/fidelity-mask-held-{index:02}.json")


def validate_capture_replay(opts, doc):
    if getattr(opts, "length_defaults", LENGTH_DEFAULTS_MODE) == "capture":
        if any(not row.get("sampling_ref") or not row.get("length_source") for row in doc["packets"]):
            raise ValueError("capture defaults require reconstructed replay lengths and stable sampling references")


def validate_length_model(model, data, profile, profile_name, node_count, topology):
    if not model.get("classes") or model.get("profile") != profile_name:
        raise ValueError("length profile does not match traffic profile")
    if model.get("schema") == "sfpp-length-v1":
        if model.get("nodes_count") != node_count:
            raise ValueError("length profile does not match node count")
        return
    if model.get("schema") != "sfpp-length-v2" or profile is None:
        raise ValueError("unsupported length profile schema")
    linked = profile.get("length_model") or {}
    if linked.get("sha256") != hashlib.sha256(data).hexdigest():
        raise ValueError("length model digest does not match profile declaration")
    canonical = dict(profile)
    canonical.pop("length_model", None)
    digest = hashlib.sha256(json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    if model.get("profile_sha256") != digest:
        raise ValueError("length model belongs to a different traffic profile")
    if model.get("scope") == "class_only":
        if model.get("nodes") or model.get("nodes_count") is not None:
            raise ValueError("class-only model cannot contain world node histograms")
        return
    if model.get("scope") != "world" or model.get("nodes_count") != node_count or not topology:
        raise ValueError("length model does not match world scope")
    path = Path(topology)
    index = path.with_name("index_map.json")
    if not index.is_file() or hashlib.sha256(index.read_bytes()).hexdigest() != model.get("index_map_sha256"):
        raise ValueError("length model ordered index map differs")
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != model.get("topology_sha256"):
        base = path.with_name("topology.json")
        if path.name != "topology-dedup.json" or not base.is_file():
            raise ValueError("length model topology differs")
        base_data = base.read_bytes()
        if hashlib.sha256(base_data).hexdigest() != model.get("topology_sha256"):
            raise ValueError("length model base topology differs")
        # Position deduplication changes report shares within the same ordered world.
        nodes = json.loads(data)["nodes"]
        for node in nodes:
            node.pop("position_change_share", None)
        if nodes != json.loads(base_data)["nodes"]:
            raise ValueError("length model variant node table differs")
    if any(not 0 <= int(n) < node_count for n in model.get("nodes", {})):
        raise ValueError("length model node outside world")


def _traffic_class(opts, cls):
    """One mix entry with any command-line rate override applied, per class."""
    if cls.name == "dm":
        rate = float(getattr(opts, "dm_per_hour", 0.0))
        if rate > 0:
            # An explicit rate wins over the profile's per-node and per-role tables (all zero in v4-4).
            return replace(cls, per_hour=rate, node_rates=(), role_rates=(), role_spread=())
        return replace(cls, per_hour=rate)
    interval_option = {
        "position": "position_interval_s",
        "telemetry": "telemetry_interval_s",
        "nodeinfo": "nodeinfo_interval_s",
    }.get(cls.name)
    if cls.name == "text":
        rate = getattr(opts, "text_per_hour", None)
        if rate is not None:
            # An explicit rate is one population rate; it wins over the profile's per-role table.
            cls = replace(cls, per_hour=float(rate), role_rates=())
    elif interval_option:
        seconds = getattr(opts, interval_option, None)
        if seconds is not None and float(seconds) > 0:
            # An explicit interval is a single population rate and wins over the per-role table.
            cls = replace(
                cls,
                per_hour=3600.0 / float(seconds),
                role_rates=(),
                role_spread=(),
                node_rates=(),
            )
            # A router's position cannot go below 12 h on the default channel; telemetry may.
            if cls.name == "position":
                cls = replace(cls, router_per_hour=3600.0 / max(float(seconds), 43200.0))
            elif cls.name == "telemetry":
                cls = replace(cls, router_per_hour=3600.0 / float(seconds))
        elif (
            getattr(opts, "observed_per_role_rates", False)
            and not cls.role_spread
            and not cls.node_rates
            and cls.name in T.OBSERVED_ROLE_SPREAD
        ):
            cls = replace(
                cls, role_spread=tuple(T.OBSERVED_ROLE_SPREAD[cls.name].items())
            )
    if not getattr(opts, "observed_per_role_rates", True):
        cls = replace(cls, node_rates=())
    if getattr(opts, "broadcast_interval_s", None):
        # One interval for every device class is an explicit scenario; it wins over the
        # capture's per-node schedule.
        cls = replace(cls, node_rates=())
    if cls.name in (getattr(opts, "archive_class", []) or []):
        cls = replace(cls, archived=True)
    return cls


def _add_invisible(mix, scale):
    """Add an invisible twin of every broadcast class at `scale` x its visible rate.

    The twins are on air and relayed exactly like the visible classes, but their packets are
    flagged invisible so they never enter observer_packets or the Target 1/3 counts.
    """
    if scale <= 0:
        return mix
    out = list(mix)
    for cls in mix:
        if cls.directed or cls.nolora or cls.hop_limit_zero or cls.invisible:
            continue
        out.append(
            replace(
                cls,
                name=cls.name + "_invisible",
                per_hour=cls.per_hour * scale,
                router_per_hour=(None if cls.router_per_hour is None else cls.router_per_hour * scale),
                node_rates=tuple((i, r * scale) for i, r in cls.node_rates),
                role_rates=tuple((role, r * scale) for role, r in cls.role_rates),
                role_spread=tuple(
                    (role, (v[0], v[1] * scale, v[2] * scale, v[3] * scale, v[4] * scale))
                    for role, v in cls.role_spread
                ),
                invisible=True,
            )
        )
    return tuple(out)


def sketch_bytes(capacity, width_bits):
    return int(math.ceil(capacity * width_bits / 8.0))


def truncated_short_id(message_hash, width_bits):
    """The sketch member at a chosen short-ID width.

    Masked rather than re-fielded, which reproduces what the width controls - MODEL.md.
    """
    sid = short_id(message_hash)
    if width_bits >= 32:
        return sid
    mask = (1 << width_bits) - 1
    narrowed = sid & mask
    return narrowed or 1  # zero is not a representable member


BREAKDOWN_KEYS = ("own_tx", "rx_first", "rx_dup", "rx_all", "background")


def mean_breakdown(samples):
    """Average each channel-utilisation category over the run's samples for one node."""
    n = len(samples)
    keys = list(BREAKDOWN_KEYS)
    if any("rx_unseen" in s for s in samples):
        keys.append("rx_unseen")
    if not n:
        return {k: None for k in keys}
    return {k: round(sum(s.get(k, 0.0) for s in samples) / n, 4) for k in keys}


def router_trace_rows(nodes, util_samples, breakdown_samples, gate_blocks=None):
    """Per-router chutil stats plus the run's mean split (own TX / RX first / RX dup / RX_ALL / background)."""
    rows = []
    for i, node in enumerate(nodes):
        if node.role not in ("ROUTER", "ROUTER_LATE", "CLIENT_BASE"):
            continue
        samples = util_samples[i] if i < len(util_samples) else []
        bd = breakdown_samples[i] if i < len(breakdown_samples) else []
        rows.append(
            {
                "index": i,
                "role": node.role,
                "n": len(samples),
                "over25": round(sum(1 for x in samples if x > 25) / max(1, len(samples)), 3),
                "over40": round(sum(1 for x in samples if x > 40) / max(1, len(samples)), 3),
                "min": round(min(samples), 1) if samples else None,
                "max": round(max(samples), 1) if samples else None,
                "mean": round(sum(samples) / len(samples), 2) if samples else None,
                "breakdown": mean_breakdown(bd),
                "gate_blocks": (
                    gate_blocks[i]
                    if gate_blocks is not None and i < len(gate_blocks)
                    else 0
                ),
            }
        )
    return rows


class Placement:
    """Where the SF++ servers go. Each strategy answers a different version of the question."""

    @staticmethod
    def spread(mesh, count, rng, hops=None):
        """Farthest-point: take the node furthest from everything already chosen."""
        n = len(mesh.nodes)
        chosen = [max(range(n), key=lambda i: mesh.nodes[i].x + mesh.nodes[i].y)]
        while len(chosen) < count:
            chosen.append(
                max(
                    range(n),
                    key=lambda i: min(
                        math.dist(mesh.nodes[i].position(), mesh.nodes[c].position())
                        for c in chosen
                    ),
                )
            )
        return chosen

    @staticmethod
    def routers(mesh, count, rng, hops=None):
        """Every router is a server, best-connected first. `count` caps it."""
        routers = [i for i, node in enumerate(mesh.nodes) if node.role == M.ROUTER]
        routers.sort(key=lambda i: -len(mesh.neighbours[i]))
        return routers[:count] if count else routers

    @staticmethod
    def alternate_routers(mesh, count, rng, hops=None):
        """Every other router, by descending degree, so the servers are not adjacent."""
        routers = [i for i, node in enumerate(mesh.nodes) if node.role == M.ROUTER]
        routers.sort(key=lambda i: -len(mesh.neighbours[i]))
        return routers[::2][:count] if count else routers[::2]

    @staticmethod
    def beside_router(mesh, count, rng, hops=None):
        """A plain client one hop from each router - the 'off to the side of a router' case.

        It hears most of what the router hears without competing with it for the channel.
        """
        routers = [i for i, node in enumerate(mesh.nodes) if node.role == M.ROUTER]
        routers.sort(key=lambda i: -len(mesh.neighbours[i]))
        out = []
        for r in routers:
            for peer in sorted(
                mesh.neighbours[r], key=lambda i: -len(mesh.neighbours[i])
            ):
                if mesh.nodes[peer].role != M.ROUTER and peer not in out:
                    out.append(peer)
                    break
            if count and len(out) >= count:
                break
        return out[:count] if count else out

    @staticmethod
    def random_clients(mesh, count, rng, hops=None):
        """Ordinary nodes, chosen at random - the control for every deliberate arrangement."""
        clients = [i for i, node in enumerate(mesh.nodes) if node.role != M.ROUTER]
        return rng.sample(clients, min(count, len(clients)))

    @staticmethod
    def random_any(mesh, count, rng, hops=None):
        """Any node at all, chosen at random, whatever it already is.

        Bounded only by the node count, so it asks how the archive scales - MODEL.md.
        """
        return rng.sample(range(len(mesh.nodes)), min(count, len(mesh.nodes)))

    @staticmethod
    def every_nth(mesh, count, rng, hops=None, stride=3):
        """Every stride-th node along the mesh's own principal axis, ends included.

        The deliberate arrangement a line or a corridor asks for, and the one `spread` cannot
        make: farthest-point walks outwards from a corner rather than along the axis.
        """
        n = len(mesh.nodes)
        # Whichever coordinate the mesh is actually long in, so the order is along it and not
        # across it. On a line that is placement order; on a square either is arbitrary anyway.
        xs = [node.x for node in mesh.nodes]
        ys = [node.y for node in mesh.nodes]
        along = (
            (lambda i: (mesh.nodes[i].x, mesh.nodes[i].y))
            if max(xs) - min(xs) >= max(ys) - min(ys)
            else (lambda i: (mesh.nodes[i].y, mesh.nodes[i].x))
        )
        order = sorted(range(n), key=along)
        chosen = order[:: max(1, int(stride))]
        return chosen[:count] if count else chosen

    @staticmethod
    def hops_apart(mesh, count, rng, hops=3):
        """Servers whose pairwise separation is as close to `hops` as the graph allows."""
        n = len(mesh.nodes)
        start = max(range(n), key=lambda i: len(mesh.neighbours[i]))
        chosen = [start]
        while len(chosen) < count:
            best, best_error = None, None
            for candidate in range(n):
                if candidate in chosen:
                    continue
                depth = mesh.hops_from([candidate])
                separations = [depth.get(c) for c in chosen]
                if any(s is None for s in separations):
                    continue
                error = sum(abs(s - hops) for s in separations)
                if best_error is None or error < best_error:
                    best, best_error = candidate, error
            if best is None:
                break
            chosen.append(best)
        return chosen

    BY_NAME = {
        "spread": spread.__func__,
        "routers": routers.__func__,
        "alternate-routers": alternate_routers.__func__,
        "beside-router": beside_router.__func__,
        "random-clients": random_clients.__func__,
        "random-any": random_any.__func__,
        "hops-apart": hops_apart.__func__,
        "every-nth": every_nth.__func__,
    }

    # Strategies whose reach is set by the mesh rather than by the request, so asking for more than
    # the mesh can offer is answered with what it has. Named here so a run can say so out loud
    # instead of quietly returning a shorter list.
    ROLE_BOUNDED = {"routers", "alternate-routers", "beside-router"}


class Counters:
    FIELDS = (
        "adverts",
        "advert_bytes",
        "item_requests",
        "item_request_bytes",
        "provides",
        "provide_bytes",
        "frames_sent",
        "frame_requests",
        "frames_resent",
        "frames_oversize",
        "frame_reassemblies",
        "frame_hash_mismatches",
        "enum_requests",
        "enum_request_bytes",
        "enum_provides",
        "enum_provide_bytes",
        "exchanges",
        "decode_failures",
        "misdecodes",
        "escalations",
        "checksum_closed",
        "checksum_open",
        "objects_moved",
        "silent_losses",
        "adverts_heard",
        "adverts_lost",
        "window_checksum_closed",
        "bystander_pickups",
        "replays_backfiled",
        "adverts_deferred",
        "chain_round_trips",
        "chain_walks_completed",
        "chain_walks_abandoned",
        "chain_cleared_backlog",
        "texts_rebroadcast",
        "links_speculated",
        "scratch_sent",
        "split_links_sent",
        "split_links_received",
        "dm_via_transport",
        "paced_frames",
        "paced_wait_ms",
        "collision_probes",
        "collision_suspected",
        "enum_suppressed",
        "enum_on_demand",
        "relay_dedupe_dropped",
        "hop_by_reach_frames",
        "reply_hop_limited_frames",
        "broadcast_item_frames",
        "adverts_dropped_busy",
        "busy_adverts_queued",
        "resend_missing_only",
        "overheard_recheck",
        "queue_busy_advert",
        "sid_collisions_met",
        "sid_collision_adverts",
        "wrong_decodes_met",
        "coded_frames",
        "coded_bytes",
        "coded_recovered",
        "sketch_requests",
        "sketch_request_bytes",
        "sketch_provides",
        "sketch_provide_bytes",
        "scratch_promoted",
        "overheard_suppressed",
        "enum_retries",
        "item_retries",
        "claims",
        "claim_suppressed",
        "duplicate_serves",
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
        "range_requests",
        "range_replies",
        "range_splits",
        "range_decode_over_capacity",
        "range_decode_checksum",
        "range_decode_collision",
        "range_fallbacks",
        "request_adverts",
        "request_advert_serves",
        "request_advert_fallbacks",
        "request_advert_frames",
        "reply_seq_frames",
        "reply_seq_gap_reasks",
        "reply_seq_early_finishes",
        "reply_seq_not_held",
        "reply_seq_skipped",
        "bystander_requests",
        "whole_window_adverts",
        "whole_window_failures",
        "whole_window_skips",
        "duplicate_item_requests",
        "client_requests_no_archive",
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
        "auth_verified",
        "auth_aead",
        "auth_unsigned",
        "auth_too_long",
        "auth_unverifiable",
        "held_undispensable",
        "verified_hole",
        "serve_withheld",
        "auth_upgrades",
    )

    def __init__(self):
        for f in self.FIELDS:
            setattr(self, f, 0)

    def sr_bytes(self):
        return (
            self.advert_bytes
            + self.item_request_bytes
            + self.provide_bytes
            + self.enum_request_bytes
            + self.enum_provide_bytes
            + self.coded_bytes
            + self.window_digest_request_bytes
            + self.window_digest_bytes
        )

    def as_dict(self):
        d = {f: getattr(self, f) for f in self.FIELDS}
        d["sr_bytes"] = self.sr_bytes()
        return d


class Pacer:
    """One per-archive budget for every path that answers a request with several packets.

    D11's default is one frame per 10 s and at most 30 per 10 min, shared across replay frames,
    enum lists and item frames so concurrent exchanges cannot add up (plan §10). The chain is
    stop-and-wait and does not use it.
    """

    def __init__(self, interval_s=10.0, window_s=600.0, max_frames=30):
        self.interval_ms = float(interval_s) * 1000.0
        self.window_ms = float(window_s) * 1000.0
        self.max_frames = int(max_frames)
        self.last_ms = None
        self.times = []

    def next_ready(self, now):
        """When the next served frame may go, without spending a token or moving the clock."""
        while self.times and self.times[0] <= now - self.window_ms:
            self.times.pop(0)
        ready = now if self.last_ms is None else max(now, self.last_ms)
        if self.max_frames > 0 and len(self.times) >= self.max_frames:
            ready = max(ready, self.times[0] + self.window_ms)
        return ready

    def reserve(self, now):
        """The earliest time this archive may put the next served frame on the air."""
        ready = self.next_ready(now)
        self.last_ms = ready + self.interval_ms
        self.times.append(ready)
        return ready

    def spend_slot(self, now):
        """A refused send spends the drain slot but not the serve budget."""
        self.last_ms = now + self.interval_ms


class Server:
    """One SF++ node: a store, plus the reconciliation state the protocol needs.

    Bucket membership is per server, from local arrival order - MODEL.md.
    """

    def __init__(self, index, store, opts):
        self.index = index
        self.store = store
        self.opts = opts
        node_caps = dict(getattr(opts, "frame_body_max_node", None) or [])
        # The sender's own body cap, as each Portduino process reads its own sfpp_item_body_max.
        self.item_body_max = max(
            48,
            min(
                166,
                int(
                    node_caps.get(
                        index,
                        getattr(opts, "frame_body_max", FRAME_BODY_MAX),
                    )
                ),
            ),
        )
        self.held = {}  # message_hash -> counter as this server numbered it
        self.summary_version = 0
        self.bucket = {}  # message_hash -> bucket as this server assigns it
        self.next_counter = 0
        self.write_count = 0
        self.last_advert_write_count = 0
        self.item_request_inflight = {}
        self.retention_ms = 0.0
        self.window_ms = float(getattr(opts, "window_hours", 0.0) or 0.0) * 3600_000.0
        self.declared_retention_h = 0
        self.declared_window_h = 0
        self.tombstones = {}  # message_hash -> evicted_at_ms
        self.evicted_ids = set()
        self.interval_ms = opts.advert_interval_s * 1000.0
        self.next_bucket = 0
        self.tip = -1
        self.bucket_generation = {}
        self.advertised_generation = {}
        # Q2i Wsf: rolling advert intervals and the per-archive loss signal.
        self.shrink_level = 0
        self.shrink_interval = 0
        self.shrink_last_step = -SHRINK_STEP_COOLDOWN
        self.shrink_samples = []
        self.shrink_fail_total = 0
        self.shrink_decode_total = 0
        self.shrink_heard_total = 0
        self.shrink_last_fail = 0
        self.shrink_last_decode = 0
        self.shrink_last_heard = 0
        self.change_event_at = 0.0
        self.change_advert_at = 0.0
        self.pending_change_buckets = []
        self.on_demand_bucket = None
        self.busy_adverts = []
        self.sid_cache = {}
        self.matched = set()
        self.poisoned = set()
        self.sealed = set()  # buckets this server considers closed
        # (rx_time_ms, bucket) for objects heard directly, so a replay carrying heard_ago can be
        # searched into the bucket it belonged in rather than the current one.
        self.timeline = []
        # message_hash -> (first_heard_ms, [claims]). Holding both the heard copy and every claim
        # is what makes drift measurable, and what would catch a peer lying.
        self.provenance = {}
        if getattr(opts, "pacer_budget", "firmware") == "d11":
            pacer_interval, pacer_window, pacer_max = 10.0, 600.0, 30
        else:
            pacer_interval = getattr(opts, "pacer_interval_s", 20.0)
            pacer_window = getattr(opts, "pacer_window_s", 600.0)
            pacer_max = getattr(opts, "pacer_max_frames", 0)
        self.pacer = Pacer(
            interval_s=pacer_interval,
            window_s=pacer_window,
            max_frames=pacer_max,
        )
        # SfppServe.cpp's per-requester serve queues: requester -> frames still to send, drained
        # round-robin with a fair share of the archive's serve window.
        self.enum_tx_queues = {}
        self.enum_queue_order = []
        self.enum_queue_cursor = 0
        self.enum_queue_last_used = {}
        self.enum_serve_window_start = {}
        self.enum_serve_sent = {}
        self.lane_times = {"client": [], "archive": []}
        self.serve_drain_scheduled = False
        # Quarantined holes the peer's advert proves are its only difference, settled as matched.
        self.settled_quarantined = []
        # Per-row authentication evidence and what the row may be used for (active/held/hole).
        self.auth_class = {}
        self.auth_state = {}
        # peer -> the signature overhead that peer declared in its advert.
        self.peer_signature_overhead = {}
        # peer -> the archived-class mask it declared; at this firmware text-only is the empty mask.
        self.peer_archived_classes = {}
        # (peer, bucket) -> expiry for an enumeration exchange already in flight.
        self.pending_exchanges = {}
        self.failed_pulls = {}
        self.window_digest_pending = {}
        self.window_advert_seq = {}
        self.window_mismatch_start = {}
        self.enum_pending_items = {}
        self.enum_pull_retried = set()
        # (peer, bucket) -> advertised checksum, so a collision probe can tell when it is done.
        self.peer_checksum = {}
        # bucket -> (peer, expiry) while probing a short-ID collision.
        self.probing = {}
        # bucket -> (count, checksum) to suppress a bucket that is still divergent.
        self.collision_poison = {}
        # Enum followers hold live-heard texts in scratch; only the authority assigns counters.
        self.scratch = set()
        # Firmware retention: a row cap, oldest insertion first.
        self.retention_rows = int(
            getattr(opts, "retention_rows", RETENTION_ROWS_DEFAULT)
        )
        self.insert_order = []
        # SfppScheduler's maintenance state: a bounded time slice, then a row-cap batch.
        self.maintenance_queue = []
        self.maintenance_index = 0
        self.maintenance_phase = "idle"
        self.sweep_active = False
        self.sweep_heals = False
        self.heal_pending = False
        self.cap_candidates = []
        self.cap_cursor = 0
        self.cap_excess = 0
        self.next_maintenance_ms = 0.0
        self.clock_good = True
        self.probe_scheduled = False
        self.next_probe_ms = 0.0
        self.clock_probes = 0
        # A healed row's time reference, overriding the one drawn from its hash.
        self.row_reference = {}
        self.last_advert_answer_ms = None
        # A deliberately wrong per-archive clock, for D3/M9 (the plan's archives are NTP-synced).
        self.clock_offset_ms = 0.0
        self.liar = False
        self.frame_slots = int(
            getattr(opts, "archive_frame_slots", FRAME_SLOTS_ARCHIVE)
        )
        self.sid_fn = None
        self.coded_progress = {}
        self.coded_basis = {}
        self.bystander_coded = {}

    def members(self, bucket):
        """LEGACY: the firmware deleted its per-bucket paths at dfeda13d9 (refactor step 9)."""
        return {h for h, b in self.bucket.items() if b == bucket}

    def window(self, size):
        """The N objects this server ingested most recently, by arrival order.

        A recovered object is an arrival too; using counters alone would keep every recovered row
        outside a sliding window. MODEL.md.
        """
        recent = [h for h in self.insert_order if h in self.held][-size:]
        if recent:
            return set(recent)
        recent = sorted(self.held.items(), key=lambda kv: -kv[1])[:size]
        return {h for h, _ in recent}

    def window_summary(self, size, capacity, width, salt=0):
        from .sketchindex import BucketSummary

        s = BucketSummary(capacity)
        sid = self.sid_fn or (lambda h, s=0: truncated_short_id(h, width))
        for message_hash in self.window(size):
            s.add(sid(message_hash, salt), checksum_contribution(message_hash))
        return s if s.count > 0 else None

    def note_direct(self, message_hash, when_ms, bucket):
        self.timeline.append((when_ms, bucket))
        self.provenance.setdefault(message_hash, [when_ms, []])

    def note_replay(self, message_hash, claimed_ms):
        record = self.provenance.setdefault(message_hash, [None, []])
        record[1].append(claimed_ms)

    def bucket_at(self, when_ms):
        """The bucket this server was filling at that moment, or None if it has no record there."""
        import bisect

        if not self.timeline:
            return None
        times = [t for t, _ in self.timeline]
        i = bisect.bisect_left(times, when_ms)
        if i >= len(self.timeline):
            return self.timeline[-1][1]
        return self.timeline[i][1]

    def holds(self, message_hash):
        """Membership in the whole store, not just the window.

        Checking the window instead would request back what the peer has merely aged out.
        """
        return message_hash in self.held

    def buckets(self):
        return set(self.bucket.values())

    def summary(self, root_hash, bucket, capacity, width, salt=0):
        """This server's summary of its own bucket, whatever that bucket happens to contain."""
        from .sketchindex import BucketSummary

        s = BucketSummary(capacity)
        sid = self.sid_fn or (lambda h, s=0: truncated_short_id(h, width))
        for message_hash in self.members(bucket):
            s.add(sid(message_hash, salt), checksum_contribution(message_hash))
        return s if s.count > 0 else None


def _noise_field(opts, seed, area):
    """The moving noise floor, or None for the static one this simulator has always had.

    Its own seed constant, and no randomness drawn, so the arms differ in nothing else.
    """
    profile = getattr(opts, "noise_profile", "none")
    if profile == "none":
        return None
    return M.NoiseField(
        seed=(int(seed) ^ 0x4E4F4953),
        temporal=profile in ("temporal", "both", "all"),
        transient=profile in ("transient", "both", "all"),
        periodic=profile in ("periodic", "all"),
        pulse_interval_ms=getattr(opts, "noise_pulse_interval_ms", 10000.0),
        pulse_ms=getattr(opts, "noise_pulse_ms", 200.0),
        sigma_db=getattr(opts, "noise_sigma_db", 3.0),
        tau_ms=getattr(opts, "noise_tau_ms", 500.0),
        transient_rate_per_hour=getattr(opts, "noise_transient_per_hour", 6.0),
        transient_db=getattr(opts, "noise_transient_db", 8.0),
        transient_ms=getattr(opts, "noise_transient_ms", 30000.0),
        transient_radius_frac=getattr(opts, "noise_transient_radius", 0.35),
        area=area,
    )


def _ducting(opts, seed, area):
    """Tropospheric ducting, or None. Its own seed constant, for the reason _noise_field has one."""
    rate = getattr(opts, "duct_per_hour", 0.0)
    if rate <= 0:
        return None
    return M.Ducting(
        seed=(int(seed) ^ 0x44554354),
        rate_per_hour=rate,
        gain_db=getattr(opts, "duct_gain_db", 20.0),
        duration_ms=getattr(opts, "duct_ms", 1800000.0),
        area=area,
    )


def overhear_selection(seed, ordinary, fraction):
    """Which ordinary nodes file an overheard SF++ frame, drawn from their own stream.

    `fraction` 1.0 is every node and draws nothing, so a run without the option is unchanged.
    """
    ordinary = sorted(ordinary)
    if fraction >= 1.0:
        return set(ordinary)
    if fraction <= 0.0 or not ordinary:
        return set()
    count = max(0, min(len(ordinary), round(fraction * len(ordinary))))
    pick = random.Random(int(seed) ^ 0x4F56455248)  # "OVERH"
    scored = sorted((pick.random(), i) for i in ordinary)
    return {i for _, i in scored[:count]}


def apply_mvp(opts):
    """Turn on every mechanic the shipped firmware runs, as one named preset.

    The values are written back onto `opts`, so the result's own options name exactly what the
    preset meant.
    """
    opts.hole_ledger = True
    if getattr(opts, "serve_once", None) is None:
        opts.serve_once = "skip"
    opts.serve_cooldown_s = 900.0
    opts.listing_cooldown_s = 900.0
    if getattr(opts, "advert_window_capacity", None) is None:
        opts.advert_window_capacity = "adaptive"
    if getattr(opts, "window_aware_capacity", None) is None:
        opts.window_aware_capacity = True
    # The preset's transport is the firmware default, but an arm that explicitly asks for
    # broadcast (to price it) must keep it; rewriting it made the R1 broadcast arm identical to
    # mvp.
    if opts.provide_transport == "dm":
        opts.provide_transport = "addressed"
    # An addressed SF++ frame has no want_ack and no request_id, so the firmware never learns a
    # route from one and it floods within its hop limit.
    opts.dm_transport = "flood"
    opts.util_gate = True
    # The firmware's serve pacer: 20 s between frames and 30 in any rolling 10 minutes.
    opts.pacer_budget = "firmware"
    opts.pacer_interval_s = 20.0
    opts.pacer_window_s = 600.0
    opts.pacer_max_frames = SERVE_WINDOW_FRAMES
    # The corrected signed-Data envelope leaves a 166 B item-frame body, not 168.
    if int(getattr(opts, "frame_body_max", FRAME_BODY_MAX)) == FRAME_BODY_MAX:
        opts.frame_body_max = FRAME_BODY_MAX_SIGNED
    return opts


def whole_window_capacity(rule, writes, window_count, observed, maximum=48):
    """The W-advert capacity under one rule, clamped to [4, 48].

    `writes` is what the archive wrote since its previous advert; `window_count` is the set it
    covers; `observed` is the last decoded difference with its peers (the per-peer arm).
    """
    writes = max(0, int(writes))
    window_count = max(0, int(window_count))
    observed = max(0, int(observed))
    if rule == "window-aware":
        capacity = max(writes, min(window_count, 48))
    elif rule == "per-peer":
        capacity = math.ceil(1.5 * observed)
    elif rule == "write-driven":
        capacity = math.ceil(1.5 * writes)
    else:
        capacity = int(rule)
    return max(4, min(int(maximum), capacity))


def progress_line(
    sim_s, total_s, started_wall, now_wall, started_cpu=0.0, now_cpu=0.0, counters=None
):
    """The runner's one-line progress signal: position, rate, CPU per sim hour and work."""
    elapsed = max(now_wall - started_wall, 1e-9)
    wall = time.strftime("%H:%M:%S", time.localtime(now_wall))
    cpu = max(now_cpu - started_cpu, 0.0)
    cpu_per_sim_h = cpu / (sim_s / 3600.0) if sim_s > 0 else 0.0
    parts = [
        f"progress sim_s={sim_s:.0f} of {total_s:.0f}",
        f"wall={wall}",
        f"rate={sim_s / elapsed:.1f}",
        f"cpu_per_sim_h={cpu_per_sim_h:.2f}",
    ]
    if counters:
        parts.extend(f"{key}={value}" for key, value in counters.items())
    return " ".join(parts)


class Campaign:
    def __init__(self, opts, seed):
        fill_length_defaults(opts)
        # A named capacity choice outranks the MVP/ledger defaults, so the write-driven and
        # per-peer arms are expressible.
        self._window_aware_explicit = getattr(opts, "window_aware_capacity", None) is not None
        self._capacity_explicit = getattr(opts, "advert_window_capacity", None) is not None
        if getattr(opts, "mvp", False):
            apply_mvp(opts)
        world = getattr(opts, "topology_file", None)
        profile_name = getattr(opts, "traffic_profile", None) or "default"
        if profile_name == "default" and not getattr(opts, "traffic_profile_named", False):
            profile_name = T.default_profile_for_world(world)
            opts.traffic_profile = profile_name
        resolve_capture_inputs(opts, profile_name)
        self.opts = opts
        snr_stretch_s, snr_stretch_pivot = _snr_stretch_values(opts)
        if snr_stretch_s is not None:
            opts.snr_stretch_s = snr_stretch_s
            opts.snr_stretch_pivot = snr_stretch_pivot
        hidden_scale = _hidden_population_scale_value(opts)
        self.hidden_population_meta = None
        self.hidden_generator = None
        self._base_node_count = None
        self.frame_trace = None
        trace_path = getattr(opts, "frame_trace", None)
        if trace_path:
            self.frame_trace = open(trace_path, "w", encoding="utf-8")
        # A direct constructor that never named a shape keeps the uniform mesh every stored run
        # used; the campaign command resolves an omitted shape to the reference world instead.
        if getattr(opts, "topology", None) is None:
            opts.topology = "uniform"
        # A direct constructor that never named a protocol keeps SF++, as every stored run did.
        # The campaign command sets `none` when no SF++ flag was given.
        if getattr(opts, "protocol", None) is None:
            opts.protocol = "sr"
        self.seed = seed
        # D1's arms: A = sketch advert, C = detector + enumeration, D = chain. `sr` is the old name
        # for A and is kept for stored blocks; `none` is the paired baseline.
        self.arm = {
            "none": "none",
            "chain": "chain",
            "sr": "sketch",
            "sketch": "sketch",
            "enum": "enum",
            "coded": "coded",
            "detector": "detector",
        }[opts.protocol]
        self.scratch_promotion = getattr(opts, "scratch_promotion", "on") == "on"
        self.coordination = getattr(opts, "coordination", "leaderless")
        self.leaderless = self.coordination == "leaderless"
        self.object_time = getattr(opts, "object_time", "rx")
        self.arm_capacity = int(
            getattr(opts, "sketch_capacity", 0)
            or getattr(opts, "capacity", 4)
        )
        self.window_ms = float(getattr(opts, "window_hours", 0.0) or 0.0) * 3600_000.0
        self.wage_tomb = bool(getattr(opts, "wage_tomb", False))
        self.wage = bool(getattr(opts, "wage", False)) or self.wage_tomb
        self.wage_window_spec = str(
            getattr(opts, "wage_window_hours", "from-retention")
            or "from-retention"
        )
        self.wage_standard_tiers = [
            int(value)
            for value in str(
                getattr(opts, "wage_standard_tiers", "") or ""
            ).replace(" ", "").split(",")
            if value
        ]
        self.elapsed_windows = bool(
            getattr(opts, "elapsed_windows", False)
        ) or self.wage
        self.stamp_noise_ms = (
            float(getattr(opts, "stamp_noise_s", 0.0) or 0.0) * 1000.0
        )
        self.joiner_after_h = getattr(opts, "joiner_after_h", None)
        self.joiner_window_h = float(
            getattr(opts, "joiner_window_h", 24.0) or 24.0
        )
        raw_joiner_retention = getattr(opts, "joiner_retention_h", None)
        self.joiner_retention_h = (
            None
            if raw_joiner_retention is None
            else float(raw_joiner_retention)
        )
        self.window_summary = getattr(opts, "window_summary", "off")
        self.hole_found_adverts = []
        self.fallback_arm = getattr(opts, "fallback", "listing")
        self.fallback_capacity = int(getattr(opts, "fallback_capacity", 0) or 0)
        self.fallback_stats = {
            "arm": self.fallback_arm,
            "calls": 0,
            "requests": 0,
            "replies": 0,
            "frames": 0,
            "bytes": 0,
            "round_trips": 0,
            "stages": 0,
            "decoded": 0,
            "listed": 0,
        }
        self.range_arm = getattr(opts, "range_arm", "off")
        # The request-advert and numbered-reply arms. Both default off, so every existing run
        # keeps the listing pull and unnumbered item frames it was measured with.
        self.request_advert = bool(getattr(opts, "request_advert", False))
        self.reply_seq = bool(getattr(opts, "reply_seq", False))
        self.request_advert_pulls = {}
        self.request_advert_disabled = set()
        self.reply_requests = {}
        self.reply_pulls = {}
        self.reply_seen = {}
        self.reply_reasked = set()
        self.reply_next = 0
        self.range_capacity = getattr(opts, "range_capacity", "32")
        if self.range_arm == "A":
            self.opts.provide_transport = "broadcast"
        self.passive_bystanders = set()
        self.range_state = {}
        self.range_seq = 0
        self.range_absence_stamp = {}
        self.range_targets = []
        self.range_partial_first_values = []
        self.bystander_missing = {}
        self.bystander_recovered_values = {}
        self.range_largest_c = 0
        self.range_depth_max = 0
        self.advert_arm = getattr(opts, "advert_arm", "B")
        raw_capacity = str(getattr(opts, "advert_window_capacity", None) or "48")
        self.advert_window_max = int(getattr(opts, "advert_window_max", 48) or 48)
        self.advert_window_capacity_adaptive = raw_capacity == "adaptive"
        self.advert_window_capacity_per_peer = raw_capacity == "per-peer"
        self.advert_window_capacity = (
            self.advert_window_max
            if self.advert_window_capacity_adaptive or self.advert_window_capacity_per_peer
            else max(4, min(self.advert_window_max, int(raw_capacity)))
        )
        # The firmware's sfpp_window_capacity: size the sketch from the window it covers.
        self.window_aware_capacity = bool(
            getattr(opts, "window_aware_capacity", False)
        )
        self.mvp = bool(getattr(opts, "mvp", False))
        self.advert_capacities = []
        self.item_dedupe = bool(getattr(opts, "item_dedupe", False))
        self.shrink_on_loss = bool(getattr(opts, "shrink_on_loss", False))
        self.shrink_step_downs = 0
        self.shrink_step_ups = 0
        self.passive_share = str(getattr(opts, "passive_share", "0"))
        self.holdoff_adverts = int(getattr(opts, "holdoff_adverts", 0) or 0)
        self.passive_archives = set()
        self.passive_archives_released = set()
        self.holdoff_from_return = False
        self.whole_window_pending = set()
        # How a whole-window exchange blocks further adverts. "per-node" (the default) follows the
        # firmware: one exchange per archive, ended 15 min after its last send; the next mismatching
        # advert starts a new pull. "per-node-suppress" is sim 1.53.0, which also refused a failed
        # summary until it changed. "global" is the model before 1.53.0.
        self.window_exchange = getattr(opts, "window_exchange", "per-node")
        self.window_exchange_idle_ms = 15 * 60 * 1000.0
        if getattr(opts, "pull_retry", False) and self.advert_arm == "W":
            # The window exchange has no failed-pull backoff here. A silent no-op would make a
            # campaign believe it was modelled, so the combination is refused.
            raise SystemExit(
                "--pull-retry is not modelled with --advert-arm W; drop one of them"
            )
        self.window_exchange_deadline = {}
        self.window_exchange_trigger = {}
        self.window_failed_summaries = {}
        self.window_exchange_expired = 0
        self.window_summaries_suppressed = 0
        # The firmware's utilisation gate. Off by default, so a run without the flag is unchanged.
        self.util_gate = bool(getattr(opts, "util_gate", False))
        self.gate_refusals = {}
        self.gate_retries = 0
        self.frame_sizes = []
        # Fixed frame-size levers. The defaults reproduce the shipped sizes exactly: a 168-byte item
        # body, the firmware's 40-ID listing frame, and an item request with no split.
        self.frame_body_max = int(getattr(opts, "frame_body_max", FRAME_BODY_MAX))
        self.frame_ids_per_listing = getattr(opts, "frame_ids_per_listing", None)
        self.frame_ids_per_request = getattr(opts, "frame_ids_per_request", None)
        self.length_loss_model = getattr(opts, "length_loss_model", "sim")
        self.steep_loss_tau_s = float(
            getattr(opts, "steep_loss_tau_s", 2.0) or 0.0
        )
        self.steep_loss_exponent = float(
            getattr(opts, "steep_loss_exponent", 1.0) or 0.0
        )
        # A deterministic text-length stream from a replay CSV. None keeps the 60-byte injected
        # text every existing T2/T6/T7/T17 arm was measured with.
        self.text_lengths = None
        self.text_length_rng = None
        lengths_path = getattr(opts, "text_lengths_csv", None)
        if lengths_path:
            import csv

            with open(lengths_path, newline="", encoding="utf-8") as handle:
                self.text_lengths = [
                    int(row["payload_len"]) for row in csv.DictReader(handle)
                ]
            if not self.text_lengths:
                raise ValueError(f"{lengths_path} has no payload_len rows")
            self.text_length_rng = random.Random(int(seed) ^ 0x514C4C54)
        self.window_margin_ms = float(
            getattr(opts, "window_margin_s", 300.0) or 0.0
        ) * 1000.0
        raw_tomb = getattr(opts, "tomb_margin_s", None)
        self.tomb_margin_ms = (
            self.window_margin_ms
            if raw_tomb is None
            else float(raw_tomb) * 1000.0
        )
        self.retention_spec = [
            float(value)
            for value in str(getattr(opts, "retention_hours", "") or "").replace(
                " ", ""
            ).split(",")
            if value
        ]
        self.coded_interval_s = float(getattr(opts, "coded_interval_s", 60.0))
        self.authority = None
        if self.arm in ("enum", "sketch", "detector"):
            # A/C have only the interval tick, not a bucket-close advert. The bucket mode is the
            # caller's: D18 compares local numbering, content-derived buckets, time buckets and
            # the shared-counter oracle (global), all leaderless.
            self.opts.trigger = "interval"
        self.rng = random.Random(seed)
        self.listen_only = set()
        self.region = getattr(opts, "region", "US")
        self.conf = M.make_config(
            preset=opts.preset,
            model=getattr(opts, "path_loss_model", "3gpp-suburban"),
            phy_loss=not opts.no_phy_loss,
            tx_power=getattr(opts, "tx_power", None),
            noise_model=getattr(opts, "noise_model", "thermal"),
            shadowing=not getattr(opts, "no_link_shadowing", False),
            region=self.region,
        )
        # Holding area fixed while node count moves measures density and calls it size, so the
        # side scales by sqrt(n/60) to keep nodes per square kilometre constant.
        self.area = (
            opts.area * math.sqrt(opts.nodes / 60.0) if opts.scale_area else opts.area
        )
        # Resolved before the mesh is built, because it decides the conf the budget is computed
        # against and, for a real snapshot, the geometry too. MODEL.md.
        topology_file = getattr(opts, "topology_file", None)
        if topology_file:
            if getattr(opts, "scenario", None):
                raise ValueError("--topology-file and --scenario are alternatives")
            from .topology_real import load_topology

            self.scenario = load_topology(topology_file)
        else:
            self.scenario = TR.load(
                getattr(opts, "scenario", None),
                area=self.area,
                seed=seed,
                bbox=getattr(opts, "bbox", None),
                limit=getattr(opts, "scenario_limit", None),
                offline=getattr(opts, "offline", False),
            )
        if self.scenario is not None:
            asked = set(getattr(opts, "unlock_scenario", None) or [])
            if "all" in asked:
                asked = {"roles", "hop-limits"}
            # Only what this snapshot actually locks, so the record cannot claim to have released
            # something the place never decided.
            self.scenario.unlocked = tuple(
                lock for lock in self.scenario.locks if lock in asked
            )
        mirror = int(getattr(opts, "mirror", 1) or 1)
        if mirror > 1 and self.scenario is not None:
            if self.scenario.links:
                raise ValueError("--mirror cannot apply to a topology file's link table")
            self.scenario = TR.mirror(self.scenario, mirror)
        self.terrain = TR.apply(
            self.conf,
            self.scenario,
            terrain=not getattr(opts, "no_terrain", False),
            clutter=not getattr(opts, "no_clutter", False),
            link_calibration=not getattr(opts, "no_link_calibration", False),
        )
        # Last, so a named switch or --conf beats both make_config's defaults and a scenario's own
        # measurements. One code path for every switch; the applied set is what the run records.
        try:
            self.conf_overrides = SETUP.apply_overrides(
                self.conf, SETUP.collect(self.opts)
            )
        except SETUP.OverrideError as exc:
            # A bad name or value is a one-line refusal, not a traceback through the constructor.
            raise SystemExit(f"setup: {exc}") from None
        self.conf_fingerprint = SETUP.fingerprint(self.conf_overrides)
        explicit = getattr(self.conf, "_explicit_overrides", set())
        for name in (
            "INTERFERENCE_LEVEL",
            "INTERFERENCE_MEAN_BUSY_MS",
            "ENABLE_CONNECTIVITY_MAP",
            "CONNECTIVITY_MAP_RSSI_MARGIN",
            "CHANNEL_UTIL_TX_RETRY_MSEC",
        ):
            if name in explicit:
                raise SystemExit(
                    f"{name} is not modelled on the sfpp.mesh path; the vendored lib path reads "
                    "it. Remove the setting from this campaign."
                )
        if self.scenario is not None and self.scenario.fixed_geometry:
            # The place decides the count. Overwritten rather than ignored: every per-node
            # structure is sized from it, and the report records opts as the run. MODEL.md.
            opts.nodes = self.scenario.node_count
            self.area = max(self.area, 2.0 * self.scenario.extent())
        # Inclusion is decided from the mesh's own built link graph, after terrain, calibration
        # and --conf. Build a throwaway mesh on a copy of the RNG so the probe cannot move the
        # run's random stream; synthetic and landform worlds have no fixed link table and are
        # recorded without filtering rather than refused.
        if self.scenario is not None and self.scenario.links:
            fixed_links = _snr_stretch_links(
                self.scenario.links, snr_stretch_s,
                snr_stretch_pivot if snr_stretch_s is not None else -12.0,
            )
            probe_rng = random.Random()
            probe_rng.setstate(self.rng.getstate())
            probe = M.build(
                self.conf,
                len(self.scenario.points),
                self.area,
                probe_rng,
                scenario=self.scenario,
                terrain=self.terrain,
                fixed_links=fixed_links,
                link_reference_preset=self.scenario.link_reference_preset,
                link_spread=self.scenario.link_spread,
                ignore_relays=self.scenario.ignore_relays,
            )
            self.scenario, self.topology_inclusion = _central_body(
                self.scenario, probe, getattr(opts, "topology_inclusion", "central")
            )
            if self.scenario.fixed_geometry:
                opts.nodes = self.scenario.node_count
                self.area = max(self.area, 2.0 * self.scenario.extent())
        else:
            self.scenario, self.topology_inclusion = _central_body(
                self.scenario, None, getattr(opts, "topology_inclusion", "central")
            )
        if self.scenario is not None and hidden_scale:
            self.scenario, self.hidden_population_meta = apply_hidden_population(
                self.scenario, hidden_scale)
            self._base_node_count = self.hidden_population_meta["hidden_node_start"]
            if self.scenario.fixed_geometry:
                opts.nodes = self.scenario.node_count
                self.area = max(self.area, 2.0 * self.scenario.extent())
        # Two signing policies, because an archive is the sender whose adverts and replays D2 is
        # about and the rest of the mesh is not. `--signature-policy` is the mesh default (and the
        # receive policy everywhere); `--signed`/`--archive-signature-policy` changes the archives
        # only. A 2.8 node with COMPATIBLE sends no signature at all (#12191).
        signature_policy = getattr(
            opts, "signature_policy", M.SIGNATURE_POLICY_COMPATIBLE
        )
        archive_policy = getattr(opts, "archive_signature_policy", None)
        if archive_policy is None:
            archive_policy = (
                M.SIGNATURE_POLICY_BALANCED
                if getattr(opts, "signed", False)
                else signature_policy
            )
        self.signature_policy = signature_policy
        self.archive_signature_policy = archive_policy
        # A Strict node keeps an unattested original (held_undispensable) by default; the owner may
        # discard the content instead (verified_hole).
        self.hold_unattested = bool(getattr(opts, "hold_unattested", True))
        # The firmware enforces the region's duty cycle by default (Router.cpp:492-514); an explicit
        # percentage overrides it and --no-duty-cycle turns enforcement off.
        if getattr(opts, "no_duty_cycle", False):
            duty_cycle_percent = None
        elif getattr(opts, "duty_cycle_percent", None) is not None:
            duty_cycle_percent = float(opts.duty_cycle_percent)
        else:
            duty_cycle_percent = float(self.conf.REGION["duty_cycle"])
        self.duty_cycle_percent = duty_cycle_percent
        role_mix = getattr(opts, "role_mix", None) or None
        role_placement = getattr(opts, "role_placement", "degree")
        role_assign = getattr(opts, "role_assign", "") or ""
        if role_assign:
            share = parse_role_assign(role_assign)
            role_mix = {M.ROUTER: share, M.CLIENT: 1.0 - share}
            role_placement = "degree"
        availability_values, availability_sources = _availability_field_pair(
            self.scenario, getattr(opts, "availability_field", "avail"),
            getattr(opts, "forward_avail_factor", None),
            relay_presence_base=getattr(opts, "relay_presence_base", None),
            evidence_scale=_availability_evidence_scale(opts))
        unseen_scale, unseen_targets = _unseen_targets_for(opts)
        if getattr(opts, "unmeasured_links", False) and not getattr(
            self.scenario, "path_loss_fit", None
        ):
            raise SystemExit(
                "--unmeasured-links needs a topology with radio_model.path_loss"
            )
        self.mesh = M.build(
            self.conf,
            opts.nodes,
            self.area,
            self.rng,
            min_dist=getattr(opts, "min_dist", 300.0),
            hop_limit=opts.hop_limit,
            router_fraction=opts.router_fraction,
            extra_loss=opts.extra_loss,
            burst_loss=opts.burst_loss,
            burst_ms=opts.burst_ms,
            hop_spread=opts.hop_spread,
            hop_assign=opts.hop_assign,
            topology=opts.topology,
            profile=_profile_for(opts),
            old_profile=getattr(opts, "old_profile", "legacy"),
            legacy_fraction=getattr(opts, "legacy_fraction", 0.0),
            role_mix=role_mix,
            force_role_mix=bool(role_assign),
            router_late_fraction=getattr(opts, "router_late_fraction", 0.0),
            client_base_fraction=getattr(opts, "client_base_fraction", 0.0),
            favourite_routers=getattr(opts, "favourite_routers", False),
            rebroadcast_mode=getattr(opts, "rebroadcast_mode", None),
            client_base_mode=getattr(opts, "client_base_mode", "develop"),
            rebroadcast_timing=getattr(opts, "rebroadcast_timing", "current"),
            relay_order=getattr(opts, "relay_order", "snr"),
            opaque_hop_cost=getattr(opts, "opaque_hop_cost", "current"),
            zero_hop_relay=getattr(opts, "zero_hop_relay", "current"),
            max_num_nodes=_hot_store_size(opts),
            warm_num_nodes=getattr(opts, "warm_num_nodes", None),
            hop_target_nodes=getattr(opts, "hop_target_nodes", None),
            coding_rate_var_margin_db=getattr(opts, "coding_rate_var_margin_db", 10.0),
            tx_power_var_headroom_db=getattr(opts, "tx_power_var_headroom_db", 6.0),
            tx_power_var_broadcast=getattr(opts, "tx_power_var_broadcast", False),
            signature_policy=signature_policy,
            platform_mix=getattr(opts, "platform_mix", "uniform"),
            siting_mix=getattr(opts, "siting_mix", "uniform"),
            role_placement=role_placement,
            amplifier_mix=getattr(opts, "amplifier_mix", "none"),
            amplify_worst=getattr(opts, "amplify_worst", 0.0),
            stretch=getattr(opts, "stretch", 1.0),
            noise=_noise_field(opts, seed, self.area),
            ducting=_ducting(opts, seed, self.area),
            scenario=self.scenario,
            terrain=self.terrain,
            fixed_links=(
                _snr_stretch_links(
                    self.scenario.links, snr_stretch_s,
                    snr_stretch_pivot if snr_stretch_s is not None else -12.0,
                )
                if self.scenario is not None and self.scenario.links
                else None
            ),
            link_availability=availability_values,
            link_availability_source=availability_sources,
            sense=(self.scenario.sense if self.scenario is not None else None),
            availability_k=getattr(opts, "availability_k", None),
            availability_k_by_role=_availability_k_by_role(opts),
            availability_model=getattr(opts, "availability_model", "exponent"),
            availability_penalty_offset=getattr(opts, "availability_penalty_offset", 0.0),
            availability_first_hop_only=getattr(opts, "availability_first_hop_only", False),
            availability_after_first_hop=getattr(opts, "availability_after_first_hop", False),
            availability_k_first_hop=getattr(opts, "availability_k_first_hop", None),
            availability_k_after_first_hop=getattr(
                opts, "availability_k_after_first_hop", None),
            availability_h_first_hop=getattr(opts, "availability_h_first_hop", None),
            availability_j_after_first_hop=getattr(
                opts, "availability_j_after_first_hop", None),
            availability_uniform_sources=getattr(
                opts, "availability_uniform_sources", False),
            availability_scale=getattr(opts, "availability_scale", 1.0),
            availability_constant=getattr(opts, "availability_constant", None),
            availability_class_scale=_availability_class_scale(opts),
            availability_key=getattr(opts, "availability_key", "fixed"),
            availability_seed=seed,
            rx_busy_mode=getattr(opts, "rx_busy_mode", "legacy"),
            rx_crc_share=float(getattr(opts, "rx_crc_share", 0.0) or 0.0),
            busy_union=getattr(opts, "busy_union", "exact"),
            unseen_traffic_scale=unseen_scale,
            unseen_traffic_targets=unseen_targets,
            unmeasured_links=bool(getattr(opts, "unmeasured_links", False)),
            unmeasured_density=float(getattr(opts, "unmeasured_density", 1.0)),
            unmeasured_fade_db=float(getattr(opts, "unmeasured_fade_db", 2.0)),
            unmeasured_shadow_db=float(
                getattr(opts, "unmeasured_shadow_db", M.UNMEASURED_SHADOW_SD_DB)
            ),
            background_busy_percent=getattr(opts, "background_busy_percent", 0.0),
            background_busy_by_node=T.profile_external_busy(
                getattr(opts, "traffic_profile", None) or "default"),
            background_collision=(
                bool(T.profile_external_busy(getattr(opts, "traffic_profile", None) or "default"))
                or getattr(opts, "background_collision", False)
            ),
            link_reference_preset=(
                getattr(self.scenario, "link_reference_preset", None)
                if self.scenario is not None
                else None
            ),
            link_spread=(
                self.scenario.link_spread if self.scenario is not None else None
            ),
            ignore_relays=(
                self.scenario.ignore_relays if self.scenario is not None else None
            ),
            frame_trace=self.frame_trace,
            snr_jitter=bool(getattr(opts, "snr_jitter", False)),
            snr_jitter_default_sd=float(
                getattr(opts, "snr_jitter_default_sd", M.SNR_JITTER_DEFAULT_SD_DB)
            ),
            jitter_seed=seed,
            capture_lock=getattr(opts, "capture_lock", "consistent"),
            tm_rate_window_s=getattr(opts, "tm_rate_window_s", 0.0),
            tm_rate_max_packets=getattr(opts, "tm_rate_max_packets", 0),
            firmware_position_floor=bool(
                getattr(opts, "position_floor", True)
            ),
            firmware_position_relay_dedup=bool(
                getattr(opts, "position_relay_dedup", True)
            ),
            firmware_position_relay_dedup_share=float(
                getattr(opts, "position_relay_dedup_share", 1.0)
            ),
            position_dedup_order=getattr(opts, "position_dedup_order", "firmware"),
            prune_overlap=getattr(opts, "prune_overlap", "firmware"),
            retry_defer_queued=getattr(opts, "retry_defer_queued", "firmware"),
            dupe_reack=getattr(opts, "dupe_reack", "firmware"),
            firmware_relay_retx=bool(getattr(opts, "firmware_relay_retx", False)),
            firmware_reply_construction=bool(
                getattr(opts, "firmware_reply_construction", False)
            ),
            firmware_nodeinfo_suppression=bool(
                getattr(opts, "firmware_nodeinfo_suppression", False)
            ),
            firmware_nodeinfo_direct=bool(
                getattr(opts, "firmware_nodeinfo_direct", False)
            ),
            firmware_lengths=bool(getattr(opts, "firmware_lengths", False)),
            firmware_pki_failure=bool(
                getattr(opts, "firmware_pki_failure", False)
            ),
            firmware_traceroute_response=bool(
                getattr(opts, "firmware_traceroute_response", False)
            ),
            duty_cycle_percent=duty_cycle_percent,
            region_name=self.region,
        )
        self.mesh.unseen_traffic_horizon_ms = float(opts.hours) * 3600_000.0
        noise_db = float(getattr(opts, "receiver_noise_db", 0.0) or 0.0)
        if noise_db:
            which = getattr(opts, "receiver_noise_roles", "routers")
            routerish = None if which == "all" else {M.ROUTER, M.ROUTER_LATE}
            self.mesh.receiver_noise_extra = [
                noise_db if (routerish is None or n.role in routerish) else 0.0
                for n in self.mesh.nodes
            ]
        # An explicit --duty-cycle-percent is the firmware's override_duty_cycle, not just a
        # different region limit: the util gate's air half is bypassed.
        self.mesh.override_duty_cycle = (
            getattr(opts, "duty_cycle_percent", None) is not None
        )
        self.mesh.on_sr_loss = self._on_sr_loss
        self.mesh.sfpp_relay_dedupe = bool(
            getattr(opts, "sfpp_relay_dedupe", False)
        )
        self.mesh.on_sfpp_relay_dedupe = self._on_sfpp_relay_dedupe
        self.second_channel_preset = getattr(opts, "second_channel_preset", None)
        self.b_catchup_waits = []
        self.b_session_waits = []
        self._b_request_ms = {}
        self.second_channel_adverts = bool(
            getattr(opts, "second_channel_adverts", False))
        self.dual_radio_share = float(getattr(opts, "dual_radio_share", 0.0) or 0.0)
        self.back_channel = str(getattr(opts, "back_channel", "none") or "none")
        self.mesh.length_loss_model = self.length_loss_model
        # Client catch-up sessions on channel B: a single-radio client leaves A, pulls from one
        # B-hop archive and returns on completion or the cap.
        self.second_channel_client_sessions = bool(
            getattr(opts, "second_channel_client_sessions", False))
        self.second_channel_session_interval_ms = max(
            1.0,
            float(getattr(opts, "second_channel_session_interval_min", 30.0) or 30.0)
            * 60_000.0,
        )
        self.second_channel_session_cap_ms = max(
            1.0,
            float(getattr(opts, "second_channel_session_cap_s", 20.0) or 20.0)
            * 1000.0,
        )
        self.b_sessions = {}
        self.b_session_count = 0
        self.b_session_starts = []
        self.b_last_session_start = -1.0e18
        self.b_last_session_start_by_node = {}
        # Ask only for the short IDs the last advert shows this client lacks, instead of pulling
        # the whole window; the difference is computed over the advert's own window.
        self.second_channel_gap_pull = bool(
            getattr(opts, "second_channel_gap_pull", False))
        self.b_gap_adverts = {}
        self.b_gap_sessions = 0
        self.mesh.steep_loss_tau_s = self.steep_loss_tau_s
        self.mesh.steep_loss_exponent = self.steep_loss_exponent
        self.root_hash = bytes(range(16))
        # Salted short IDs: None is the firmware; per-advert draws a fresh 16-bit salt and charges
        # the field. A deliberate ground collision maps two objects to one unsalted ID.
        self.salt_scheme = getattr(opts, "short_id_salt", "none")
        self.ground_collision = bool(getattr(opts, "ground_collision", False))
        self.collision_hashes = []
        self.collision_sid = None
        # Who anyone types on, assigned before the DM pool is picked and at random: having a user
        # is a fact about the owner, not about siting. MODEL.md.
        originating = float(getattr(opts, "dm_originator_fraction", 1.0))
        if originating < 1.0:
            silent = self.rng.sample(
                range(len(self.mesh.nodes)),
                len(self.mesh.nodes) - max(1, round(originating * len(self.mesh.nodes))),
            )
            for i in silent:
                self.mesh.nodes[i].originates_dm = False
        # The second archived class, if the run asks for one. Text is always archived; the
        # others are contention unless named here. `archived_kinds` is what the archive files.
        requested = [
            kind
            for kind in (getattr(opts, "archive_class", []) or [])
            if kind
        ]
        self.archive_classes = list(dict.fromkeys(requested))
        self.archive_class = (
            self.archive_classes[0]
            if len(self.archive_classes) == 1
            else ("all" if self.archive_classes else "none")
        )
        # The class this campaign's own protocol speaks. Text is the parent campaign; each second
        # class gets a proxy campaign with its own servers, sketches, holes and adverts.
        self.content_class = CONTENT_CLASS_TEXT
        self.class_campaign = None
        self.class_campaigns = {}
        self.advertise_class = bool(getattr(opts, "advertise_class", False))
        self.archived_kinds = {"text"} | set(self.archive_classes)
        self.archived_mask = 0
        for kind in self.archived_kinds:
            self.archived_mask |= ARCHIVED_CLASS_BIT.get(CONTENT_CLASS.get(kind, 0), 0)
        profile_doc = (
            T.profile_document(profile_name) if T.profile_exists(profile_name)
            and (profile_name != "eastcoast" or getattr(opts, "length_model", "normal") == "empirical") else None
        )
        scenario_world = not world and getattr(opts, "scenario", None) is not None
        profile_nodes = (
            self.mesh.nodes[:self._base_node_count]
            if self._base_node_count else self.mesh.nodes)
        if profile_doc is not None and not scenario_world:
            fitted = T.fit_profile_to_world(profile_doc, profile_nodes, world=world)
            busy = {
                int(key): float(value)
                for key, value in (fitted.get("external_busy") or {}).items()
            }
            for index, node in enumerate(self.mesh.nodes):
                node.background_busy_percent = float(
                    busy.get(index, getattr(opts, "background_busy_percent", 0.0))
                )
            self.mesh.background_busy_by_node = busy
        mix = _add_invisible(
            tuple(
                _traffic_class(opts, c)
                for c in T.mix_for_profile(profile_name)
            ),
            float(getattr(opts, "invisible_traffic_scale", 0.0)),
        )
        if profile_doc is not None and not scenario_world:
            mix = T.apply_profile_to_mix(
                mix, profile_doc, profile_nodes, world=world
            )
        self.hidden_dm_model = None
        hidden_dm_path = getattr(opts, "hidden_dm_model", None)
        if hidden_dm_path:
            if not getattr(opts, "paired_demand", False) or not self.mesh.firmware_lengths:
                raise ValueError("hidden DM model requires paired demand and firmware lengths")
            model_bytes = Path(hidden_dm_path).read_bytes()
            model = json.loads(model_bytes)
            self.hidden_dm_model_sha256 = hashlib.sha256(model_bytes).hexdigest()
            profile_hash = hashlib.sha256(json.dumps(
                profile_doc, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            if profile_hash != model.get("profile_sha256"):
                raise ValueError("hidden DM model does not match the traffic profile")
            scale = getattr(opts, "hidden_dm_size_scale", 1.0)
            if not math.isfinite(scale) or scale <= 0:
                raise ValueError("invalid hidden DM size scale")
            self.hidden_dm_model = model
            mix = T.hidden_dm_mix(mix, model, self.mesh.nodes[:self._base_node_count])
        if getattr(opts, "source_fit", None):
            hop_map = None
            if getattr(opts, "source_hop_map", None):
                try:
                    hop_map = json.loads(
                        Path(opts.source_hop_map).read_text(encoding="utf-8"))
                except (OSError, ValueError) as exc:
                    raise ValueError(
                        f"cannot read source hop map {opts.source_hop_map}: {exc}") from exc
            T.apply_source_fit(
                self.mesh, opts.source_fit, hop_map=hop_map,
                in_world=(self._base_node_count if self._base_node_count else None),
                profile=(profile_doc if (profile_doc is not None and not scenario_world) else None),
            )
        self.generator = T.Generator(
            self.mesh,
            self.rng,
            self.root_hash,
            mix=mix,
            traffic_node_count=self._base_node_count,
            drop_classes=frozenset(
                name for names in (getattr(opts, "drop_class", None) or []) for name in names
            ),
            seed=seed,
            density=float(getattr(opts, "density", 1.0)),
            congestion_scaling=not opts.no_congestion_scaling,
            congestion_mode=getattr(opts, "congestion_mode", "adaptive"),
            online_cap=opts.max_num_nodes,
            congestion_input=opts.congestion_input,
            broadcast_interval_s=opts.broadcast_interval_s,
            interval_units=getattr(opts, "interval_units", "firmware"),
            diurnal=opts.diurnal,
            start_hour=opts.start_hour,
            archive_dms=getattr(opts, "archive_dms", False),
            position_throttle=opts.position_throttle,
            telemetry_throttle=opts.telemetry_throttle,
            congestion_pivot=getattr(opts, "congestion_pivot", T.CONGESTION_PIVOT),
            row_age_uncertainty_ms=int(
                float(getattr(opts, "row_age_uncertainty_s", 0.0) or 0.0) * 1000.0
            ),
            no_time_reference_fraction=float(
                getattr(opts, "no_time_reference_fraction", 0.0) or 0.0
            ),
        )
        self.generator.replay_text_identity = getattr(opts, "replay_text_identity", "off") == "on"
        self.generator.corrected_counts = getattr(opts, "payload_free_texts", "ignore") == "count"
        if self.hidden_population_meta:
            start = self.hidden_population_meta["hidden_node_start"]
            active_hidden = [
                index for index in range(start, len(self.mesh.nodes))
                if not self.mesh.nodes[index].relay_only
            ]
            hidden_rng = random.Random(int.from_bytes(hashlib.sha256(
                f"hidden-population-init|{seed}".encode("utf-8")).digest()[:16],
                "little"))
            self.hidden_generator = T.Generator(
                self.mesh,
                hidden_rng,
                self.root_hash,
                mix=_hidden_population_mix(),
                seed=seed,
                density=float(getattr(opts, "density", 1.0)),
                congestion_scaling=not opts.no_congestion_scaling,
                congestion_mode=getattr(opts, "congestion_mode", "adaptive"),
                online_cap=opts.max_num_nodes,
                congestion_input=opts.congestion_input,
                broadcast_interval_s=opts.broadcast_interval_s,
                interval_units=getattr(opts, "interval_units", "firmware"),
                diurnal=opts.diurnal,
                start_hour=opts.start_hour,
                archive_dms=getattr(opts, "archive_dms", False),
                position_throttle=opts.position_throttle,
                telemetry_throttle=opts.telemetry_throttle,
                congestion_pivot=getattr(opts, "congestion_pivot", T.CONGESTION_PIVOT),
                row_age_uncertainty_ms=int(
                    float(getattr(opts, "row_age_uncertainty_s", 0.0) or 0.0) * 1000.0
                ),
                no_time_reference_fraction=float(
                    getattr(opts, "no_time_reference_fraction", 0.0) or 0.0
                ),
                origin_class="hidden",
                emitter_nodes=active_hidden,
            )
        self.paired_demand = getattr(opts, "paired_demand", False)
        self.length_hash = None
        self.length_model = getattr(opts, "length_model", "normal")
        if self.length_model == "empirical" and not self.paired_demand:
            raise ValueError("empirical lengths require --paired-demand")
        if self.paired_demand:
            model = {}
            if self.length_model == "empirical":
                path = getattr(opts, "length_profile", None)
                if not path and profile_doc:
                    linked = profile_doc.get("length_model", {}).get("path")
                    if linked:
                        path = Path(__file__).resolve().parent / linked
                if not path:
                    raise ValueError("empirical lengths require --length-profile or a profile model declaration")
                data = Path(path).read_bytes()
                model = json.loads(data)
                if getattr(opts, "length_defaults", LENGTH_DEFAULTS_MODE) == "capture" and model.get("schema") != "sfpp-length-v2":
                    raise ValueError("capture defaults require a bound v2 length model")
                validate_length_model(model, data, profile_doc, opts.traffic_profile,
                                      self._base_node_count or len(self.mesh.nodes), getattr(opts, "topology_file", None))
                self.mesh.origin_trace_lengths = (model.get("schema") == "sfpp-length-v2"
                                                  and "traceroute" in model["classes"])
                self.length_hash = hashlib.sha256(data).hexdigest()
            self.mesh.length_sources = {}
            self.generator.configure_lengths(model)
            if self.hidden_dm_model is not None:
                self.generator.configure_hidden_dm(self.hidden_dm_model, getattr(opts, "hidden_dm_size_scale", 1.0))
            if self.hidden_generator is not None:
                self.hidden_generator.configure_lengths(model)
        replay_tile = getattr(opts, "replay_tile", None)
        if replay_tile is not None and not (getattr(opts, "replay", None) or getattr(opts, "observer_uptime_mask", None)):
            raise ValueError("--replay-tile needs --replay or --observer-uptime-mask")
        self.mask_half_open = replay_tile is not None
        tiles = {"requested": replay_tile}
        self.observer_mask = None
        self.replay_window_start = None
        self.replay_injection = False
        self.outside_entry_report = None
        self.outside_orphan_tail_report = None
        if getattr(opts, "replay", None):
            from . import replay as replay_mod
            self.generator.replay = replay_mod.load(opts.replay)
            validate_capture_replay(opts, self.generator.replay)
            entry_mode = getattr(opts, "outside_entry_mode", "replay")
            if entry_mode in ("hop0", "direct"):
                entry_map, map_hash = replay_mod.load_outside_entry_map()
                (self.generator.replay,
                 self.outside_entry_report) = replay_mod.apply_outside_entry(
                    self.generator.replay, entry_mode, entry_map)
                self.outside_entry_report["map_sha256"] = map_hash
            orphan_hop = getattr(opts, "outside_orphan_tail_hop", None)
            if orphan_hop is not None:
                entry_map, map_hash = replay_mod.load_outside_entry_map()
                (self.generator.replay,
                 self.outside_orphan_tail_report) = replay_mod.apply_orphan_tail_hop(
                    self.generator.replay, orphan_hop, entry_map)
                self.outside_orphan_tail_report["map_sha256"] = map_hash
            if replay_tile is not None:
                span_s = float(self.generator.replay["window"][1]) - float(self.generator.replay["window"][0])
                tiles["replay"] = replay_mod.tile_count(replay_tile, span_s, opts.hours)
                self.generator.replay = replay_mod.tile_replay(self.generator.replay, tiles["replay"])
            self.replay_window_start = self.generator.replay["window"][0]
            self.observer_mask = self.generator.replay.get("mask") or {}
            # The pass line is on the observers present in the replay's mask (the two worlds'
            # intersection), not on every observer flag a world happens to carry.
            self._replay_observers = replay_mod.mask_observers(self.observer_mask)
            self.mesh.nolora_observers = set(self._replay_observers)
            # With a traffic profile and a source fit, the generator owns the in-world traffic and
            # the replay only supplies the outside rows. Without them the replay replaces the
            # generator, which is the old capture-anchor and proxy-only behaviour.
            self.replay_injection = bool(
                getattr(opts, "traffic_profile", None)
                and getattr(opts, "source_fit", None)
            )
            invisible_scale = float(
                getattr(opts, "invisible_traffic_scale", 0.0) or 0.0
            )
            if self.replay_injection:
                generated = self.generator.schedule

                def schedule_with_outside(generator, duration_ms, _generated=generated,
                                          _invisible_scale=invisible_scale):
                    _generated(duration_ms)
                    replay_mod.schedule_proxy_tail(
                        generator, duration_ms, invisible_scale=_invisible_scale)

                self.generator.schedule = types.MethodType(
                    schedule_with_outside, self.generator)
            elif invisible_scale > 0.0:
                def schedule_with_invisible_outside(generator, duration_ms,
                                                     _scale=invisible_scale):
                    replay_mod.schedule(generator, duration_ms)
                    replay_mod.schedule_outside_invisible(generator, duration_ms, _scale)

                self.generator.schedule = types.MethodType(
                    schedule_with_invisible_outside, self.generator)
            else:
                self.generator.schedule = types.MethodType(
                    replay_mod.schedule, self.generator)
        self.uptime_mask = None
        self.uptime_window = None
        uptime_path = getattr(opts, "observer_uptime_mask", None)
        if uptime_path:
            data = json.loads(open(uptime_path, encoding="utf-8").read())
            if replay_tile is not None:
                from . import replay as replay_mod
                span_s = float(data["window"][1]) - float(data["window"][0])
                tiles["mask"] = replay_mod.tile_count(replay_tile, span_s, opts.hours)
                data = replay_mod.tile_mask(data, tiles["mask"])
            self.uptime_mask = data.get("mask") or {}
            self.uptime_window = data.get("window")
        # Refuse a run longer than its packet history or observer mask (TRAPS: replay coverage).
        self.coverage = check_run_coverage(
            opts.hours, getattr(opts, "warmup_hours", 0.0) or 0.0,
            replay_window=(self.generator.replay or {}).get("window")
            if getattr(opts, "replay", None) else None,
            mask_window=self.uptime_window if uptime_path else None,
        )
        if replay_tile is not None:
            self.coverage["tiling"] = tiles
        # Its own stream, for the reason on _place_servers: drawing from self.rng moved the
        # traffic schedule. 0x504C4143 is "PLAC". TRAPS 12.
        self.placement_rng = random.Random(int(seed) ^ 0x504C4143)
        self.clock_rng = random.Random(int(seed) ^ 0x434C4F43)  # "CLOC"
        self.counters = Counters()
        # packet id -> (hops, latency_ms) for DMs that reached the node they were addressed to.
        self.dm_delivered = {}
        # Every locally originated packet's on-air hop_start, for the hearing-shape check.
        self.originated_hop_start = {}
        self.originated_hop_start_by_kind = {}
        # Which route an addressed SR message takes. `hop-by-hop` is the fiction every published
        # chain cost was measured under; `flood` is what the firmware sends without a learned
        # route; `transport` is a DM through next-hop routing and its retry ladder.
        self.dm_transport = getattr(opts, "dm_transport", "hop-by-hop")
        # Share of ordinary nodes that file an overheard SF++ frame. 1.0 is every node and draws
        # nothing, so a run without the option is unchanged. Archives always file.
        self.overhear_fraction = min(
            1.0, max(0.0, float(getattr(opts, "overhear_fraction", 1.0)))
        )
        self._overhear_selected = None
        # Relay-cost arms. `fixed` is the shipped behaviour: every broadcast takes the operator's
        # hop limit. The others size replies from the request's hops and adverts from the peer table.
        self.reply_hop_limit = getattr(opts, "reply_hop_limit", "fixed")
        self.advert_hop_limit = getattr(opts, "advert_hop_limit", "fixed")
        self.peer_expiry_ms = 1000.0 * float(
            getattr(opts, "peer_expiry_s", PEER_EXPIRY_S)
        )
        # observer -> peer archive -> {hops, loss, samples, last_heard, last_seq}
        self.peer_table = {}
        self.advert_seq = {}
        # observer -> peer archive -> the pacing class the peer declared in its advert scope.
        self.peer_pacing = {}
        # observer -> PeerLinks: the sfpplink model of each peer's inbound and round-trip loss.
        self.peer_links = {}
        # (observer, peer) -> the last whole-window advert's summary and matched quantum shift.
        self.peer_advert = {}
        # token -> one in-flight pull, for the round-trip sample at its end.
        self.ledger_pulls = {}
        self.ledger_pull_next = 0
        # Serve-once: the firmware's servedToAnother/noteServed table, one per archive. Unset
        # follows the ledger default (skip under --mvp); an explicit off is respected.
        self._serve_once_raw = getattr(opts, "serve_once", None)
        self.serve_once = self._serve_once_raw or "off"
        self.serve_cooldown_ms = 1000.0 * float(
            getattr(opts, "serve_cooldown_s", 900.0)
        )
        # archive -> [(short id, window s, requester, at ms, broadcast)]
        self.recent_serves = {}
        # Hole ledger: one per archive, off unless asked for.
        self.hole_ledger = bool(getattr(opts, "hole_ledger", False))
        self.retry_jitter = bool(getattr(opts, "retry_jitter", False))
        self.hole_ledgers = {}
        # Per-archive summaries for the quarantine settle. They are valid for one 300 s quantum
        # and are dropped when the store or the settled rows change, so the tick can run every
        # 10 s without rebuilding a window summary for every peer on every tick.
        self._settle_cache = {}
        # Work counters reported in the progress line; they make a growing per-tick cost visible.
        self._ledger_ticks = 0
        self._settle_calls = 0
        self._settle_summaries = 0
        self.ledger_salt = {}
        self.ledger_inflight = {}
        self.ledger_tick_ms = 10_000.0
        self.ledger_drain_s = 10.0
        self.listing_cooldown_ms = 900_000.0
        self.last_listing_ms = {}
        self.ledger_listing_ids = {}
        self.ledger_listing_bounds = {}
        # Paged short-ID listing over a time window, as SfppExchange.cpp:605-623 sends it.
        self.window_listings = {}
        self.ledger_requests = {}
        self.ledger_peer_difference = {}
        if self.hole_ledger:
            # The MVP defaults the firmware wiring turns on with the ledger, unless the caller
            # named a capacity rule explicitly.
            if self._serve_once_raw is None:
                self.serve_once = "skip"
            if not (self._window_aware_explicit or self._capacity_explicit):
                self.advert_window_capacity_adaptive = True
                self.window_aware_capacity = True
            self.listing_cooldown_ms = 1000.0 * float(
                getattr(opts, "listing_cooldown_s", 900.0)
            )
            if not self.frame_ids_per_request:
                # The firmware's per-frame ID limit, so a grouped request stays one frame.
                self.frame_ids_per_request = 40
        # Advert cadence: fixed keeps the base interval; scaled backs off up to 8x.
        self.advert_cadence = getattr(opts, "advert_cadence", "fixed")
        # Detection latency: when each object first reached an archive, and when another first asked.
        self.track_detection = bool(getattr(opts, "track_detection", False))
        self.detection = {"held": {}, "requested": {}}
        self.duration_ms = opts.hours * 3600_000.0

        self.catch_up = None
        if opts.catch_up_hours:
            start, end = opts.catch_up_hours.split("-")
            self.catch_up = (float(start), float(end))
        self.counter_of = {}  # message_hash -> canonical chain counter
        self._counted = 0
        self.heard_text = {i: set() for i in range(opts.nodes)}
        # Texts this node received live, not via a replay; D19 separates the two.
        self.live_text = {i: set() for i in range(opts.nodes)}
        # Of those, the ones that arrived as an overheard replay rather than on the air. Kept per
        # node, not just as a total, because the two delivery paths reach different nodes: the
        # flood favours the middle of a mesh and a replay favours whoever sits beside an archive.
        self.pickups_per_node = [0] * opts.nodes
        # Output only. When each node first held each text, and how it came by it: heard on the air
        # (live), an archive's own text (own), promoted out of scratch (promoted), received in
        # reply to its own request (requested) or filed from a frame addressed to someone else
        # (overheard). node -> {message_hash: (time_ms, path)}. No decision reads it.
        self.first_held = {}
        # Output only. One record per SF++ transmission, so duplicate work is counted once per
        # send rather than once per receiver. `new` fills from `_note_held` during reception.
        self.sr_transmissions = {}
        # Objects every archive started with, so a coverage figure can leave them out.
        self.preload_hashes = set()
        # Per-row facts keyed by (server index, message_hash). A row's object time, age margin
        # and checksum are fixed once it is filed, so the summary can reuse them.
        self.row_facts = {}
        self.checksum_cache = {}
        # Cached window summaries, and the counters that show the cache was exercised.
        self.summary_cache = {}
        self.summary_cache_hits = 0
        self.summary_cache_misses = 0
        self.summary_cache_invalidations = 0
        # One entry per archive return the scenario registered, for the session catch-up figures.
        self.session_returns = []
        # The same registration per archived non-text class, so the volume run can read its M13.
        self.class_returns = {}
        # Client hydration: node -> request state, and the per-request metrics M1/M2/M3.
        self.client_requests = {}
        # Plan 6.5: N ordinary clients ask one in-range archive with hop limit 0. The clients are
        # kept off the air until the request, so their history has a real hole for the catch-up.
        self.manual_catchup_0hop = bool(getattr(opts, "manual_catchup_0hop", False))
        self.manual_catchup_control = bool(
            getattr(opts, "manual_catchup_control", False)
        )
        self.manual_catchup_clients = max(
            1, int(getattr(opts, "manual_catchup_clients", 2) or 2)
        )
        self.manual_catchup_at_ms = (
            max(0.0, float(getattr(opts, "manual_catchup_at_s", 3600.0) or 0.0)) * 1000.0
        )
        self.manual_catchup_state = {
            "requests": 0,
            "frames": 0,
            "filed": set(),
            "closed": 0,
            "missing": set(),
            "served_objects": set(),
            "airtime_ms": 0.0,
        }
        self.claimed_requests = set()
        self.absent_servers = set()
        self.bystander_coded = {}
        self.client_metrics = {
            "requests": 0,
            "recovered": 0,
            "recovered_latency_ms": [],
            "request_bytes": 0,
            "reply_bytes": 0,
            "outages": 0,
            "placement_error_ms": [],
            "claims": 0,
            "claim_suppressed": 0,
        }
        # MeshPacket.recovered: a delivered recovery's serving archive, its age claim and whether
        # the frame claimed the original was verified. rx_time stays the delivery instant.
        self.recovered_deliveries = []
        self.client_page_cap = int(getattr(opts, "client_page_cap", 50))
        self.client_lane = (
            None if getattr(opts, "client_lane", "none") == "none"
            else int(getattr(opts, "client_lane"))
        )
        self.client_sessions = []
        self.payload_free_texts = str(getattr(opts, "payload_free_texts", "ignore"))
        self.payload_free_text_seen = set()
        self.payload_free_text_receptions = 0
        self.payload_free_text_deliveries = 0
        self.payload_free_text_offered = 0
        # Reassembly state per receiving node: hash prefix -> slot. A slot is a partly received
        # ITEM_FRAME set, keyed on the message, so frames from two archives can complete one set.
        self.frame_slots = {}
        # Every class, not just the archived one: anything charged airtime needs its receptions
        # measured before an airtime share can be quoted against it.
        self.heard_by_class = {}
        # Parallel provenance for every heard_by_class entry, keeping the old truthiness map.
        self.heard_provenance = {}
        # Exact origin accounting ledgers.
        self._oa_offered = _origin_bucket()
        self._oa_replay_offered = _origin_bucket()
        self._oa_generated_offered = _origin_bucket()
        self._oa_warmup = _origin_bucket()
        self._oa_transmitted = _origin_bucket()
        self._oa_rebroadcast = _origin_bucket()
        self._oa_airtime = {
            "total": 0.0,
            "by_origin": {},
            "by_origin_kind": {},
            "by_source": {},
            "by_role": {
                "origination": _origin_bucket(),
                "rebroadcast": _origin_bucket(),
            },
        }
        self._oa_heard = _origin_bucket()
        self._oa_gateways = {}
        self._oa_per_node = {}
        self._oa_replay_rows = {}
        self._oa_offered_packets = {}
        self._oa_origin_tx_ids = set()
        self._oa_source_exact = True
        # The same receptions, kept only for the archive nodes: how many archives heard each
        # originated broadcast, the hops it had taken by then and the last-hop SNR there. The
        # calibration's hearing side reads this; an empty world with no archives reports None.
        self.archive_by_class = {}
        self.observer_by_class = {}
        self._target_observers = (
            set(self.scenario.observers)
            if self.scenario is not None and self.scenario.observers
            else set()
        )
        if self.observer_mask is not None:
            self._target_observers &= self._replay_observers
        self._holdout_observers = (
            set(self.scenario.holdout)
            if self.scenario is not None and self.scenario.holdout
            else set()
        )
        # A generator run has no replay mask; the no-LoRa uplink is seen by one of the world's
        # observers, so the observer set is the target set.
        if not self.mesh.nolora_observers:
            self.mesh.nolora_observers = set(self._target_observers)
        self.warmup_ms = float(getattr(opts, "warmup_hours", 0.0) or 0.0) * 3600_000.0
        self._setup_position_study(opts)
        if self.warmup_ms:
            self.generator.warmup_until_ms = self.warmup_ms
            if self.hidden_generator is not None:
                self.hidden_generator.warmup_until_ms = self.warmup_ms
        if (
            getattr(opts, "availability_k", None) is not None
            and self.scenario is not None
            and self.scenario.schema == "sfpp-topology-v4"
            and float(getattr(opts, "extra_loss", 0.0) or 0.0) > 0.0
            and not getattr(opts, "extra_loss_sensitivity", False)
        ):
            raise ValueError(
                "--extra-loss is retired for a v4 world with availability; pass "
                "--extra-loss-sensitivity for the sensitivity arm"
            )
        self._archive_nodes = None
        # Reception over time, in fixed bins: a 72-hour run reported as one mean is still one
        # number. 0 is off and leaves a run byte-identical to before this existed. MODEL.md.
        self.bin_ms = float(getattr(opts, "reception_bin_s", 0) or 0) * 1000.0
        # {bin index: {class: receptions}}, filled on the hot path, so it is a dict bump and an
        # integer division per reception and nothing more.
        self.received_bins = {}
        # Cumulative mesh counters read at each bin boundary and differenced afterwards. Sampled on a
        # timer rather than counted per event, so the loss attribution costs the hot path nothing.
        self.counter_samples = []
        # Running sums, so the reported histogram is an average over the run rather than the last
        # roll. Summed rather than per sample, since only the mean is ever read.
        self.hop_hist_sums = {}
        self.hop_hist_samples = {}
        self.hop_stats = {}
        # How far each received text actually travelled - the simulator's view of
        # NodeInfoLite.hops_away, kept as a histogram because the tail is the interesting part.
        self.hops_away_hist = {i: {} for i in range(opts.nodes)}
        self.servers = {}
        # A TemporaryDirectory rather than mkdtemp: close() still removes it, and a caller that
        # forgets to close (many tests build a Campaign just to inspect the mesh) no longer
        # leaves a scratch directory behind when the object is collected.
        self._db_tmp = tempfile.TemporaryDirectory(prefix="sfpp-campaign-")
        self.db_dir = self._db_tmp.name
        self.bucket_closed_at = {}
        self.width = opts.short_id_bits

        # Telemetry only: they run no archive and change no behaviour, but without them the
        # bystander benefit of a broadcast replay is invisible.
        self.observers = {}
        # The paired baseline, as a cell of the protocol arm rather than a separate run - which
        # turns every other cell into a difference. MODEL.md.
        self.chain = CH.ChainProtocol(self) if opts.protocol == "chain" else None
        # The same nodes whatever the protocol, so what being a server costs can be separated
        # from what reconciliation adds. MODEL.md.
        self.designated = []
        if not opts.baseline:
            self._place_servers(archive=opts.protocol != "none")
            self._place_observers()
        else:
            # Replay the on run's roles exactly: the archive positions and authority are data, not
            # a fresh placement (and there is no server to place).
            wanted = getattr(opts, "role_archives", None) or []
            if isinstance(wanted, str):
                wanted = [x for x in wanted.split(",") if x]
            if wanted:
                self.designated = sorted(int(i) for i in wanted)
                authority = getattr(opts, "role_authority", None)
                self.authority = int(authority) if authority is not None else self.designated[0]
                self.servers_requested = len(self.designated)
                self.servers_short = 0
            else:
                # An injected no-SF++ arm carries no roles-from file, but a control that takes an
                # archive away must still know which node the SF++ arm designated. Replay the same
                # placement and create no server.
                self._place_servers(archive=False)
        self._apply_signing_policy_map()
        if self.passive_share != "0" and self.servers:
            online = sorted(self.servers)
            count = (
                max(0, round(len(online) * 0.5))
                if self.passive_share == "50"
                else max(0, len(online) - 1)
            )
            self.passive_archives.update(online[-count:] if count else [])
        self.mesh.on_receive = self._on_receive
        self.mesh.on_heard = self._note_class_reception
        self.mesh.on_originate = self._on_originate
        self.mesh.on_transmit = self._on_transmit
        if getattr(self, "generator", None) is not None:
            self.generator.replay_attempt_callback = self._note_replay_attempt
        self._place_class_campaigns()

    # ---- setup ------------------------------------------------------------------------

    def _apply_signing_policy_map(self):
        """Per-node signing policy overrides, e.g. ``3:STRICT,7:BALANCED``; unset keeps the mesh default."""
        spec = str(getattr(self.opts, "signing_policy_map", "") or "")
        for part in spec.replace(" ", "").split(","):
            if not part:
                continue
            index, policy = part.split(":", 1)
            policy = policy.upper()
            if policy not in (
                M.SIGNATURE_POLICY_COMPATIBLE,
                M.SIGNATURE_POLICY_BALANCED,
                M.SIGNATURE_POLICY_STRICT,
            ):
                raise SystemExit(f"unknown signing policy {policy!r}")
            node = int(index)
            if 0 <= node < len(self.mesh.nodes):
                self.mesh.nodes[node].signature_policy = policy

    def server_count(self):
        """How many archives this run wants, as a count.

        Below 1 it is a share of the mesh, so density holds while the node count moves.
        """
        value = self.opts.servers
        if value is None:
            return 0
        if 0 < value < 1:
            return max(1, round(value * len(self.mesh.nodes)))
        return int(value)

    def _joiner_index(self):
        """The last placed archive joins late; None when no joiner is asked for."""
        if self.joiner_after_h is None or not self.designated:
            return None
        return self.designated[-1]

    def _wage_window_hours(self, retention_h):
        """An archive's declared window: its own retention, a forced value, or a standard tier."""
        window_h = float(retention_h or 0.0)
        spec = self.wage_window_spec
        if spec and spec != "from-retention":
            try:
                window_h = float(spec)
            except ValueError:
                window_h = float(retention_h or 0.0)
        elif self.wage_standard_tiers:
            tiers = [value for value in self.wage_standard_tiers if value <= retention_h]
            if tiers:
                window_h = max(tiers)
        if retention_h and window_h > retention_h:
            window_h = float(retention_h)
        return max(0.0, window_h)

    def _server_window_bounds(self, server):
        window = float(getattr(server, "window_ms", 0.0) or 0.0)
        if window <= 0:
            return None
        now = self.mesh.now
        return now - window, now - self.window_margin_ms

    def _age_noise_ms(self, server, message_hash):
        """Fixed per-object, per-archive age error in [-m, +m], from the hash and the seed."""
        if not self.stamp_noise_ms:
            return 0.0
        key = (
            bytes(message_hash)
            + int(getattr(server, "index", 0)).to_bytes(4, "little")
            + int(self.seed).to_bytes(4, "little")
        )
        digest = hashlib.blake2b(key, digest_size=8).digest()
        span = int(self.stamp_noise_ms)
        if span <= 0:
            return 0.0
        value = int.from_bytes(digest, "little") % (2 * span + 1) - span
        return float(value)

    def _sid(self, message_hash, salt=0):
        """A short ID; the per-bucket salt path is LEGACY (no firmware counterpart at dfeda13d9)."""
        if (
            self.ground_collision
            and self.collision_sid is not None
            and message_hash in self.collision_hashes
        ):
            return self.collision_sid
        if salt:
            return truncated_short_id(
                message_hash + int(salt).to_bytes(2, "little"), self.width
            )
        return truncated_short_id(message_hash, self.width)

    def _checksum(self, message_hash):
        value = self.checksum_cache.get(message_hash)
        if value is None:
            value = checksum_contribution(message_hash)
            self.checksum_cache[message_hash] = value
        return value

    def _note_collision(self, message_hash):
        if not self.ground_collision or message_hash in self.collision_hashes:
            return
        self.collision_hashes.append(message_hash)
        for server in self.servers.values():
            server.sid_cache.clear()
        if len(self.collision_hashes) == 2:
            self.collision_sid = truncated_short_id(
                self.collision_hashes[0], self.width
            )
            for server in self.servers.values():
                server.sid_cache.clear()

    @staticmethod
    def _greedy_pick(adjacency, candidates, bottom, count):
        """Greedily pick archives that shorten the bottom fifth's path to the nearest one."""
        nodes = set(adjacency) | {b for row in adjacency.values() for b in row} | set(bottom)
        reverse = {n: [] for n in nodes}
        for a, row in adjacency.items():
            for b in row:
                reverse.setdefault(b, []).append(a)
        dist = {}
        for candidate in candidates:
            seen = {candidate: 0}
            frontier = [candidate]
            while frontier:
                nxt = []
                for node in frontier:
                    for peer in reverse.get(node, ()):
                        if peer not in seen:
                            seen[peer] = seen[node] + 1
                            nxt.append(peer)
                frontier = nxt
            dist[candidate] = seen
        chosen = []
        for _ in range(count):
            best = None
            best_cost = None
            for candidate in candidates:
                if candidate in chosen:
                    continue
                reach = dist[candidate]
                cost = sum(
                    min([reach[b] for b in bottom if b in reach] or [99])
                    for b in bottom
                )
                if best_cost is None or cost < best_cost:
                    best, best_cost = candidate, cost
            if best is None:
                break
            chosen.append(best)
        return sorted(chosen)

    def _greedy_archives(self, count):
        scenario = getattr(self, "scenario", None)
        adjacency = {}
        if scenario is not None and getattr(scenario, "links", None):
            avail = getattr(scenario, "link_availability", {}) or {}
            for (a, b) in scenario.links:
                value = avail.get((a, b))
                if value is None or value >= 0.1:
                    adjacency.setdefault(a, []).append(b)
        else:
            adjacency = {i: list(row) for i, row in enumerate(self.mesh.neighbours)}
        degree = {i: len(row) for i, row in adjacency.items()}
        ranked = sorted(range(self.opts.nodes), key=lambda i: (degree.get(i, 0), i))
        bottom = ranked[: max(1, len(ranked) // 5)]
        candidates = list(getattr(scenario, "observers", None) or [])
        candidates = [c for c in candidates if c < self.opts.nodes] or list(range(self.opts.nodes))
        return self._greedy_pick(adjacency, candidates, bottom, count)

    def _fringe_archives(self, base):
        """One archive per nearest-router cluster of the bottom fifth's low-degree nodes."""
        import math

        scenario = getattr(self, "scenario", None)
        adjacency = {}
        if scenario is not None and getattr(scenario, "links", None):
            avail = getattr(scenario, "link_availability", {}) or {}
            for (a, b) in scenario.links:
                value = avail.get((a, b))
                if value is None or value >= 0.1:
                    adjacency.setdefault(a, []).append(b)
        else:
            adjacency = {i: list(row) for i, row in enumerate(self.mesh.neighbours)}
        degree = {i: len(set(row)) for i, row in adjacency.items()}
        ranked = sorted(range(self.opts.nodes), key=lambda i: (degree.get(i, 0), i))
        bottom = ranked[: max(1, len(ranked) // 5)]
        routers = [
            i for i in range(self.opts.nodes)
            if self.mesh.nodes[i].role in (M.ROUTER, M.ROUTER_LATE)
        ]
        if not routers:
            return []
        positions = {i: self.mesh.nodes[i].position() for i in range(self.opts.nodes)}
        take = set(base)
        clusters = {}
        for node in bottom:
            x, y = positions[node]
            key = min(
                routers,
                key=lambda r: (math.hypot(x - positions[r][0], y - positions[r][1]), r),
            )
            clusters.setdefault(key, []).append(node)
        picks = []
        if getattr(self.opts, "archive_selection", "") == "fringe-routers":
            for key in sorted(clusters):
                if key not in take:
                    take.add(key)
                    picks.append(key)
            return picks
        for key in sorted(clusters):
            for node in sorted(clusters[key], key=lambda i: (-degree.get(i, 0), i)):
                if node not in take:
                    take.add(node)
                    picks.append(node)
                    break
        return picks

    def _place_servers(self, archive=True):
        """Choose the archive positions, or with `archive=False` mark them without running one.

        Draws from its own stream, not the run's - TRAPS 12.
        """
        recorded = (
            list(self.scenario.archives)
            if self.scenario is not None and self.scenario.archives
            else []
        )
        selection = str(getattr(self.opts, "archive_selection", "recorded") or "recorded")
        order = getattr(self.opts, "archive_order", None)
        if archive and order:
            ordered = [int(i) for i in str(order).replace(" ", "").split(",") if i]
            wanted = self.server_count()
            indexes = ordered[:wanted]
        elif archive and selection in ("fringe-bottom-fifth", "fringe-routers"):
            base = recorded or self._greedy_archives(10)
            indexes = sorted(set(base) | set(self._fringe_archives(base)))
            wanted = len(indexes)
        elif archive and selection == "greedy-bottom-fifth":
            indexes = self._greedy_archives(self.server_count())
            wanted = len(indexes)
        elif recorded:
            indexes = recorded
            wanted = len(indexes)
        else:
            strategy = Placement.BY_NAME[self.opts.place]
            wanted = self.server_count()
            # Only the strided placement has a second parameter, as the line topology has the
            # budget.
            extra = (
                {"stride": self.opts.place_stride}
                if self.opts.place == "every-nth"
                else {}
            )
            indexes = strategy(
                self.mesh, wanted, self.placement_rng, self.opts.hops_apart, **extra
            )
        self.designated = sorted(indexes)
        # D1's C arm is the bench's authority -> follower shape: one archive advertises, the rest
        # compare. The lowest-index archive is the authority, matching the bench's stratum 0.
        self.authority = self.designated[0] if self.designated else None
        # Both figures, because a role-bounded strategy returning a shorter list silently is how
        # "6 servers" and "4 servers" become one row. TRAPS 6.
        self.servers_requested = wanted
        self.servers_short = wanted - len(self.designated)
        if self.servers_short > 0:
            print(
                f"note: --place {self.opts.place} could place {len(self.designated)} of the "
                f"{wanted} servers asked for; this mesh has "
                f"{sum(1 for n in self.mesh.nodes if n.role == M.ROUTER)} routers",
                file=sys.stderr,
            )
        if not archive:
            return
        for i in indexes:
            self.mesh.nodes[i].is_server = True
            # The archive's own send/receive policy. Only designated archives get this; the rest
            # of the mesh keeps `--signature-policy`, so `--signed` does not sign every broadcast.
            self.mesh.nodes[i].signature_policy = self.archive_signature_policy
            store = SfppStore(os.path.join(self.db_dir, f"s{i}.db"), i)
            server = Server(i, store, self.opts)
            server.sid_fn = self._sid
            hours = 0.0
            if self.retention_spec:
                position = self.designated.index(i)
                hours = (
                    self.retention_spec[0]
                    if len(self.retention_spec) == 1
                    else self.retention_spec[position % len(self.retention_spec)]
                )
                server.retention_ms = hours * 3600_000.0
            joiner_window_h = None
            joiner_retention_h = None
            if self._joiner_index() == i:
                hours = self.joiner_window_h
                joiner_window_h = hours
                joiner_retention_h = self.joiner_retention_h
                if joiner_retention_h is not None:
                    hours = joiner_retention_h
                server.retention_ms = hours * 3600_000.0
            server.declared_retention_h = int(round(hours))
            if self.wage:
                if joiner_window_h is not None and joiner_retention_h is not None:
                    window_h = joiner_window_h
                else:
                    window_h = self._wage_window_hours(hours)
                server.window_ms = window_h * 3600_000.0
                server.declared_window_h = int(round(window_h))
            else:
                server.window_ms = self.window_ms
                server.declared_window_h = int(
                    round(self.window_ms / 3600_000.0)
                )
            skew = float(getattr(self.opts, "clock_skew_ms", 0.0) or 0.0)
            if skew:
                server.clock_offset_ms = self.clock_rng.gauss(0.0, skew)
            self.servers[i] = server
            if self.chain is not None:
                self.chain.attach(i, store)
        passive = int(getattr(self.opts, "listen_only_archives", 0) or 0)
        if passive > 0:
            online = [i for i in self.designated if i not in self.absent_servers]
            self.listen_only.update(online[-passive:])
        if getattr(self.opts, "absent_busiest", False) and self.designated:
            busiest = max(
                self.designated,
                key=lambda i: (len(self.mesh.neighbours[i]), -i),
            )
            self.mesh.take_down(busiest)
            self.absent_servers.add(busiest)
        liars = int(getattr(self.opts, "liar_archives", 0) or 0)
        if liars > 0:
            for i in self.rng.sample(sorted(self.servers), min(liars, len(self.servers))):
                self.servers[i].liar = True
        if self.mvp:
            self._schedule_maintenance()
        if self.second_channel_preset:
            path_model = None
            world_noise = None
            topology_file = getattr(self.opts, "topology_file", None)
            if topology_file:
                try:
                    radio = (json.loads(Path(topology_file).read_text())
                             .get("radio_model") or {})
                    path_model = radio.get("path_loss")
                    world_noise = radio.get("default_noise_dbm")
                except (OSError, ValueError):
                    path_model = None
            self.mesh.enable_second_channel(
                self.second_channel_preset, list(self.servers.keys()),
                back_channel=self.back_channel,
                dual_radio_share=self.dual_radio_share,
                path_model=path_model, world_noise=world_noise,
            )
            if self.second_channel_client_sessions:
                self.mesh.away_missed = 0
                self._schedule_b_client_sessions()

    def _place_observers(self):
        """Pick ordinary nodes spread through the mesh, preferring the middle over the fringe."""
        candidates = [
            i
            for i in range(self.opts.nodes)
            if i not in self.servers and self.mesh.neighbours[i]
        ]
        if not candidates or self.opts.observers <= 0:
            return
        depth = self.mesh.hops_from(sorted(self.servers)) if self.servers else {}
        candidates.sort(key=lambda i: (depth.get(i, 99), -len(self.mesh.neighbours[i])))
        step = max(1, len(candidates) // self.opts.observers)
        for i in candidates[::step][: self.opts.observers]:
            self.observers[i] = {
                "direct": set(),
                "overheard": set(),
                "placement_error_s": [],
                "hops_to_server": depth.get(i, -1),
                "hop_limit": self.mesh.hop_limit_for(i),
                "degree": len(self.mesh.neighbours[i]),
            }

    def server_separation(self):
        """Pairwise hop distances between servers - the topology arm's independent variable."""
        out = []
        keys = sorted(i for i in self.servers if i not in self.absent_servers)
        for a in keys:
            depth = self.mesh.hops_from([a])
            for b in keys:
                if b > a:
                    out.append(depth.get(b, -1))
        return out

    # ---- ingest -----------------------------------------------------------------------

    def _archive_indexes(self):
        """The nodes the hearing target counts: the world's recorded archives, else the servers."""
        if self._archive_nodes is None:
            if self.scenario is not None and self.scenario.archives:
                self._archive_nodes = set(self.scenario.archives)
            else:
                self._archive_nodes = set(self.servers)
        return self._archive_nodes

    def _up_at(self, sim_t):
        """The target observers that were up around this packet in the capture mask."""
        mask = self.observer_mask
        if not mask or sim_t is None:
            return set()
        t = self.replay_window_start + sim_t / 1000.0
        up = set()
        for node in self._target_observers:
            for start, end in mask.get(str(node), ()):
                if (start <= t < end) if self.mask_half_open else (start <= t <= end):
                    up.add(node)
                    break
        return up

    def _note_class_reception(self, node, packet, snr=None):
        if self.warmup_ms and packet.id in getattr(self.generator, "warmup_ids", ()):
            return
        if getattr(packet, "invisible", False):
            return
        if _packet_origin_class(packet, getattr(self, "mesh", None)) == "hidden":
            return
        kind = packet.kind or str(packet.portnum)
        if (
            getattr(self, "payload_free_texts", "ignore") != "legacy"
            and packet.payload is None
            and kind == "text"
        ):
            key = (node.index, packet.id)
            if key not in self.payload_free_text_seen:
                self.payload_free_text_seen.add(key)
                self.payload_free_text_receptions += 1
            if self.payload_free_texts == "ignore":
                return
        # A direct copy can arrive after a relayed first copy; the direct set is updated
        # before the first-copy dedup so any 0-hop copy counts.
        origin_class = _packet_origin_class(packet, getattr(self, "mesh", None))
        source_ref = getattr(packet, "source_ref", None)
        replay_row = getattr(packet, "replay_row", None)
        if node.index in self._target_observers:
            heard = self.observer_by_class.setdefault(kind, {})
            entry = heard.setdefault(
                packet.id,
                {"nodes": 0, "hops": [], "snr": [], "observers": set(),
                 "hearings": [], "direct": set(), "sender": None,
                 "proxy": bool(getattr(packet, "proxy", False)),
                 "tail": bool(getattr(packet, "tail", False)),
                 "synthetic": bool(getattr(packet, "synthetic", False)),
                 "origin_class": origin_class,
                 "source_ref": source_ref,
                 "replay_row": replay_row,
                 "sim_t": self.mesh.now, "at_hop": {}},
            )
            entry["sender"] = packet.origin
            entry.setdefault("origin_class", origin_class)
            entry.setdefault("source_ref", source_ref)
            entry.setdefault("replay_row", replay_row)
            if packet.hops_taken() == 0:
                entry["direct"].add(node.index)
        seen = self.heard_by_class.setdefault(kind, {})
        key = (node.index, packet.id)
        if key in seen:
            return
        seen[key] = True
        provenance = getattr(self, "heard_provenance", None)
        if provenance is not None:
            provenance.setdefault(kind, {})[key] = {
                "origin_class": origin_class,
                "source_ref": source_ref,
                "replay_row": replay_row,
            }
        _account_per_node(self, node.index, kind, packet)
        if packet.destination == M.BROADCAST and node.index in self._archive_indexes():
            heard = self.archive_by_class.setdefault(kind, {})
            entry = heard.setdefault(
                packet.id, {"nodes": 0, "hops": [], "snr": [],
                            "origin_class": origin_class,
                            "source_ref": source_ref,
                            "replay_row": replay_row}
            )
            entry.setdefault("origin_class", origin_class)
            entry.setdefault("source_ref", source_ref)
            entry.setdefault("replay_row", replay_row)
            entry["nodes"] += 1
            entry["hops"].append(packet.hops_taken())
            if snr is not None:
                entry["snr"].append(float(snr))
        if node.index in self._target_observers:
            heard = self.observer_by_class.setdefault(kind, {})
            entry = heard.setdefault(
                packet.id,
                {"nodes": 0, "hops": [], "snr": [], "observers": set(),
                 "hearings": [], "direct": set(), "sender": packet.origin,
                 "synthetic": bool(getattr(packet, "synthetic", False)),
                 "origin_class": origin_class,
                 "source_ref": source_ref,
                 "replay_row": replay_row,
                 "proxy": bool(getattr(packet, "proxy", False)),
                 "tail": bool(getattr(packet, "tail", False)),
                 "at_hop": {}},
            )
            if self.uptime_mask is not None and not reach_mod.up_at(
                self.uptime_mask, self.uptime_window, node.index, entry["sim_t"],
                half_open=self.mask_half_open,
            ):
                return
            _account_gateway_heard(self, node.index, kind, packet)
            entry["nodes"] += 1
            entry["observers"].add(node.index)
            hop = packet.hops_taken()
            entry["at_hop"].setdefault(hop, set()).add(node.index)
            entry["hops"].append(hop)
            entry["hearings"].append((hop, float(snr) if snr is not None else None))
            if snr is not None:
                entry["snr"].append(float(snr))
        if self.bin_ms:
            # By reception time, not origination: over an hour-wide bin the two agree except at
            # the boundaries, which is why each bin records its own denominator. MODEL.md.
            slot = self.received_bins.setdefault(int(self.mesh.now // self.bin_ms), {})
            slot[kind] = slot.get(kind, 0) + 1
        # Split by the receiver's own hop limit, so "does turning it up help me" is answerable
        # separately from "does it help everyone else".
        limit = self.mesh.hop_limit_for(node.index)
        stats = self.hop_stats.setdefault(
            limit, {"nodes": set(), "received": 0, "hops": []}
        )
        stats["nodes"].add(node.index)
        stats["received"] += 1
        hops = packet.hops_taken()
        stats["hops"].append(hops)
        if packet.kind == "text":
            h = self.hops_away_hist[node.index]
            h[hops] = h.get(hops, 0) + 1
        # Only at the node it was addressed to: counting the flood reaching a bystander is how
        # an addressed protocol gets credited with a broadcast's reach.
        if packet.kind == "dm":
            sent = self.generator.dm_sent.get(packet.id)
            if sent is not None and sent[1] == node.index:
                self.dm_delivered.setdefault(
                    packet.id, (hops, self.mesh.now - sent[2])
                )

    def _origin_class_of(self, packet):
        return _packet_origin_class(packet, getattr(self, "mesh", None))

    def _note_replay_attempt(self, replay_row, kind, origin_class, source_ref,
                             composed, reason):
        entry = self._oa_replay_rows.get(replay_row)
        if entry is None:
            entry = {
                "replay_row": replay_row,
                "kind": kind,
                "origin_class": origin_class,
                "source_ref": source_ref,
                "composed": bool(composed),
                "refusal_reason": None if composed else (reason or "unknown"),
            }
            self._oa_replay_rows[replay_row] = entry
        else:
            entry["kind"] = kind
            entry["origin_class"] = origin_class
            entry["source_ref"] = source_ref
            if composed:
                entry["composed"] = True
                entry["refusal_reason"] = None
            elif not entry.get("composed") and reason:
                entry["refusal_reason"] = reason
        if (
            origin_class in ("proxy", "tail", "synthetic")
            and source_ref is None
        ):
            self._oa_source_exact = False

    def _note_replay_composed(self, packet, kind, origin_class, source_ref):
        row = getattr(packet, "replay_row", None)
        if row is None:
            return
        entry = self._oa_replay_rows.get(row)
        if entry is None:
            self._oa_replay_rows[row] = {
                "replay_row": row,
                "kind": kind,
                "origin_class": origin_class,
                "source_ref": source_ref,
                "composed": True,
                "refusal_reason": None,
            }
        else:
            entry["kind"] = kind
            entry["origin_class"] = origin_class
            entry["source_ref"] = source_ref
            entry["composed"] = True
            entry["refusal_reason"] = None

    def _on_transmit(self, tx):
        """Record every transmission by exact origin, role and airtime, then the SF++ hook."""
        packet = tx.packet
        origin_class = self._origin_class_of(packet)
        kind = packet.kind or str(packet.portnum)
        source = getattr(packet, "source_ref", None)
        duration = max(0.0, tx.end - tx.start)
        relay = bool(getattr(packet, "relay", False))
        role = "rebroadcast" if relay else "origination"
        target = self._oa_rebroadcast if relay else self._oa_transmitted
        _origin_add(target, origin_class, kind, source)
        airtime = self._oa_airtime
        airtime["total"] += duration
        airtime["by_origin"][origin_class] = (
            airtime["by_origin"].get(origin_class, 0.0) + duration
        )
        by_kind = airtime["by_origin_kind"].setdefault(origin_class, {})
        by_kind[kind] = by_kind.get(kind, 0.0) + duration
        if source is not None:
            key = str(source)
            airtime["by_source"][key] = airtime["by_source"].get(key, 0.0) + duration
        _origin_add(airtime["by_role"][role], origin_class, kind, source, duration)
        if not relay:
            self._oa_origin_tx_ids.add(packet.id)
        elif not packet.rx_rssi:
            # Hop-by-hop frames have relay=True without a received RSSI; keep the mesh counter
            # equal to the accounting role.
            self.mesh.stats["rebroadcasts"] += 1
        self._on_sr_transmit(tx)

    def _on_sr_transmit(self, tx):
        """Record one SF++ transmission, before reception decides what it delivered.

        Output only. Item frames name one text; coded frames name the members they could recover.
        A relaying copy keeps the original's `rx_rssi`, which is how the mesh tells it apart.
        """
        kind = tx.packet.kind
        if not kind or not str(kind).startswith(("sr:", "chain:")):
            return
        texts = ()
        payload = tx.packet.payload
        if isinstance(payload, dict):
            if kind == "sr:item_frame" and payload.get("hash"):
                texts = (payload["hash"],)
            elif kind == "sr:coded" and payload.get("members"):
                texts = tuple(payload["members"])
        self.sr_transmissions[tx.uid] = {
            "uid": tx.uid,
            "kind": kind,
            "src": tx.tx_node,
            "t": tx.start,
            "end": tx.end,
            "relay": bool(tx.packet.rx_rssi),
            "texts": texts,
            "new": [],
        }

    def overhear_nodes(self):
        """The ordinary nodes that run the overhearing logic, from their own seeded stream."""
        if self._overhear_selected is None:
            ordinary = [
                i for i in range(len(self.mesh.nodes)) if i not in self.designated
            ]
            self._overhear_selected = overhear_selection(
                self.seed, ordinary, self.overhear_fraction
            )
        return self._overhear_selected

    def _files_overheard(self, node_index):
        """Does this node file an SF++ frame it overheard? Archives always do."""
        if node_index in self.designated:
            return True
        return node_index in self.overhear_nodes()

    # ---- relay-cost arms ---------------------------------------------------------------

    def _peer_note_advert(self, observer, payload, hops):
        """Learn a peer archive's distance and advert loss from one advert it sent.

        The loss rule is the buddy table's, ported: a gap in the sender's advert sequence is
        smoothed with the same decay, so a link that loses half its adverts reads about 0.5.
        """
        if self.advert_hop_limit != "peer-table":
            return
        peer = payload.get("src")
        if peer is None or peer == observer or peer not in self.servers:
            return
        now = self.mesh.now
        rows = self.peer_table.setdefault(observer, {})
        row = rows.get(peer)
        if row is None:
            row = rows[peer] = {
                "hops": None,
                "loss": 0.0,
                "samples": 0,
                "last_heard": now,
                "last_seq": None,
            }
        row["last_heard"] = now
        if hops is not None and hops >= 0:
            row["hops"] = int(hops)
        seq = payload.get("seq")
        if seq is None:
            return
        if row["last_seq"] is None:
            row["last_seq"] = seq - 1
        for lost in [1.0] * min(20, max(0, seq - row["last_seq"] - 1)) + [0.0]:
            row["loss"] += BUDDY_LOSS_ALPHA * (lost - row["loss"])
            row["samples"] += 1
        row["last_seq"] = seq

    def _peer_prune(self, observer):
        """Forget peers that have gone silent, so a stale distance cannot set the hop limit."""
        rows = self.peer_table.get(observer)
        if not rows:
            return
        cutoff = self.mesh.now - self.peer_expiry_ms
        for peer in [p for p, row in rows.items() if row["last_heard"] < cutoff]:
            del rows[peer]

    def _peer_farthest(self, observer):
        """Hops to the farthest peer archive still in the table, or None before any is heard."""
        self._peer_prune(observer)
        rows = self.peer_table.get(observer) or {}
        hops = [row["hops"] for row in rows.values() if row["hops"] is not None]
        return max(hops) if hops else None

    def _advert_sequence(self, server):
        """The sender's advert sequence byte, or None when the peer table is not in use."""
        if self.advert_hop_limit != "peer-table":
            return None
        seq = self.advert_seq.get(server.index, 0) + 1
        self.advert_seq[server.index] = seq
        return seq

    def _advert_hop_limit(self, server):
        """Advert hop limit: the operator's fixed limit, or the farthest peer archive plus one."""
        if self.advert_hop_limit != "peer-table":
            return None
        farthest = self._peer_farthest(server.index)
        if farthest is None:
            # Before the first peer advert there is nothing to size against: keep today's limit.
            return self.mesh.hop_limit_for(server.index)
        return farthest + 1

    def _advert_send(self, server, payload, length, polite=False):
        """Send a broadcast advert, naming a hop limit only when the table arm sets one."""
        limit = self._advert_hop_limit(server)
        kwargs = self._gate_kw(polite=polite)
        if limit is not None:
            kwargs["hop_limit"] = limit
        return self._sr_send(server.index, "sr:advert", payload, length, **kwargs)

    def _frame_hop_limit(self, reply_hops, hop_limit):
        """An item frame's hop limit; --sfpp-hop-by-reach sizes it from the request's hops."""
        if getattr(self.opts, "sfpp_hop_by_reach", False) and reply_hops is not None:
            self.counters.hop_by_reach_frames += 1
            return max(0, int(reply_hops)) + 1
        return hop_limit

    def _reply_hop_limit(self, hops):
        """A broadcast reply's hop limit from the request's hops taken, or None for today's fixed."""
        if self.reply_hop_limit == "fixed" or hops is None:
            return None
        taken = max(0, int(hops))
        if self.reply_hop_limit == "request-plus-1":
            return taken + 1
        if self.reply_hop_limit == "request-plus-2":
            return taken + 2
        return None

    def _served_to_another(self, server, sid, window_s, requester):
        """The firmware's servedToAnother: a recent entry for this object sent to someone else.

        In `skip`, a requester refused once is served if it asks again inside the cooldown: it
        evidently missed the overheard copy. A requester not yet refused is still refused once.
        `broadcast-once` keeps its own rule; `cooldown_s` 0 is off.
        """
        if self.serve_once == "off" or self.serve_cooldown_ms <= 0:
            return None
        now = self.mesh.now
        rows = [
            entry
            for entry in self.recent_serves.get(server.index, ())
            if entry["sid"] == sid
            and entry["window_s"] == window_s
            and now - entry["at_ms"] < self.serve_cooldown_ms
        ]
        if self.serve_once == "skip":
            served_elsewhere = next(
                (
                    entry
                    for entry in rows
                    if entry.get("mark") == "served" and entry["to"] != requester
                ),
                None,
            )
            mine = next(
                (
                    entry
                    for entry in rows
                    if entry.get("mark") in ("refused", "retried")
                    and entry["to"] == requester
                ),
                None,
            )
            if served_elsewhere is None:
                return None
            if mine is not None and mine.get("mark") == "refused":
                # Each refusal earns exactly one more serve, never more.
                mine["mark"] = "retried"
                return None
            if mine is None:
                # A requester not yet refused is refused once, and the refusal is remembered.
                self._note_served(
                    server, sid, window_s, requester, mark="refused"
                )
            return served_elsewhere
        blocking = None
        for entry in rows:
            if entry["broadcast"]:
                # A broadcast went to everyone, so it blocks this requester too.
                return entry
            if entry["to"] != requester:
                blocking = entry
        return blocking

    def _serve_once_decision(self, server, sid, window_s, requester):
        """One request for one short ID: serve it, skip it, or broadcast it once for everyone."""
        entry = self._served_to_another(server, sid, window_s, requester)
        if entry is None:
            return "serve"
        if self.serve_once == "broadcast-once" and not entry["broadcast"]:
            return "broadcast"
        return "skip"

    def _note_served(
        self, server, sid, window_s, requester, broadcast=False, mark="served"
    ):
        """The firmware's noteServed: served, or refused because another requester had it."""
        if self.serve_once == "off" or self.serve_cooldown_ms <= 0:
            return
        rows = self.recent_serves.setdefault(server.index, [])
        cutoff = self.mesh.now - self.serve_cooldown_ms
        rows[:] = [entry for entry in rows if entry["at_ms"] >= cutoff]
        served = mark == "served"
        rows.append(
            {
                "sid": sid,
                "window_s": window_s,
                "to": requester,
                "at_ms": self.mesh.now,
                "broadcast": (
                    broadcast or self.opts.provide_transport == "broadcast"
                )
                if served
                else False,
                "mark": mark,
            }
        )
        del rows[:-256]

    # ---- hole ledger -------------------------------------------------------------------

    def _ledger_progress_ms(self, ids, server=None, peer=None):
        """2 x (ids + 1) x max(own drain, declared pacing) + 30 s, the firmware's deadline."""
        drain_s = self.ledger_drain_s
        if self.mvp and server is not None:
            drain_s = server.pacer.interval_ms / 1000.0
            code = self.peer_pacing.get((server.index, peer))
            if code:
                drain_s = max(drain_s, pacing_code_to_drain_ms(code) / 1000.0)
        return (2 * (max(0, int(ids)) + 1) * drain_s + 30.0) * 1000.0

    def _peer_link(self, observer):
        link = self.peer_links.get(observer)
        if link is None:
            link = self.peer_links[observer] = PL.PeerLinks()
        return link

    def _note_peer_advert(self, observer, peer):
        """An advert from a peer: fold its cadence gap and its inbound loss."""
        if not self.mvp:
            return
        link = self._peer_link(observer)
        link.note_advert(peer, self.mesh.now)
        self._note_peer_loss(observer, peer)

    def _note_peer_loss(self, observer, peer):
        ledger = self.hole_ledgers.get(observer)
        if ledger is None or not self.mvp:
            return
        link = self._peer_link(observer)
        ledger.set_peer_loss(
            peer, link.loss_percent(peer), link.rated(peer), link.samples(peer)
        )

    def _ledger_pull_begin(self, server, peer, sids, listing=False, ids=None):
        token = self.ledger_pull_next
        self.ledger_pull_next += 1
        count = len(sids) if ids is None else int(ids)
        record = {
            "observer": server.index,
            "peer": peer,
            "listing": bool(listing),
            "expected": count,
            "by_peer": 0,
            "by_others": 0,
            "rx": False,
            "remaining": set(sids),
            "deadline_ms": self.mesh.now + self._ledger_progress_ms(
                count, server, peer
            ),
        }
        self.ledger_pulls[token] = record
        self.mesh.at(
            record["deadline_ms"], lambda t=token: self._ledger_pull_end(t)
        )
        return token

    def _ledger_pull_end(self, token):
        record = self.ledger_pulls.get(token)
        if record is None:
            return
        if self.mesh.now < record["deadline_ms"]:
            self.mesh.at(
                record["deadline_ms"], lambda t=token: self._ledger_pull_end(t)
            )
            return
        self._finish_pull(token)

    def _finish_pull(self, token):
        record = self.ledger_pulls.pop(token, None)
        if record is None:
            return
        if not self.mvp:
            return
        observer = record["observer"]
        peer = record["peer"]
        link = self._peer_link(observer)
        if record["listing"]:
            link.note_exchange(peer, 1, 1 if record["rx"] else 0)
        else:
            asked = record["expected"]
            expected = asked - min(record["by_others"], asked)
            link.note_exchange(peer, expected, record["by_peer"])
        self._note_peer_loss(observer, peer)
        if record.get("request_advert") and not record.get("rx"):
            # One unanswered request advert is the timeout fallback: use the listing next time.
            self.request_advert_disabled.add((observer, peer))
            self.request_advert_pulls.pop((observer, peer), None)
        served = record["rx"] if record["listing"] else record["by_peer"] > 0
        if served:
            ledger = self.hole_ledgers.get(observer)
            if ledger is not None:
                ledger.note_peer_served(peer)

    def _ledger_pull_deliver(self, observer, sid, source):
        entry = self.ledger_inflight.get((observer, sid))
        if entry is None:
            return
        record = self.ledger_pulls.get(entry.get("pull"))
        if record is None:
            return
        if source == record["peer"]:
            record["by_peer"] += 1
        else:
            record["by_others"] += 1
        record["remaining"].discard(sid)
        if not record["remaining"]:
            if getattr(self.opts, "overheard_recheck", False) and source != record["peer"]:
                self.counters.overheard_recheck += 1
                ledger = self.hole_ledgers.get(observer)
                advert = self.peer_advert.get((observer, record["peer"]))
                server = self.servers.get(observer)
                if ledger is not None and advert is not None and server is not None:
                    local = server.summary(
                        self.root_hash, 0, advert["capacity"], self.width
                    )
                    if (
                        local is None
                        or local.count != advert["count"]
                        or local.checksum != advert["checksum"]
                    ):
                        ledger.note_hole(self.root_hash, 0, record["peer"], 0, self.mesh.now)
            self._finish_pull(entry.get("pull"))
            server = self.servers.get(observer)
            if server is not None:
                self._drain_busy_adverts(server)

    def _ledger_pull_timeout(self, observer, sid):
        entry = self.ledger_inflight.get((observer, sid))
        if entry is None:
            return
        token = entry.get("pull")
        record = self.ledger_pulls.get(token)
        if record is None:
            return
        record["remaining"].discard(sid)
        if not record["remaining"]:
            self._finish_pull(token)

    def _ledger_pull_extend(self, observer, source):
        now = self.mesh.now
        tokens = set()
        for (obs, _sid), entry in self.ledger_inflight.items():
            if obs == observer and entry["peer"] == source:
                tokens.add(entry.get("pull"))
        for token in tokens:
            record = self.ledger_pulls.get(token)
            if record is None:
                continue
            deadline = now + self._ledger_progress_ms(
                len(record["remaining"]), self.servers.get(observer), source
            )
            if deadline > record["deadline_ms"]:
                record["deadline_ms"] = deadline

    def _ledger_for(self, observer):
        if not self.hole_ledger:
            return None
        ledger = self.hole_ledgers.get(observer)
        if ledger is None:
            ledger = self.hole_ledgers[observer] = HL.HoleLedger(
                mvp=self.mvp,
                retry_jitter=self.retry_jitter,
                jitter_rng=random.Random(
                    (int(self.seed) << 8) ^ int(observer) ^ 0x4A495454
                ),
            )
        return ledger

    def _ledger_note_difference(
        self, server, peer, difference, t0, t1, delay_ms=0.0, salt=0
    ):
        """An advert or listing adds holes for the IDs this archive lacks; it never sends."""
        ledger = self._ledger_for(server.index)
        if ledger is None:
            return 0
        now = self.mesh.now
        source = self.servers.get(peer)
        index = {}
        if source is not None:
            index = {
                self._sid(h, salt): h for h in self._range_members(source, t0, t1)
            }
        added = 0
        for sid in difference:
            if ledger.quarantined(self.root_hash, sid):
                continue
            message_hash = index.get(sid)
            age_s = 0
            if message_hash is not None:
                age_s = max(
                    0,
                    int(
                        (self.mesh.now - self._object_time_ms(source, message_hash))
                        / 1000.0
                    ),
                )
            if ledger.note_hole(
                self.root_hash, sid, peer, age_s, now, delay_ms=delay_ms
            ):
                if message_hash is not None:
                    ledger.note_hash(self.root_hash, sid, message_hash)
                self.ledger_salt[(server.index, sid)] = salt
                added += 1
        return added

    def _ledger_note_listing(self, server, peer, ids=1, delay_ms=0.0, t0=None, t1=None):
        """An undecodable mismatch is a listing hole with short ID 0, unless this peer is already
        an open hole's source. A repeated listing waits out the listing cooldown."""
        ledger = self._ledger_for(server.index)
        if ledger is None:
            return
        if ledger.has_holes_from(self.root_hash, peer):
            return
        now = self.mesh.now
        ledger.note_hole(
            self.root_hash, 0, peer, 0, now, delay_ms=delay_ms
        )
        self.ledger_listing_ids[(server.index, 0)] = max(1, int(ids))
        if t0 is not None and t1 is not None:
            self.ledger_listing_bounds[(server.index, 0)] = (float(t0), float(t1))
        hole = ledger.find(self.root_hash, 0)
        sent_at = self.last_listing_ms.get(server.index)
        if hole is not None and sent_at is not None:
            hole.next_retry_ms = max(
                hole.next_retry_ms, sent_at + self.listing_cooldown_ms
            )

    def _ledger_filled(self, node_index, message_hash, source=None):
        ledger = self.hole_ledgers.get(node_index)
        if ledger is None:
            return
        hole = ledger.find_by_hash(message_hash)
        if hole is None:
            hole = ledger.find(self.root_hash, self._sid(message_hash))
        if hole is None:
            return
        self._ledger_pull_deliver(node_index, hole.sid, source)
        ledger.filled(self.root_hash, hole.sid)
        server = self.servers.get(node_index)
        if server is not None and getattr(server, "settled_quarantined", None):
            server.settled_quarantined = [
                row
                for row in server.settled_quarantined
                if row["sid"] != hole.sid
            ]
        self.ledger_inflight.pop((node_index, hole.sid), None)

    def _ledger_strike_mismatch(self, node_index, payload):
        ledger = self.hole_ledgers.get(node_index)
        if ledger is None:
            return
        claimed = payload.get("hash")
        hole = ledger.find_by_hash(claimed) if claimed is not None else None
        if hole is None and claimed is not None:
            hole = ledger.find(self.root_hash, self._sid(claimed))
        if hole is not None:
            ledger.strike(
                self.root_hash, hole.sid, payload.get("src"), self.mesh.now
            )

    def _ledger_strike_frame(self, observer, source, dst, message_hash):
        """A refused object strikes only the ID it names, and only an answer we asked for.

        SfppExchange.cpp:431-441 strikes the frame's own short ID, gated on an item pull from that
        peer being active and the frame being addressed to us. The whole gate is preset-only; the
        non-preset baseline keeps the old strike-every-ID behaviour.
        """
        ledger = self.hole_ledgers.get(observer)
        if ledger is None:
            return
        if not self.mvp:
            for sid in self.ledger_requests.get((observer, source), ()):
                ledger.strike(self.root_hash, sid, source, self.mesh.now)
            return
        if message_hash is None or dst != observer:
            return
        # A listing pull is not an item pull (SfppPuller's pullFrom(listing=false)).
        pulling = any(
            obs == observer and entry["peer"] == source and sid != 0
            for (obs, sid), entry in self.ledger_inflight.items()
        )
        if not pulling:
            return
        ledger.strike(
            self.root_hash, self._sid(message_hash), source, self.mesh.now
        )

    def _ledger_deadline(self, observer, sid, peer):
        ledger = self.hole_ledgers.get(observer)
        if ledger is None:
            return
        entry = self.ledger_inflight.get((observer, sid))
        if entry is None or entry["peer"] != peer:
            return
        if self.mesh.now < entry["deadline_ms"]:
            return
        hole = ledger.find(self.root_hash, sid)
        if (
            hole is None
            or hole.state != HL.IN_FLIGHT
            or hole.in_flight_peer != peer
        ):
            return
        now = self.mesh.now
        ledger.failed(self.root_hash, sid, now)
        self._ledger_pull_timeout(observer, sid)
        self.ledger_inflight.pop((observer, sid), None)

    def _ledger_extend(self, observer, source):
        """Every frame from the source extends the progress deadline of its in-flight holes."""
        if not self.hole_ledger:
            return
        now = self.mesh.now
        for (obs, sid), entry in list(self.ledger_inflight.items()):
            if obs != observer or entry["peer"] != source:
                continue
            deadline = now + self._ledger_progress_ms(
                entry.get("ids", 1), self.servers.get(observer), source
            )
            entry["deadline_ms"] = deadline
            self.mesh.at(
                deadline,
                lambda o=obs, s=sid, p=source: self._ledger_deadline(o, s, p),
            )
        self._ledger_pull_extend(observer, source)

    def _ledger_track(self, server, peer, sids, deadline, ids=None, token=None):
        count = len(sids) if ids is None else ids
        for sid in sids:
            self.ledger_inflight[(server.index, sid)] = {
                "peer": peer,
                "deadline_ms": deadline,
                "ids": count,
                "pull": token,
            }
            self.mesh.at(
                deadline,
                lambda o=server.index, s=sid, p=peer: self._ledger_deadline(o, s, p),
            )

    def _ledger_release(self, server, sids):
        ledger = self.hole_ledgers.get(server.index)
        if ledger is None:
            return
        for sid in sids:
            ledger.release(self.root_hash, sid)

    def _ledger_send_items(self, server, peer, sids):
        """One item request for every hole due from this source, up to the frame's ID limit."""
        if self.util_gate and not self._tx_allowed(
            server.index, "sr:item_request", polite=True
        ):
            # A refused pull is released without counting an attempt; the hole stays due.
            self._ledger_release(server, sids)
            return
        salt = self.ledger_salt.get((server.index, sids[0]), 0)
        # The ledger works the whole window, so the request names no bucket; wage adds its scope.
        extra = {"window": True}
        if self.wage:
            bounds = self._server_window_bounds(server)
            if bounds is not None:
                t0, t1 = bounds
                extra.update({"t0": int(t0 // 1000.0), "t1": int(t1 // 1000.0)})
        self.ledger_requests[(server.index, peer)] = list(sids)
        request_id = None
        if self.reply_seq and self.mvp:
            self.reply_next = (self.reply_next % 127) + 1
            request_id = self.reply_next
            self.reply_requests[(peer, request_id)] = list(dict.fromkeys(sids))
        sent = self._send_item_request(
            server,
            peer,
            0,
            sids,
            salt=salt or None,
            extra=extra,
            polite=True,
            request_id=request_id,
        )
        if self.util_gate and not sent:
            self._ledger_release(server, sids)
            return
        if self.mvp and sent:
            self.hole_ledgers[server.index].charge_peer(peer, self.mesh.now)
        ids = len(sids)
        token = None
        if self.mvp:
            token = self._ledger_pull_begin(server, peer, sids, ids=ids)
            if request_id is not None:
                self.reply_pulls[(peer, request_id)] = token
        self._ledger_track(
            server,
            peer,
            sids,
            self.mesh.now + self._ledger_progress_ms(ids, server, peer),
            ids,
            token,
        )

    def _ledger_send_listing(self, server, sid, peer):
        bounds = self.ledger_listing_bounds.get((server.index, sid))
        if bounds is None:
            bounds = self._window_bounds()
        if bounds is None:
            self.hole_ledgers[server.index].failed(
                self.root_hash, sid, self.mesh.now
            )
            return
        t0, t1 = bounds
        capacity = int(getattr(self, "advert_window_capacity", 48) or 48)
        ids = self.ledger_listing_ids.get((server.index, sid), 1)
        per_frame = self.frame_ids_per_request or 40
        frames = max(1, math.ceil(ids / per_frame)) if self.mvp else ids
        listing_kind = (
            "sr:enum_request" if self.fallback_arm == "listing" else "sr:range_request"
        )
        if self.util_gate and not self._tx_allowed(
            server.index, listing_kind, polite=True
        ):
            self._ledger_release(server, [sid])
            return
        request_id = None
        serve_direct = bool(self.request_advert and self.mvp and (server.index, peer) not in self.request_advert_disabled)
        state = None
        if serve_direct:
            self.reply_next = (self.reply_next % 127) + 1
            request_id = self.reply_next
            # The plan's c = d + slack, bounded by the one-frame 48-element ceiling.
            capacity = min(48, max(4, int(ids) + 2))
            sent = self._send_request_advert(
                server, peer, t0, t1, capacity, request_id
            )
            if self.util_gate and not sent:
                self._ledger_release(server, [sid])
                return
        else:
            if self.fallback_arm == "listing":
                self._start_window_listing(server, peer, t0, t1)
            else:
                self._start_window_range(server, peer, t0, t1, capacity)
                state = self.range_state.get(server.index)
                if self.util_gate and (
                    state is None or state.get("outstanding") is None
                ):
                    self._ledger_release(server, [sid])
                    return
        self.last_listing_ms[server.index] = self.mesh.now
        if self.mvp:
            self.hole_ledgers[server.index].charge_peer(peer, self.mesh.now)
        token = (
            self._ledger_pull_begin(server, peer, [sid], listing=True, ids=frames)
            if self.mvp
            else None
        )
        if serve_direct and token is not None:
            self.request_advert_pulls[(server.index, peer)] = token
            self.ledger_pulls[token]["request_advert"] = True
        self._ledger_track(
            server,
            peer,
            [sid],
            self.mesh.now + self._ledger_progress_ms(frames, server, peer),
            frames,
            token,
        )

    def _send_request_advert(self, server, peer, t0, t1, capacity, request_id):
        """Send the plan's own REQUEST_ADVERT: the requester's interval sketch, addressed."""
        summary = self._range_summary(server, t0, t1, capacity)
        payload = {
            "src": server.index,
            "dst": peer,
            "requester": server.index,
            "t0": int(t0 // 1000.0),
            "t1": int(t1 // 1000.0),
            "c": int(capacity),
            "count": summary.count,
            "checksum": summary.checksum,
            "sketch": summary,
            "request_id": request_id,
            "content_class": self.content_class,
        }
        length = 20 + 4 * int(capacity) + 2
        self.counters.request_adverts += 1
        return self._sr_send(
            server.index, "sr:request_advert", payload, length, dst=peer
        )

    def _ledger_overheard_listing(self, server, payload):
        """A broadcast listing we did not ask for adds holes after one progress deadline."""
        ledger = self._ledger_for(server.index)
        if ledger is None:
            return
        peer = payload.get("src")
        t0 = float(payload.get("t0", 0)) * 1000.0
        t1 = float(payload.get("t1", 0)) * 1000.0
        capacity = int(payload.get("c", 4))
        peer_summary = payload.get("sketch")
        if peer_summary is None or getattr(peer_summary, "collisions", 0):
            return
        local = self._range_summary(
            server,
            t0,
            t1,
            capacity,
            include_settled=self.mvp,
        )
        difference = (
            peer_summary.sketch().decode()
            if local.count == 0
            else local.difference(peer_summary.sketch())
        )
        if difference is None:
            return
        missing = [
            sid
            for sid in difference
            if not ledger.quarantined(self.root_hash, sid)
        ]
        if missing:
            self._ledger_note_difference(
                server,
                peer,
                missing,
                t0,
                t1,
                delay_ms=self._ledger_progress_ms(len(missing), server, peer),
            )

    def _settle_quarantined(self, server):
        """Fold a quarantined hole into the summary when a peer's advert proves it is the only difference."""
        ledger = self.hole_ledgers.get(server.index)
        if ledger is None or not self.mvp:
            return
        self._settle_calls = getattr(self, "_settle_calls", 0) + 1
        now = self.mesh.now
        settled = server.settled_quarantined
        # Every due row from one peer reads the same advert and the same local window. The cache
        # is per quantum and holds the held-only summary: a new text updates it by one member,
        # and a settled row is added to a copy. Rebuilding from the whole store on every new text
        # was the last cost that grew with the day.
        quantum = int(now // WINDOW_QUANTUM_MS)
        cache_map = getattr(self, "_settle_cache", None)
        if cache_map is None:
            cache_map = self._settle_cache = {}
        cache = cache_map.get(server.index)
        if cache is None or cache["quantum"] != quantum:
            cache = {"quantum": quantum, "summaries": {}, "checked": {}}
            cache_map[server.index] = cache
        summaries = cache["summaries"]
        current_held = set(server.held)
        settled_sids = {row["sid"] for row in settled}
        settled_sig = tuple(sorted(settled_sids))
        held_sig = (
            len(server.held),
            int(getattr(server, "write_count", 0)),
            int(getattr(server, "next_counter", 0)),
        )
        differences = {}
        for due in ledger.collect_quarantined(now):
            if due["sid"] in settled_sids:
                continue
            for peer in ledger.sources_for(due["root"], due["sid"]):
                advert = self.peer_advert.get((server.index, peer))
                if advert is None or advert.get("sketch") is None:
                    continue
                window_ms = advert.get("window_ms") or self.window_ms
                if not window_ms or window_ms <= 0:
                    continue
                t0, t1 = self._quantum_window_bounds(
                    window_ms, self.window_margin_ms, advert.get("shift", 0)
                )
                # The local summary is the server's, not the peer's: the same window and
                # capacity give the same held set for every peer. Keying by peer rebuilt it ten
                # times in a tick and let that cost grow with the quarantined population.
                key = (t0, t1, advert["capacity"])
                check_key = (bytes(due["root"]), int(due["sid"]), int(peer))
                advert_sig = (
                    int(advert["count"]),
                    int(advert["checksum"]),
                    int(advert["capacity"]),
                    int(advert.get("shift", 0)),
                    t0,
                    t1,
                )
                check_sig = (advert_sig, held_sig, settled_sig)
                if cache["checked"].get(check_key) == check_sig:
                    continue
                cache["checked"][check_key] = check_sig
                entry = summaries.get(key)
                settled_now = {
                    row["sid"]
                    for row in settled
                    if self._settled_row_in_window(row, t0, t1)
                }
                if entry is None:
                    self._settle_summaries = getattr(self, "_settle_summaries", 0) + 1
                    base = self._range_summary(server, t0, t1, advert["capacity"])
                    local = base.copy()
                    for row in settled:
                        if row["sid"] in settled_now:
                            local.add(row["sid"], row["checksum"])
                    entry = {
                        "base": base,
                        "included": set(current_held),
                        "local": local,
                        "settled": settled_now,
                    }
                    summaries[key] = entry
                else:
                    added = current_held - entry["included"]
                    removed = entry["included"] - current_held
                    for message_hash in added:
                        if self._row_in_window(server, message_hash, t0, t1):
                            sid = self._sid(message_hash)
                            contribution = self._checksum(message_hash)
                            entry["base"].add(sid, contribution)
                            entry["local"].add(sid, contribution)
                    for message_hash in removed:
                        if self._row_in_window(server, message_hash, t0, t1):
                            sid = self._sid(message_hash)
                            contribution = self._checksum(message_hash)
                            entry["base"].remove(sid, contribution)
                            entry["local"].remove(sid, contribution)
                    entry["included"] = current_held
                    by_sid = {
                        row["sid"]: row
                        for row in settled
                        if self._settled_row_in_window(row, t0, t1)
                    }
                    for sid in settled_now - entry["settled"]:
                        entry["local"].add(sid, by_sid[sid]["checksum"])
                    for sid in entry["settled"] - settled_now:
                        # The row is gone; its checksum is no longer in the list, so rebuild once.
                        self._settle_summaries = getattr(self, "_settle_summaries", 0) + 1
                        base = self._range_summary(server, t0, t1, advert["capacity"])
                        local = base.copy()
                        for row in settled:
                            if row["sid"] in settled_now:
                                local.add(row["sid"], row["checksum"])
                        entry["base"] = base
                        entry["local"] = local
                        entry["settled"] = set(settled_now)
                        break
                    else:
                        entry["settled"] = settled_now
                local = entry["local"]
                if local.count + 1 != advert["count"]:
                    continue
                diff_key = (key, advert["count"], advert["checksum"])
                if diff_key in differences:
                    difference = differences[diff_key]
                else:
                    difference = (
                        advert["sketch"].sketch().decode()
                        if local.count == 0
                        else local.difference(advert["sketch"].sketch())
                    )
                    differences[diff_key] = difference
                if difference is None or set(difference) != {due["sid"]}:
                    continue  # another difference rides along
                stamp = now - due["age_s"] * 1000
                settled.append(
                    {
                        "sid": due["sid"],
                        "checksum": advert["checksum"] ^ local.checksum,
                        "stamp_ms": max(0.0, float(stamp)),
                    }
                )
                settled_sids.add(due["sid"])
                # The local summary gained this settled row. Update the cached differences by
                # toggling the same member, and remember it so the next tick does not add it again.
                entry["settled"].add(due["sid"])
                for stale, cached in list(differences.items()):
                    if stale[0] == key and cached is not None:
                        differences[stale] = set(cached) ^ {due["sid"]}
                break
        server.settled_quarantined = [
            row
            for row in server.settled_quarantined
            if ledger.quarantined(self.root_hash, row["sid"])
        ]

    def _ledger_tick(self):
        """The firmware's runOnce: only the ledger launches requests, one in flight per hole."""
        self._ledger_ticks += 1
        now = self.mesh.now
        for observer, ledger in list(self.hole_ledgers.items()):
            server = self.servers.get(observer)
            if server is None or observer in self.listen_only:
                continue
            window_s = int(
                ((server.window_ms or self.window_ms) or 0) / 1000.0
            )
            if window_s > 0:
                ledger.expire(now, window_s)
            # The firmware settles quarantined holes on the puller's tick, not on an advert.
            self._settle_quarantined(server)
            due = ledger.next_due(now)
            if due is None:
                continue
            if due["sid"] == 0:
                if due["peer"] not in self.servers:
                    ledger.failed(self.root_hash, 0, now)
                    continue
                sent_at = self.last_listing_ms.get(observer)
                if sent_at is not None:
                    remaining = self.listing_cooldown_ms - (now - sent_at)
                    if remaining > 0:
                        ledger.defer(self.root_hash, 0, now, remaining)
                        continue
                self._ledger_send_listing(server, 0, due["peer"])
                continue
            if due["peer"] not in self.servers:
                ledger.failed(self.root_hash, due["sid"], now)
                continue
            sids = [due["sid"]]
            per_frame = self.frame_ids_per_request or 40
            while len(sids) < per_frame:
                more = ledger.next_due_from(
                    self.root_hash, due["peer"], now
                )
                if more is None:
                    break
                sids.append(more["sid"])
            self._ledger_send_items(server, due["peer"], sids)
        self.mesh.at(now + self.ledger_tick_ms, self._ledger_tick)

    def _mvp_report(self):
        if not self.mvp:
            return None
        return {
            "hole_ledger": self.hole_ledger,
            "serve_once": self.serve_once,
            "serve_cooldown_s": round(self.serve_cooldown_ms / 1000.0, 1),
            "listing_cooldown_s": round(self.listing_cooldown_ms / 1000.0, 1),
            "window_aware_capacity": self.window_aware_capacity,
            "known_over_capacity_skip": self.window_aware_capacity,
            "provide_transport": self.opts.provide_transport,
            "dm_transport": self.dm_transport,
            "util_gate": self.util_gate,
            "pacer_interval_s": round(
                float(getattr(self.opts, "pacer_interval_s", 20.0)), 1
            ),
            "pacer_window_s": round(
                float(getattr(self.opts, "pacer_window_s", 600.0)), 1
            ),
            "pacer_max_frames": int(getattr(self.opts, "pacer_max_frames", 0)),
            "serve_fair_share": True,
            "serve_round_robin": True,
            "window_quantum_s": 300,
            "declared_pacing": True,
            "advert_retry_s": 60,
            "peer_request_budget": 12,
            "peer_request_window_s": 600,
            "strike_decay_s": 3600,
            "peer_loss": True,
            "server_ranking": True,
            "quarantine_settle": True,
            "hold_unattested": self.hold_unattested,
            "frame_body_max": int(self.frame_body_max),
            "legacy_only_paths": list(LEGACY_ONLY_PATHS),
            "signature_overhead_bytes": SIGNATURE_OVERHEAD_BYTES,
        }

    def _ledger_report(self):
        report = {}
        for observer, ledger in sorted(self.hole_ledgers.items()):
            row = {
                "holes": ledger.size(),
                "quarantined": sum(
                    1
                    for hole in ledger.holes
                    if hole.state == HL.QUARANTINED
                ),
            }
            if self.retry_jitter:
                row["retry_jitter_draws"] = ledger.jitter_draws
            report[str(observer)] = row
        return report

    # ---- advert cadence ----------------------------------------------------------------

    def _cadence_state(self, server):
        if not hasattr(server, "cadence_x"):
            server.cadence_x = 1.0
            server.cadence_heard = set()
            server.cadence_mismatch = False
            server.cadence_new_peer = False
            server.known_peers = set()

    def _cadence_peer_heard(self, server, peer, matched):
        """One peer advert heard since this archive's last own advert."""
        if self.advert_cadence != "scaled":
            return
        self._cadence_state(server)
        if peer not in server.known_peers:
            server.known_peers.add(peer)
            server.cadence_new_peer = True
        server.cadence_heard.add(peer)
        if not matched:
            server.cadence_mismatch = True

    def _server_has_open_hole(self, server):
        ledger = self.hole_ledgers.get(server.index)
        if ledger is not None:
            return any(hole.state != HL.QUARANTINED for hole in ledger.holes)
        return bool(
            server.pending_exchanges
            or server.item_request_inflight
            or server.failed_pulls
        )

    def _update_cadence(self, server):
        """After an advert: double while every peer matched and no hole is open, else reset."""
        if self.advert_cadence != "scaled":
            return
        self._cadence_state(server)
        if (
            not server.cadence_mismatch
            and not server.cadence_new_peer
            and not self._server_has_open_hole(server)
        ):
            server.cadence_x = min(8.0, server.cadence_x * 2.0)
        else:
            server.cadence_x = 1.0
        server.cadence_heard = set()
        server.cadence_mismatch = False
        server.cadence_new_peer = False

    def _cadence_multiplier(self, server):
        if self.advert_cadence != "scaled":
            return 1.0
        self._cadence_state(server)
        return server.cadence_x

    def detection_summary(self):
        lags = []
        for message_hash, (held_at, holder) in self.detection["held"].items():
            asked = self.detection["requested"].get(message_hash)
            if asked is None or asked[1] == holder:
                continue
            lags.append(max(0.0, (asked[0] - held_at) / 1000.0))
        lags.sort()
        if not lags:
            return {"pairs": 0, "p50_s": None, "p90_s": None, "mean_s": None}
        def at(p):
            return round(lags[min(len(lags) - 1, int(p * (len(lags) - 1)))], 1)
        return {
            "pairs": len(lags),
            "p50_s": at(0.5),
            "p90_s": at(0.9),
            "mean_s": round(statistics.mean(lags), 1),
        }

    def peer_archive_report(self):
        """The learned peer table, for a test or a result reader."""
        self._peer_prune_all()
        now = self.mesh.now
        return {
            str(observer): {
                "advert_hops": self._advert_hop_limit(self.servers[observer]),
                "peers": {
                    str(peer): {
                        "hops": row["hops"],
                        "loss": round(row["loss"], 3),
                        "samples": row["samples"],
                        "reliable": row["samples"] >= BUDDY_MIN_SAMPLES,
                        "last_heard_s": round((now - row["last_heard"]) / 1000.0, 1),
                    }
                    for peer, row in sorted(rows.items())
                },
            }
            for observer, rows in sorted(self.peer_table.items())
            if observer in self.servers
        }

    def _peer_prune_all(self):
        for observer in list(self.peer_table):
            self._peer_prune(observer)

    def _on_receive(self, node, packet, rssi, snr):
        if getattr(packet, "origin_class", None) == "hidden":
            return
        # The second class has its own proxy campaign; route its live packets and its SF++ frames
        # there so a class sketch, hole or advert is never compared with text's.
        if self.class_campaigns:
            proxy = self.class_campaigns.get(packet.kind)
            if proxy is not None:
                proxy._on_receive(node, packet, rssi, snr)
                return
            if (
                packet.kind
                and packet.kind.startswith("sr:")
                and packet.payload is not None
            ):
                cls = int(packet.payload.get("content_class", CONTENT_CLASS_TEXT))
                for proxy in self.class_campaigns.values():
                    if cls == proxy.content_class:
                        proxy._on_receive(node, packet, rssi, snr)
                        return
        self._note_class_reception(node, packet, snr)
        if (
            self.dm_transport == "transport"
            and packet.destination != M.BROADCAST
            and node.index != packet.destination
        ):
            # A relay on the path, not the addressee. It carried the packet; it does not read it.
            return
        if packet.kind in self.archived_kinds:
            reorder_ms = float(getattr(self.opts, "reorder_ms", 0.0) or 0.0)
            if reorder_ms and node.index in self.servers:
                delay = self.rng.uniform(0.0, reorder_ms)
                self.mesh.at(
                    self.mesh.now + delay,
                    lambda n=node, p=packet: self._on_text(n, p),
                )
            else:
                self._on_text(node, packet)
        elif packet.kind == "sr:coded" and packet.payload is not None:
            self._recv_coded_frame(node.index, packet.payload)
        elif packet.kind == "sr:item_frame" and packet.payload is not None:
            # A directed item is the addressee's; a broadcast one is useful to every node that
            # overhears it, and an `addressed` one is readable on the channel by whoever runs the
            # filing logic. `dm` stays the counterfactual where only the addressee files.
            if node.index in self.servers:
                # A frame from the source, even one addressed elsewhere, is progress.
                self._ledger_extend(node.index, packet.payload.get("src"))
            broadcast = packet.destination == M.BROADCAST
            requested = broadcast and packet.payload.get("dst") == node.index
            if packet.destination == node.index or requested:
                self._offer_frame(node.index, packet.payload)
            elif (broadcast or self.opts.provide_transport == "addressed") and self._files_overheard(
                node.index
            ):
                self._offer_frame(node.index, packet.payload)
        elif packet.kind and packet.kind.startswith("chain:"):
            if node.index in self.servers:
                self._on_sr(node, packet)
            elif packet.kind == "chain:link_provide" and packet.payload is not None:
                # A walked link carries the same replay header as an SR provide (chain.py's
                # `on_link_request` puts it there on purpose), so whoever overhears it can file it
                # on the same terms. Without this the chain arm reported no bystander pickup at
                # all - not because it cannot produce one, but because nothing was listening.
                self._on_overheard_replay(node, packet)
        elif (
            self.second_channel_client_sessions
            and node.index not in self.servers
            and packet.kind == "sr:advert"
        ):
            # A client's advert is only news that its window has items the client lacks.
            if self.second_channel_gap_pull and packet.payload is not None:
                self.b_gap_adverts[(node.index, packet.payload.get("src"))] = packet.payload
            self._maybe_gap_session(node.index, packet.payload)
        elif (
            self.second_channel_client_sessions
            and node.index not in self.servers
            and packet.kind == "sr:request_done"
        ):
            self._recv_b_session_done(node.index, packet.payload)
        elif (
            self.second_channel_client_sessions
            and node.index not in self.servers
            and packet.kind == "sr:not_held"
        ):
            self._recv_b_session_not_held(node.index, packet.payload)
        elif packet.kind and packet.kind.startswith("sr:"):
            self._on_sr(node, packet)

    def _global_counter(self, message_hash):
        """Origination order across the whole mesh. A FICTION, kept only as an upper bound.

        No canonical counter exists, so this describes a mesh that cannot be built - MODEL.md.
        """
        counter = self.counter_of.get(message_hash)
        if counter is None:
            order = self.generator.text_order
            while self._counted < len(order):
                self._counted += 1
                self.counter_of.setdefault(order[self._counted - 1], self._counted)
            counter = self.counter_of.get(message_hash)
        return counter

    def _object_time_ms(self, server, message_hash):
        obj = self.generator.objects.get(message_hash)
        if obj is None:
            return self.mesh.now
        # A recovered object can rewrite stamp_ms (first filing and _apply_stamp), so the stamp is
        # part of the key: a lower stamp must not read a stale time back.
        key = (server.index, message_hash, obj.stamp_ms)
        fact = self.row_facts.get(key)
        if fact is not None and fact[0] is not None:
            return fact[0]
        if self.object_time == "stamped" and obj.stamp_ms is not None:
            base = float(obj.stamp_ms)
        else:
            base = float(obj.rx_time + server.clock_offset_ms)
        value = base + self._age_noise_ms(server, message_hash)
        if fact is None:
            fact = [None, None, None]
            self.row_facts[key] = fact
        fact[0] = value
        return value

    def _quantum_window_bounds(self, window_ms, margin_ms, shift=0):
        """SfppExchange.cpp's windowAges: the cut on the last 300 s boundary, shifted by quanta.

        `shift` -1 anchors to the previous quantum and +1 to the next, for an advert that
        crossed a boundary. An age window is at or below its margin when the interval is too small
        to matter, and then the relative bounds are used (margin 0).
        """
        now = self.mesh.now
        if window_ms <= margin_ms:
            return now - window_ms, now
        base = (
            (now // WINDOW_QUANTUM_MS) * WINDOW_QUANTUM_MS
            + shift * WINDOW_QUANTUM_MS
        )
        return base - window_ms + margin_ms, min(now, base - margin_ms)

    def _window_bounds(self):
        if not self.window_ms:
            return None
        if self.mvp:
            return self._quantum_window_bounds(
                self.window_ms, self.window_margin_ms
            )
        now = self.mesh.now
        return now - self.window_ms, now - self.window_margin_ms

    def _match_quantum_advert(self, server, payload, capacity):
        """Try the own, peer and shared windows one quantum either side, as SfppExchange does.

        A count and checksum that agree at any candidate and shift means the peer's set is ours;
        the matched candidate's far edge is then the one a quarantined settle uses. Otherwise the
        candidate and shift whose count is nearest the advert's is the one to decode.
        """
        own_window = float(self.window_ms or 0.0)
        peer_window = float(payload.get("window_ms") or own_window)
        candidates = []
        for window in (
            own_window,
            peer_window,
            min(own_window, peer_window) if own_window and peer_window else 0.0,
        ):
            if window and (window, self.window_margin_ms) not in candidates:
                candidates.append((window, self.window_margin_ms))
        decode_gap = None
        decode_shift = 0
        for shift in (0, -1, 1):
            for window, margin in candidates:
                bounds = self._quantum_window_bounds(window, margin, shift)
                local = self._range_summary(
                    server,
                    bounds[0],
                    bounds[1],
                    capacity,
                    include_settled=self.mvp,
                )
                if (
                    local.count == int(payload["count"])
                    and local.checksum == payload["checksum"]
                ):
                    return (
                        bounds[0],
                        bounds[1],
                        local,
                        True,
                        shift,
                        window,
                    )
                if window == peer_window:
                    # SfppExchange.cpp:235-240 tracks decodeShift on the peer window only.
                    gap = abs(local.count - int(payload["count"]))
                    if decode_gap is None or gap < decode_gap:
                        decode_gap = gap
                        decode_shift = shift
        if peer_window <= own_window:
            bounds = self._quantum_window_bounds(
                peer_window, self.window_margin_ms, decode_shift
            )
            local = self._range_summary(
                server,
                bounds[0],
                bounds[1],
                capacity,
                include_settled=self.mvp,
            )
            return (
                bounds[0],
                bounds[1],
                local,
                False,
                decode_shift,
                peer_window,
            )
        # The peer's window reaches past ours: the sketch cannot be decoded, so list the shared set.
        return None, None, None, False, decode_shift, peer_window

    def _window_bucket_digests(self, server):
        bounds = self._window_bounds()
        if bounds is None:
            return {}
        start, end = bounds
        out = {}
        for bucket in server.buckets():
            members = [
                h
                for h in server.members(bucket)
                if start <= self._object_time_ms(server, h) <= end
            ]
            if not members:
                continue
            checksum = 0
            for h in members:
                checksum ^= self._checksum(h)
            out[bucket] = (len(members), checksum)
        return out

    def _window_summary(self, server):
        digests = self._window_bucket_digests(server)
        if not digests:
            return 0, 0
        return sum(value[0] for value in digests.values()), _xor(
            value[1] for value in digests.values()
        )

    def _range_bounds(self, node):
        now = self.mesh.now
        server = self.servers.get(node)
        span = self.window_ms or 24 * 3600_000.0
        if self.wage and server is not None and getattr(server, "window_ms", 0):
            span = server.window_ms
        retention = float(getattr(server, "retention_ms", 0.0) or 0.0)
        if retention > 0:
            span = min(span, retention)
        last = self.range_absence_stamp.get(node)
        t0 = now - span if last is None else last - 300_000.0
        return max(t0, now - span), now

    def _signing_policy(self, server):
        return self.mesh.nodes[server.index].signature_policy

    def _strict(self, server):
        return self._signing_policy(server) == M.SIGNATURE_POLICY_STRICT

    def _own_signature_overhead(self, server):
        """SketchWire's declaration: a Strict archive is signed-only, everyone else accepts 0."""
        return SIGNATURE_OVERHEAD_XEDDSA if self._strict(server) else 0

    def _live_auth_class(self, packet):
        """The class of a live capture, from the router's own evidence at receive."""
        if getattr(packet, "aead_channel", False):
            return "aead"
        if getattr(packet, "xeddsa_signed", False):
            return "verified"
        if M.signed_data_fits(packet.length):
            return "unsigned"
        return "too_long"

    def _recovered_auth_class(self, obj):
        """The receiver's own decrypt and signature check of a recovered original.

        The sending archive's claim is never read: the ground truth here is the original's own
        signature evidence.
        """
        return getattr(obj, "auth_class", "unsigned")

    def _auth_state_for(self, server, auth_class):
        if not self.mvp:
            return "active"
        if self._strict(server) and auth_class not in ("verified", "aead"):
            return "held" if self.hold_unattested else "hole"
        return "active"

    def _note_auth(self, server, message_hash, auth_class, state):
        if not self.mvp:
            return
        server.auth_class[message_hash] = auth_class
        server.auth_state[message_hash] = state
        field = {
            "verified": "auth_verified",
            "aead": "auth_aead",
            "unsigned": "auth_unsigned",
            "too_long": "auth_too_long",
            "unverifiable": "auth_unverifiable",
        }.get(auth_class, "auth_unverifiable")
        setattr(self.counters, field, getattr(self.counters, field) + 1)
        if state == "held":
            self.counters.held_undispensable += 1
        elif state == "hole":
            self.counters.verified_hole += 1

    def _peer_signature_overhead(self, server, peer):
        """A peer that declared 0 can be served a held row; anything else, including silence, 66."""
        value = server.peer_signature_overhead.get(peer)
        return SIGNATURE_OVERHEAD_XEDDSA if value is None else int(value)

    def _may_serve_row(self, server, message_hash, peer):
        if not self.mvp:
            return True
        state = server.auth_state.get(message_hash, "active")
        if state == "hole":
            return False
        if state == "held" and self._strict(server):
            if self._peer_signature_overhead(server, peer) != 0:
                self.counters.serve_withheld += 1
                return False
        return True

    def _row_age_margin_ms(self, server, message_hash):
        """The firmware's far-edge inset: the global margin plus this row's own stored margin.

        windowAges already subtracts the global margin from the far edge, and rowWithinWindow
        subtracts rowAge's margin (global + the row's) once more, so the far edge is inset twice.
        """
        obj = self.generator.objects.get(message_hash)
        key = (
            server.index,
            message_hash,
            getattr(obj, "stamp_ms", None),
            getattr(obj, "age_margin_ms", 0),
        )
        fact = self.row_facts.get(key)
        if fact is not None and fact[1] is not None:
            return fact[1]
        extra = float(getattr(obj, "age_margin_ms", 0) or 0)
        value = self.window_margin_ms + extra
        if fact is None:
            fact = [None, None, None]
            self.row_facts[key] = fact
        fact[1] = value
        return value

    def _row_has_reference(self, server, message_hash):
        healed = server.row_reference.get(message_hash)
        if healed is not None:
            return bool(healed)
        obj = self.generator.objects.get(message_hash)
        return bool(getattr(obj, "has_reference", True))

    def _row_in_window(self, server, message_hash, t0, t1):
        """rowWithinWindow at this server: a per-row margin at the far edge, no dateless rows.

        The preset applies the firmware's widened margin; without it the window stays the
        relative bounds the earlier arms were measured with.
        """
        stamp = self._object_time_ms(server, message_hash)
        if not (t0 <= stamp <= t1):
            return False
        if not self.mvp:
            return True
        if not self._row_has_reference(server, message_hash):
            return False
        return stamp >= t0 + self._row_age_margin_ms(server, message_hash)

    def _settled_row_in_window(self, row, t0, t1):
        """A settled row joins the summary while its own reason's edge still covers it.

        A quarantined hole is young when it settles, so only the window's far edge drops it.
        An evicted row is an ordinary row and obeys the margin; a row with no reference stops
        matching at once because no comparison can date it.
        """
        stamp = float(row["stamp_ms"])
        if row.get("reason", "quarantined") == "quarantined":
            return stamp >= t0
        if not row.get("has_reference", True):
            return False
        margin = self.window_margin_ms + float(row.get("age_margin_ms", 0) or 0)
        return t0 + margin <= stamp <= t1

    def _range_members(self, server, t0, t1):
        members = {
            h
            for h in server.held
            if self._row_in_window(server, h, t0, t1)
        }
        if self.wage_tomb:
            for h in server.tombstones:
                if t0 <= self._object_time_ms(server, h) <= t1:
                    members.add(h)
        return members

    def _bump_summary(self, server):
        """A held row or its reference flag changed: cached window summaries are now stale."""
        server.summary_version = getattr(server, "summary_version", 0) + 1
        self.summary_cache_invalidations += 1

    def _range_summary(self, server, t0, t1, capacity, include_settled=False):
        from .sketchindex import BucketSummary

        if not include_settled:
            key = (
                server.index,
                t0,
                t1,
                capacity,
                getattr(server, "summary_version", 0),
            )
            cached = self.summary_cache.get(key)
            if cached is not None:
                self.summary_cache_hits += 1
                return cached.copy()
            self.summary_cache_misses += 1
        summary = BucketSummary(capacity)
        for message_hash in self._range_members(server, t0, t1):
            summary.add(self._sid(message_hash), self._checksum(message_hash))
        if include_settled:
            # A quarantined hole settles as matched. Only its own far edge can drop it.
            for row in getattr(server, "settled_quarantined", ()):
                if self._settled_row_in_window(row, t0, t1):
                    summary.add(row["sid"], row["checksum"])
        else:
            if len(self.summary_cache) > 4096:
                self.summary_cache.clear()
            self.summary_cache[key] = summary.copy()
        return summary

    def _range_tip(self, server, t0, t1):
        stamps = [
            self._object_time_ms(server, h)
            for h in self._range_members(server, t0, t1)
        ]
        return int(max(stamps) // 1000.0) if stamps else 0

    def start_hybrid_holdoff(self):
        if not self.holdoff_adverts or not self.passive_archives:
            return
        interval_ms = self.opts.advert_interval_s * 1000.0
        when = self.mesh.now + self.holdoff_adverts * interval_ms
        for index in list(self.passive_archives):
            self.mesh.at(
                when,
                lambda i=index: self.passive_archives_released.add(i),
            )

    def start_enum_catchup(self, node):
        """A returning archive asks every online peer for a listing of each bucket.

        Only the second-absence scenario calls this: it is the enum arm's equivalent of the range
        arm's return probe, so a repair that arrives after the change advert has already gone out
        is still exercised.
        """
        if self.arm not in ("enum", "detector"):
            return
        server = self.servers.get(node)
        if server is None:
            return
        for peer in sorted(self.servers):
            if peer == node or peer in self.absent_servers:
                continue
            for bucket in sorted(self.servers[peer].buckets()):
                self._start_enum_pull(server, peer, bucket)

    def start_range_catchup(self, node):
        if self.range_arm == "off" or node not in self.servers:
            return
        if node in self.passive_bystanders:
            self.record_bystander_return(node)
            return
        t0, t1 = self._range_bounds(node)
        probes = [
            i
            for i in sorted(self.servers)
            if i != node and i not in self.absent_servers
        ]
        probes.sort(key=lambda i: (-self.servers[i].tip, i))
        state = {
            "node": node,
            "t0": t0,
            "t1": t1,
            "probes": probes,
            "probe_idx": 0,
            "outstanding": None,
            "queue": [],
            "target": None,
            "retried": False,
            "probe_c": 32 if self.range_capacity == "32" else 4,
        }
        self.range_state[node] = state
        self._range_probe_next(state)

    def _range_probe_next(self, state):
        if state["probe_idx"] >= len(state["probes"]):
            self._range_finish(state)
            return
        target = state["probes"][state["probe_idx"]]
        state["probe_idx"] += 1
        state["retried"] = False
        self._range_send_or_retry(
            state,
            target,
            state["t0"],
            state["t1"],
            state.get("probe_c", 4),
            0,
        )

    def _range_capacity(self, state, count_peer):
        if self.range_capacity == "32":
            return 32
        own = self._range_summary(
            self.servers[state["node"]], state["t0"], state["t1"], 48
        ).count
        return max(8, min(48, math.ceil(1.5 * abs(count_peer - own))))

    def _range_send(self, state, target, t0, t1, capacity, depth, polite=False):
        from .sketchindex import BucketSummary

        requester = self.servers[state["node"]]
        summary = self._range_summary(requester, t0, t1, capacity)
        self.range_seq += 1
        range_id = self.range_seq
        length = 36 + 4 * capacity
        payload = {
            "src": state["node"],
            "dst": target,
            "requester": state["node"],
            "range_id": range_id,
            "t0": int(t0 // 1000.0),
            "t1": int(t1 // 1000.0),
            "c": capacity,
            "depth": depth,
            "count": summary.count,
            "checksum": summary.checksum,
            "sketch": summary,
        }
        if state.get("serve_direct"):
            payload["serve_direct"] = True
            payload["request_id"] = state.get("request_id")
            self.counters.request_adverts += 1
        if not self._sr_send(
            state["node"],
            "sr:range_request",
            payload,
            length,
            dst=target,
            **self._gate_kw(polite=polite),
        ):
            return False
        if self.window_exchange != "global":
            # Every send refreshes the idle deadline, as the firmware's exchange clock does.
            self.window_exchange_deadline[state["node"]] = (
                self.mesh.now + self.window_exchange_idle_ms
            )
        self.counters.range_requests += 1
        self.range_largest_c = max(self.range_largest_c, capacity)
        self.range_depth_max = max(self.range_depth_max, depth)
        state["outstanding"] = {
            "range_id": range_id,
            "target": target,
            "t0": t0,
            "t1": t1,
            "c": capacity,
            "depth": depth,
            "probe": depth == 0 and not state["retried"] and state["probe_idx"] <= len(state["probes"]),
        }
        return True

    def _recv_request_advert(self, server, payload):
        """Decode the requester's interval sketch and serve the IDs it lacks directly."""
        if payload.get("dst") != server.index:
            return
        if int(payload.get("content_class", self.content_class)) != self.content_class:
            return
        t0 = float(payload.get("t0", 0)) * 1000.0
        t1 = float(payload.get("t1", 0)) * 1000.0
        capacity = int(payload.get("c", 4))
        peer_summary = payload.get("sketch")
        summary = self._range_summary(server, t0, t1, capacity)
        difference = None
        if peer_summary is not None and not getattr(peer_summary, "collisions", 0):
            difference = (
                summary.difference(peer_summary.sketch())
                if summary.count
                else peer_summary.sketch().decode()
            )
        if difference is None or len(difference) > capacity or capacity > 48:
            self.counters.request_advert_fallbacks += 1
            return
        index = {self._sid(h): h for h in self._range_members(server, t0, t1)}
        hashes = [index[sid] for sid in difference if sid in index]
        if not hashes:
            self.counters.request_advert_fallbacks += 1
            return
        self.counters.request_advert_serves += 1
        self.counters.request_advert_frames += len(hashes)
        for x, message_hash in enumerate(hashes):
            self._send_object(
                server,
                payload["src"],
                message_hash,
                request_id=payload.get("request_id"),
                reply_index=x,
                reply_total=len(hashes),
            )

    def _recv_range_request(self, server, payload):
        t0 = float(payload.get("t0", 0)) * 1000.0
        t1 = float(payload.get("t1", 0)) * 1000.0
        capacity = int(payload.get("c", 4))
        summary = self._range_summary(server, t0, t1, capacity)
        if payload.get("serve_direct") and self.mvp:
            # Request advert: the requester sent its own interval sketch; decode the gap here and
            # serve the objects directly. A gap it cannot carry falls back to the normal listing
            # reply below, which is today's two-step path.
            peer_summary = payload.get("sketch")
            difference = None
            if peer_summary is not None and not getattr(peer_summary, "collisions", 0):
                difference = (
                    peer_summary.sketch().decode()
                    if summary.count == 0
                    else summary.difference(peer_summary.sketch())
                )
            if difference is not None and len(difference) <= capacity <= 48:
                index = {
                    self._sid(h): h for h in self._range_members(server, t0, t1)
                }
                hashes = [index[sid] for sid in difference if sid in index]
                if hashes:
                    self.counters.request_advert_serves += 1
                    self.counters.request_advert_frames += len(hashes)
                    for x, message_hash in enumerate(hashes):
                        self._send_object(
                            server,
                            payload["src"],
                            message_hash,
                            request_id=payload.get("request_id"),
                            reply_index=x,
                            reply_total=len(hashes),
                        )
                    return
            self.counters.request_advert_fallbacks += 1
        length = 40 + 4 * capacity
        self.counters.range_replies += 1
        broadcast = self.range_arm == "A"
        reply = {
            "src": server.index,
            "dst": None if broadcast else payload["src"],
            "requester": payload.get("requester", payload["src"]),
            "range_id": payload.get("range_id"),
            "t0": payload.get("t0"),
            "t1": payload.get("t1"),
            "c": capacity,
            "count": summary.count,
            "checksum": summary.checksum,
            "sketch": summary,
            "tip": self._range_tip(server, t0, t1),
        }
        self._sr_send(
            server.index,
            "sr:range_reply",
            reply,
            length,
            dst=None if broadcast else payload["src"],
        )

    def _recv_range_reply(self, server, payload):
        if self.hole_ledger:
            self._ledger_extend(server.index, payload.get("src"))
        requester = payload.get("requester")
        state = self.range_state.get(requester) if requester is not None else None
        if state is None or state["node"] != server.index:
            if (
                self.hole_ledger
                and state is None
                and payload.get("dst") is None
                and requester != server.index
            ):
                # A broadcast listing is overheard; its holes wait one progress deadline.
                self._ledger_overheard_listing(server, payload)
            return
        outstanding = state["outstanding"]
        if outstanding is None or outstanding["range_id"] != payload.get("range_id"):
            return
        state["outstanding"] = None
        target = outstanding["target"]
        peer_summary = payload.get("sketch")
        peer_count = int(payload.get("count", 0))
        own_summary = self._range_summary(
            self.servers[state["node"]],
            outstanding["t0"],
            outstanding["t1"],
            outstanding["c"],
            include_settled=self.mvp,
        )
        outstanding["remote_count"] = peer_count
        if outstanding["probe"] and peer_count <= own_summary.count:
            self._range_probe_next(state)
            return
        if peer_summary is None:
            self._range_fail(state, outstanding, "over_capacity")
            return
        if getattr(peer_summary, "collisions", 0):
            self._range_fail(state, outstanding, "collision")
            return
        difference = (
            peer_summary.sketch().decode()
            if own_summary.count == 0
            else own_summary.difference(peer_summary.sketch())
        )
        if difference is None:
            self._range_fail(state, outstanding, "over_capacity")
            return
        if len(difference) != abs(peer_count - own_summary.count):
            self._range_fail(state, outstanding, "checksum")
            return
        state["target"] = target
        self.range_targets.append(target)
        if self.hole_ledger and requester in self.hole_ledgers:
            ledger = self.hole_ledgers[requester]
            entry = self.ledger_inflight.get((requester, 0))
            if entry is not None:
                record = self.ledger_pulls.get(entry.get("pull"))
                if record is not None:
                    record["rx"] = True
                self._ledger_pull_deliver(requester, 0, target)
            ledger.filled(self.root_hash, 0)
            self.ledger_inflight.pop((requester, 0), None)
            self._ledger_note_difference(
                self.servers[requester],
                target,
                difference,
                outstanding["t0"],
                outstanding["t1"],
            )
        else:
            self._range_request_items(state, target, difference)
        self._range_continue(state)

    def next_text_length(self):
        """One text length from the replay corpus, or the historical 60-byte injection."""
        if not self.text_lengths:
            return 60
        return self.text_length_rng.choice(self.text_lengths)

    def _id_chunks(self, ids):
        cap = self.frame_ids_per_request
        if not cap:
            return [list(ids)]
        values = list(ids)
        return [values[start : start + cap] for start in range(0, len(values), cap)]

    def _detection_request(self, observer, target, sids):
        """Output only: the first time an archive asks another for an object it did not hold."""
        if not self.track_detection:
            return
        target_server = self.servers.get(target)
        bounds = self._window_bounds()
        if target_server is None or bounds is None:
            return
        t0, t1 = bounds
        index = {
            self._sid(h): h for h in self._range_members(target_server, t0, t1)
        }
        now = self.mesh.now
        for sid in sids:
            message_hash = index.get(sid)
            if message_hash is None:
                continue
            held = self.detection["held"].get(message_hash)
            if held is None or held[1] == observer:
                continue
            self.detection["requested"].setdefault(
                message_hash, (now, observer)
            )

    def _send_item_request(
        self,
        server,
        peer,
        bucket,
        ids,
        salt=None,
        extra=None,
        count=True,
        polite=False,
        request_id=None,
    ):
        """Put one or more ITEM_REQUEST frames on the air, at most the lever's IDs each.

        With no fixed lever this is the historical single frame, so every existing arm keeps its
        wire sizes and counters exactly.
        """
        chunks = self._id_chunks(ids)
        sent_chunks = []
        for chunk in chunks:
            self._detection_request(server.index, peer, chunk)
            length = SR_ENVELOPE + 4 * len(chunk) + (2 if salt else 0)
            payload = {
                "src": server.index,
                "dst": peer,
                "bucket": bucket,
                "ids": chunk,
            }
            if request_id is not None and self.reply_seq:
                payload["request_id"] = int(request_id)
                length += 2
            if salt:
                payload["salt"] = salt
            if extra:
                payload.update(extra)
            if not self._sr_send(
                server.index,
                "sr:item_request",
                payload,
                length,
                dst=peer,
                **self._gate_kw(polite=polite),
            ):
                self._gate_retry(
                    lambda s=server, p=peer, b=bucket, i=list(chunk): (
                        self._send_item_request(
                            s,
                            p,
                            b,
                            i,
                            salt=salt,
                            extra=extra,
                            count=count,
                            polite=polite,
                        )
                    ),
                    server,
                )
                continue
            sent_chunks.append(chunk)
            if count:
                self.counters.item_requests += 1
                self.counters.item_request_bytes += length
        return sent_chunks

    def _item_hashes_to_request(self, server, hashes):
        now = self.mesh.now
        if self.item_dedupe:
            for h, expiry in list(server.item_request_inflight.items()):
                if expiry <= now:
                    server.item_request_inflight.pop(h, None)
        out = []
        for h in hashes:
            if self.wage:
                age = now - self._object_time_ms(server, h)
                if age > server.window_ms:
                    self.counters.requests_past_own_window += 1
                    continue
                if self.wage_tomb and h in server.tombstones:
                    self.counters.tomb_suppressed_requests += 1
                    continue
            if not self.item_dedupe:
                out.append(h)
                continue
            if h in server.held:
                continue
            if h in server.item_request_inflight:
                self.counters.duplicate_item_requests += 1
                continue
            out.append(h)
        return out

    def _mark_item_requested(self, server, hashes):
        if self.item_dedupe:
            expiry = self.mesh.now + 120_000.0
            for h in hashes:
                server.item_request_inflight[h] = expiry

    def _range_request_items(self, state, target, difference, polite=False):
        if not difference:
            return
        server = self.servers[target]
        requester = self.servers[state["node"]]
        by_bucket = {}
        index = {self._sid(h): h for h in self._range_members(server, state["t0"], state["t1"])}
        wanted = []
        for sid in difference:
            message_hash = index.get(sid)
            if message_hash is None:
                continue
            wanted.append(message_hash)
        wanted = self._item_hashes_to_request(requester, wanted)
        self._mark_item_requested(requester, wanted)
        for message_hash in wanted:
            bucket = server.bucket.get(message_hash)
            if bucket is None:
                continue
            by_bucket.setdefault(bucket, []).append(self._sid(message_hash))
        for bucket, ids in by_bucket.items():
            request_extra = {}
            if self.wage:
                request_extra["t0"] = int(state["t0"] // 1000.0)
                request_extra["t1"] = int(state["t1"] // 1000.0)
            self._send_item_request(
                requester,
                target,
                bucket,
                ids,
                extra=request_extra,
                polite=polite,
            )

    def _range_fail(self, state, outstanding, mode):
        if mode == "over_capacity":
            self.counters.range_decode_over_capacity += 1
        elif mode == "collision":
            self.counters.range_decode_collision += 1
        else:
            self.counters.range_decode_checksum += 1
        if mode != "over_capacity":
            # A sketch too small for the difference is a split/fallback event, not packet loss;
            # only a reply that arrived corrupt or collided is a loss signal.
            self._shrink_failure(self.servers.get(state.get("node")), decode=True)
        target = outstanding["target"]
        if (
            self.hole_ledger
            and mode == "checksum"
            and outstanding.get("probe")
        ):
            # A collision probe that leaves the checksum different quarantines the listing hole.
            ledger = self.hole_ledgers.get(state["node"])
            if ledger is not None:
                hole = ledger.find(self.root_hash, 0)
                if hole is None:
                    ledger.note_hole(
                        self.root_hash, 0, target, 0, self.mesh.now
                    )
                ledger.strike(self.root_hash, 0, target, self.mesh.now)
        if not state["retried"]:
            state["retried"] = True
            capacity = self._range_capacity(
                state, outstanding.get("remote_count", 8)
            )
            self._range_send_or_retry(
                state,
                target,
                outstanding["t0"],
                outstanding["t1"],
                capacity,
                outstanding["depth"],
            )
            return
        depth = outstanding["depth"] + 1
        if depth <= 4:
            mid = (outstanding["t0"] + outstanding["t1"]) / 2.0
            self.counters.range_splits += 1
            self.range_depth_max = max(self.range_depth_max, depth)
            state["queue"].append((outstanding["t0"], mid, outstanding["c"], depth))
            state["queue"].append((mid + 1, outstanding["t1"], outstanding["c"], depth))
            self._range_continue(state)
            return
        self._range_fallback(state, target, outstanding["t0"], outstanding["t1"])

    def _range_continue(self, state):
        if state["outstanding"] is not None:
            return
        if state["queue"]:
            t0, t1, capacity, depth = state["queue"].pop(0)
            target = state["target"] or state["probes"][0]
            self._range_send_or_retry(state, target, t0, t1, capacity, depth)
            return
        self._range_finish(state)

    def _range_fallback(self, state, target, t0, t1):
        self.counters.range_fallbacks += 1
        server = self.servers[target]
        buckets = {
            server.bucket.get(h)
            for h in self._range_members(server, t0, t1)
            if server.bucket.get(h) is not None
        }
        for bucket in buckets:
            self._start_enum_pull(self.servers[state["node"]], target, bucket)

    def _range_finish(self, state):
        target = state["target"]
        if target is not None:
            # The target answered with a range we decoded and requested items from; the
            # exchange did not end on a partial/behind first archive.
            missing = 0
        else:
            requester = self.servers[state["node"]]
            union = set()
            for other in self.servers.values():
                if other.index == state["node"] or other.index in self.absent_servers:
                    continue
                union |= self._range_members(other, state["t0"], state["t1"])
            missing = len(union - set(requester.held))
        self.range_partial_first_values.append(missing)
        self.range_state.pop(state["node"], None)
        if self.window_exchange != "global":
            self.window_exchange_deadline.pop(state["node"], None)
            self.window_exchange_trigger.pop(state["node"], None)
        else:
            for key in list(self.whole_window_pending):
                self.whole_window_pending.discard(key)

    def record_bystander_return(self, node):
        server = self.servers[node]
        now = self.mesh.now
        span = self.window_ms or 24 * 3600_000.0
        union = set()
        for other in self.servers.values():
            if other.index == node or other.index in self.absent_servers:
                continue
            union |= self._range_members(other, now - span, now)
        self.bystander_missing[node] = union - set(server.held)

    def bystander_result(self):
        out = {}
        for node, missing in self.bystander_missing.items():
            server = self.servers.get(node)
            if server is None:
                continue
            recovered = len(missing & set(server.held))
            out[str(node)] = round(recovered / len(missing), 4) if missing else None
        return out

    def _assign(self, server, message_hash):
        """Give this object a counter and a bucket from this server's point of view.

        Returns (counter, bucket, sealed_bucket_or_None).
        """
        mode = self.opts.bucket_mode
        if mode == "global":
            counter = self._global_counter(message_hash)
            if counter is None:
                return None, None, None
            bucket = bucket_of(counter)
            # Sealing follows the shared counter: an object past the boundary closes the one below.
            return counter, bucket, bucket - 1 if bucket > 0 else None

        if mode == "local":
            # D18 option 1: a per-server arrival counter, so both the bucket and the moment it
            # fills are local. Same-index buckets are compared directly.
            server.next_counter += 1
            counter = server.next_counter
            bucket = bucket_of(counter)
            sealed = bucket - 1 if bucket > 0 else None
            return counter, bucket, sealed

        if mode == "content":
            # D18 option 2: the bucket is a prefix of the object's own hash, so every archive
            # derives the same bucket without a counter authority.
            server.next_counter += 1
            return server.next_counter, content_bucket(message_hash), None

        if mode == "window":
            # No boundaries at all. The counter still numbers arrival order so the window knows what
            # "most recent" means, and an advert is due every time the window has fully turned over.
            server.next_counter += 1
            due = server.next_counter % max(1, self.opts.window_size) == 0
            return server.next_counter, 0, 0 if due else None

        # Quantise the receive clock: any window wider than the spread between two servers
        # agrees except at a boundary, which is a bounded disagreement.
        window = self.opts.time_bucket_s * 1000.0
        when = self._object_time_ms(server, message_hash)
        bucket = int(when // window)
        server.next_counter += 1
        return server.next_counter, bucket, bucket - 1 if bucket > 0 else None

    def _note_held(self, node_index, message_hash, path, when=None):
        """Record the first time a node held a text and by which path. Output only."""
        rows = self.first_held.get(node_index)
        if rows is None:
            rows = self.first_held[node_index] = {}
        if message_hash not in rows:
            rows[message_hash] = (self.mesh.now if when is None else when, path)
            if self.track_detection and node_index in self.servers:
                self.detection["held"].setdefault(
                    message_hash,
                    (self.mesh.now if when is None else when, node_index),
                )
            tx = getattr(self.mesh, "current_tx", None)
            if tx is not None and path in ("requested", "overheard"):
                record = self.sr_transmissions.get(tx.uid)
                if record is not None:
                    record["new"].append((node_index, message_hash, path))

    def _note_replay_origination(self, node, packet):
        """Seed the three-state for a packet before any reception, so an unheard packet is a miss.

        Only replay runs have a mask; the generator's own traffic keeps the old hearing-only
        report. The send time, not the first reception time, is the time the capture mask is
        evaluated at.
        """
        if self.observer_mask is None or packet.destination != M.BROADCAST:
            return
        kind = packet.kind or str(packet.portnum)
        if (
            getattr(self, "payload_free_texts", "ignore") == "ignore"
            and getattr(packet, "payload", None) is None
            and kind == "text"
        ):
            return
        heard = self.observer_by_class.setdefault(kind, {})
        heard.setdefault(
            packet.id,
            {
                "nodes": 0,
                "hops": [],
                "snr": [],
                "observers": set(),
                "hearings": [],
                "direct": set(),
                "sender": packet.origin,
                "proxy": bool(getattr(packet, "proxy", False)),
                "tail": bool(getattr(packet, "tail", False)),
                "synthetic": bool(getattr(packet, "synthetic", False)),
                "origin_class": _packet_origin_class(packet, getattr(self, "mesh", None)),
                "source_ref": getattr(packet, "source_ref", None),
                "replay_row": getattr(packet, "replay_row", None),
                "sim_t": self.mesh.now,
                "at_hop": {},
            },
        )

    def _on_originate(self, node, packet):
        """A server's own text is archived at the origin, which no reception can reach.

        It is not a reception: the delivery and bystander counters are untouched.
        """
        kind = packet.kind or str(packet.portnum)
        if (
            getattr(self, "payload_free_texts", "ignore") != "legacy"
            and getattr(packet, "payload", None) is None
            and kind == "text"
            and getattr(packet, "replay_row", None) is not None
            and (self.payload_free_texts == "ignore" or self.mesh.now >= self.warmup_ms)
        ):
            self.payload_free_text_offered += 1
        origin_class = self._origin_class_of(packet)
        source = getattr(packet, "source_ref", None)
        warmup = bool(self.warmup_ms and self.mesh.now < self.warmup_ms)
        if warmup:
            if getattr(self.mesh, "transactions", None) is not None and packet.portnum == M.ROUTING_PORTNUM:
                self.generator.warmup_ids.add(packet.id)
            _origin_add(self._oa_warmup, origin_class, kind, source)
        else:
            _origin_add(self._oa_offered, origin_class, kind, source)
            if getattr(packet, "replay_row", None) is not None:
                _origin_add(self._oa_replay_offered, origin_class, kind, source)
                self._note_replay_composed(packet, kind, origin_class, source)
            else:
                _origin_add(self._oa_generated_offered, origin_class, kind, source)
            self._oa_offered_packets[packet.id] = True
        if getattr(packet, "invisible", False) or origin_class == "hidden":
            return
        self._note_replay_origination(node, packet)
        self.originated_hop_start[packet.hop_start] = (
            self.originated_hop_start.get(packet.hop_start, 0) + 1
        )
        kind = packet.kind or ""
        role = self.mesh.nodes[node].role
        by_role = self.originated_hop_start_by_kind.setdefault(kind, {}).setdefault(role, {})
        by_role[packet.hop_start] = by_role.get(packet.hop_start, 0) + 1
        proxy = self.class_campaigns.get(packet.kind)
        if proxy is not None:
            proxy._on_originate(node, packet)
            return
        if packet.kind not in self.archived_kinds or packet.payload is None:
            return
        self._note_collision(packet.payload)
        server = self.servers.get(node)
        if server is not None:
            self._archive_text(server, packet.payload, path="own", packet=packet)

    def _on_text(self, node, packet):
        message_hash = getattr(packet, "payload", None)
        if (getattr(self.generator, "corrected_counts", False)
                or getattr(self.generator, "replay_text_identity", False)):
            if packet.invisible or packet.id in self.generator.warmup_ids:
                if message_hash is not None and not packet.invisible and node.index in self.servers:
                    self._archive_text(self.servers[node.index], message_hash, packet=packet)
                return
        if (
            getattr(self, "payload_free_texts", "ignore") != "legacy"
            and message_hash is None
            and packet.kind == "text"
        ):
            self.payload_free_text_deliveries += 1
            return
        obj = self.generator.objects.get(message_hash)
        is_text = obj is None or obj.kind == "text"
        self._note_collision(message_hash)
        if is_text:
            self.heard_text[node.index].add(message_hash)
            self.live_text[node.index].add(message_hash)
            self._note_client_held(node.index, message_hash)
        if node.index not in self.servers:
            self._note_held(node.index, message_hash, "live")
        watch = self.observers.get(node.index)
        if watch is not None and is_text:
            watch["direct"].add(message_hash)
        server = self.servers.get(node.index)
        if server is not None:
            self._archive_text(server, message_hash, packet=packet)

    def _archive_text(self, server, message_hash, path="live", packet=None):
        obj = self.generator.objects.get(message_hash)
        # The chain and the leader scratch are text paths. A second class enters the same store,
        # set and enumeration path text uses; only these two text-only branches skip it. A text
        # packet no object was made for is still text, as it was before this class axis existed.
        if obj is None or obj.kind == "text":
            if (
                not self.leaderless
                and self.arm in ("enum", "sketch", "detector")
                and server.index != self.authority
            ):
                # A follower hears live text into scratch; only the authority's counters are chain
                # counters, and enumeration is the only repair path (G2).
                server.scratch.add(message_hash)
                return
            if self.chain is not None:
                cs = self.chain.servers[server.index]
                self.chain.on_text(cs, message_hash)
                server.held = cs.held
                self._bump_summary(server)
                return
        obj = self.generator.objects[message_hash]
        if self.object_time == "stamped" and obj.stamp_ms is None:
            obj.stamp_ms = int(self.mesh.now)
        counter, bucket, sealed = self._assign(server, message_hash)
        if counter is None:
            return
        if server.store.insert(obj, counter):
            server.held[message_hash] = counter
            server.bucket[message_hash] = bucket
            server.insert_order.append(message_hash)
            self._bump_summary(server)
            self._note_held(server.index, message_hash, path)
            server.write_count += 1
            auth_class = (
                self._live_auth_class(packet)
                if packet is not None
                else self._recovered_auth_class(self.generator.objects[message_hash])
            )
            self._note_auth(
                server,
                message_hash,
                auth_class,
                self._auth_state_for(server, auth_class),
            )
            if message_hash in server.evicted_ids:
                self.counters.resurrections += 1
                server.evicted_ids.discard(message_hash)
            server.item_request_inflight.pop(message_hash, None)
            server.note_direct(message_hash, self.mesh.now, bucket)
            self._mark_bucket_changed(server, bucket)
            self._trim_server(server)
            if sealed is not None and self.opts.trigger in (
                "bucket",
                "bucket+interval",
            ):
                if self.opts.bucket_mode == "window":
                    # A window has no boundary to seal once; it turns over repeatedly, so this
                    # schedules a fresh advert each time rather than deduplicating on bucket index.
                    jitter = self.rng.uniform(0, self.opts.advert_jitter_s * 1000.0)
                    self.mesh.at(
                        self.mesh.now + jitter,
                        lambda s=server: self._advertise_window(s),
                    )
                else:
                    self._maybe_advertise_on_close(server, sealed)

    def _mark_bucket_changed(self, server, bucket):
        if bucket is None:
            return
        server.sid_cache.clear()
        server.bucket_generation[bucket] = server.bucket_generation.get(bucket, 0) + 1
        server.tip = max(server.tip, bucket)
        self._schedule_change_advert(server, bucket)

    def _schedule_change_advert(self, server, bucket):
        """D18 pacing: queue each changed bucket, floored at half an EnumInterval per send."""
        if self.advert_arm == "W":
            return
        if not getattr(self.opts, "change_adverts", False):
            return
        if bucket not in server.pending_change_buckets:
            server.pending_change_buckets.append(bucket)
        if server.change_event_at >= self.mesh.now:
            return
        floor_ms = self.opts.advert_interval_s * 500.0
        when = max(self.mesh.now, server.change_advert_at + floor_ms)
        server.change_event_at = when
        self.mesh.at(when, lambda s=server: self._change_advert_tick(s))

    def _change_advert_tick(self, server):
        if self.mesh.now > self.duration_ms:
            return
        server.change_event_at = 0.0
        if not server.pending_change_buckets:
            return
        bucket = server.pending_change_buckets.pop(0)
        server.change_advert_at = self.mesh.now
        before = self.counters.objects_moved
        self._advertise(server, bucket)
        if self._in_catch_up_window():
            server.advertised_generation[bucket] = server.bucket_generation.get(bucket, 0)
        if self.opts.trigger == "aimd":
            found = self.counters.objects_moved > before
            server.interval_ms = (
                self.opts.advert_interval_s * 1000.0
                if found
                else min(
                    server.interval_ms * 1.5,
                    self.opts.advert_max_interval_s * 1000.0,
                )
            )
        if server.pending_change_buckets:
            floor_ms = self.opts.advert_interval_s * 500.0
            when = max(self.mesh.now, server.change_advert_at + floor_ms)
            server.change_event_at = when
            self.mesh.at(when, lambda s=server: self._change_advert_tick(s))

    def _bound_tombstones(self, server):
        """Oldest tombstones go first; the map is reconciliation state, not a store."""
        limit = max(256, 4 * max(0, int(server.retention_rows)))
        if len(server.tombstones) <= limit:
            return
        for h in sorted(
            server.tombstones, key=lambda key: server.tombstones[key]
        )[: len(server.tombstones) - limit]:
            server.tombstones.pop(h, None)

    def _expire_tombstones(self, server, now):
        if not server.tombstones:
            return
        expired = [
            h
            for h, evicted_at in server.tombstones.items()
            if now - evicted_at >= self.tomb_margin_ms
        ]
        for h in expired:
            server.tombstones.pop(h, None)
            self.counters.tombstones_expired += 1

    def _eviction_candidate(self, server):
        """A row no clock can date goes before any row that still has an age."""
        if self.mvp:
            for message_hash in server.insert_order:
                if not self._row_has_reference(server, message_hash):
                    return message_hash
        return server.insert_order[0]

    def _schedule_maintenance(self):
        now = self.mesh.now
        rise = getattr(self.opts, "clock_rise_h", None)
        for server in self.servers.values():
            # SfppScheduler's maintenanceScheduled_ starts false: the first tick sweeps.
            server.next_maintenance_ms = now
            # clockChangePending_ starts true, so the first sweep is a boot heal.
            server.heal_pending = True
            self.mesh.at(
                server.next_maintenance_ms,
                lambda s=server: self._maintenance_tick(s),
            )
            if rise is not None:
                server.clock_good = now >= float(rise) * 3600_000.0
                if not server.clock_good:
                    server.next_probe_ms = now
                    self.mesh.at(
                        server.next_probe_ms,
                        lambda s=server: self._clock_probe_tick(s),
                    )

    def _clock_probe_tick(self, server):
        """Probe the host clock at most every ten minutes while below NTP.

        A rise to NTP starts a heal sweep at once, as SfppScheduler's clockChangePending does.
        """
        if server.clock_good:
            return
        now = self.mesh.now
        server.clock_probes += 1
        server.probe_scheduled = True
        server.next_probe_ms = now + HOST_CLOCK_PROBE_MS
        rise = getattr(self.opts, "clock_rise_h", None)
        if rise is not None and now >= float(rise) * 3600_000.0:
            server.clock_good = True
            server.heal_pending = True
            self.mesh.at(now, lambda s=server: self._maintenance_tick(s))
            return
        self.mesh.at(
            server.next_probe_ms,
            lambda s=server: self._clock_probe_tick(s),
        )

    def _maintenance_tick(self, server):
        """One bounded slice per tick: retention and healing, then the row-cap batch."""
        now = self.mesh.now
        if not server.sweep_active:
            server.sweep_active = True
            server.maintenance_queue = list(server.insert_order)
            server.maintenance_index = 0
            server.maintenance_phase = "time"
            server.sweep_heals = server.heal_pending
            server.cap_candidates = []
            server.cap_cursor = 0
            server.cap_excess = 0
        if server.maintenance_phase == "time":
            if not self._maintenance_time_slice(
                server, now, MAINTENANCE_SLICE_ROWS
            ):
                self.mesh.at(
                    now + MAINTENANCE_SLICE_MS,
                    lambda s=server: self._maintenance_tick(s),
                )
                return
            server.maintenance_phase = "cap"
        if not self._maintenance_cap_slice(server, now, MAINTENANCE_SLICE_ROWS):
            self.mesh.at(
                now + MAINTENANCE_SLICE_MS,
                lambda s=server: self._maintenance_tick(s),
            )
            return
        server.sweep_active = False
        if server.sweep_heals:
            server.heal_pending = False
        server.sweep_heals = False
        server.maintenance_phase = "idle"
        server.next_maintenance_ms = now + MAINTENANCE_INTERVAL_MS
        self.mesh.at(
            server.next_maintenance_ms,
            lambda s=server: self._maintenance_tick(s),
        )

    def _maintenance_time_slice(self, server, now, budget):
        retention = float(getattr(server, "retention_ms", 0.0) or 0.0)
        scanned = 0
        queue = server.maintenance_queue
        while server.maintenance_index < len(queue) and scanned < budget:
            message_hash = queue[server.maintenance_index]
            server.maintenance_index += 1
            scanned += 1
            if message_hash not in server.held:
                continue
            if (
                retention > 0
                and now - self._object_time_ms(server, message_hash) >= retention
            ):
                self._remove_row(server, message_hash, now)
                continue
            if (
                server.sweep_heals
                and server.clock_good
                and not self._row_has_reference(server, message_hash)
            ):
                server.row_reference[message_hash] = True
                self._bump_summary(server)
                server.sid_cache.clear()
        if server.maintenance_index < len(queue):
            return False
        # The time pass has reached the end: prune the settled set by retention, then heal its
        # pre-epoch entries once the clock is good, as maintenanceTimeSlice does.
        if retention > 0:
            server.settled_quarantined = [
                row
                for row in server.settled_quarantined
                if now - float(row["stamp_ms"]) < retention
            ]
        if server.sweep_heals and server.clock_good:
            for row in server.settled_quarantined:
                if not row.get("has_reference", True):
                    row["has_reference"] = True
        return True

    def _maintenance_cap_slice(self, server, now, budget):
        cap = int(server.retention_rows)
        if cap <= 0:
            return True
        self._expire_tombstones(server, now)
        if not server.cap_candidates and server.cap_excess == 0:
            if len(server.held) <= cap:
                return True
            order = {
                message_hash: position
                for position, message_hash in enumerate(server.insert_order)
            }

            def rank(message_hash):
                dateless = 0 if not self._row_has_reference(server, message_hash) else 1
                age = now - self._object_time_ms(server, message_hash)
                return (dateless, -age, order.get(message_hash, 0))

            server.cap_candidates = sorted(server.held, key=rank)
            server.cap_cursor = 0
            server.cap_excess = len(server.cap_candidates) - cap
        removed = 0
        while (
            server.cap_cursor < len(server.cap_candidates)
            and removed < budget
            and server.cap_excess > 0
        ):
            message_hash = server.cap_candidates[server.cap_cursor]
            server.cap_cursor += 1
            if message_hash not in server.held:
                server.cap_excess -= 1
                continue
            self._remove_row(server, message_hash, now)
            server.cap_excess -= 1
            removed += 1
        if server.cap_excess == 0 or server.cap_cursor >= len(
            server.cap_candidates
        ):
            server.cap_candidates = []
            server.cap_cursor = 0
            server.cap_excess = 0
            return True
        return False

    def _remove_row(self, server, message_hash, now):
        if message_hash in server.insert_order:
            server.insert_order.remove(message_hash)
        server.held.pop(message_hash, None)
        server.bucket.pop(message_hash, None)
        self._bump_summary(server)
        server.provenance.pop(message_hash, None)
        server.row_reference.pop(message_hash, None)
        self._bump_summary(server)
        server.store.delete(message_hash)
        server.evicted_ids.add(message_hash)
        if self.wage_tomb:
            server.tombstones[message_hash] = now
            self._bound_tombstones(server)
        self.counters.retention_evicted += 1
        server.sid_cache.clear()

    def _trim_server(self, server):
        """Row cap and time retention, dropping the oldest insertion first (G17)."""
        if self.mvp:
            # SfppStore's maintenance sweep owns retention and the row cap at this firmware.
            return
        cap = server.retention_rows
        retention = float(getattr(server, "retention_ms", 0.0) or 0.0)
        if (cap <= 0 and retention <= 0) or self.arm == "chain":
            return
        removed = False
        now = self.mesh.now
        self._expire_tombstones(server, now)
        while server.insert_order:
            old = self._eviction_candidate(server)
            too_many = cap > 0 and len(server.held) > cap
            too_old = (
                retention > 0
                and now - self._object_time_ms(server, old) > retention
            )
            if not too_many and not too_old:
                break
            server.insert_order.remove(old)
            server.held.pop(old, None)
            server.bucket.pop(old, None)
            self._bump_summary(server)
            server.provenance.pop(old, None)
            server.store.delete(old)
            server.evicted_ids.add(old)
            if self.wage_tomb:
                server.tombstones[old] = now
                self._bound_tombstones(server)
            self.counters.retention_evicted += 1
            removed = True
        if server.tombstones:
            self.counters.tombstones_held = sum(
                len(other.tombstones) for other in self.servers.values()
            )
        if removed:
            server.sid_cache.clear()

    def _on_overheard_replay(self, node, packet):
        """A non-server node overhearing a chain link gets to keep it.

        Only because the replay header sits outside the encryption wrapper - MODEL.md. A frame
        replay reaches `_file_bystander` through `_offer_frame` instead.
        """
        message_hash = packet.payload.get("hash")
        if message_hash is None:
            return
        self._file_bystander(
            node.index, message_hash, int(packet.payload.get("heard_ago_s", 0))
        )

    def _note_client_held(self, node_index, message_hash):
        now = self.mesh.now
        sessions = [s for s in self.client_sessions if s["client"] == node_index]
        for index, session in enumerate(sessions):
            start = float(session.get("start_ms", 0.0))
            if now < start:
                continue
            end = session.get("end_ms")
            if end is None:
                end = session.get("until_ms")
            if end is None:
                latest = max(
                    (float(s.get("start_ms", 0.0)) for s in sessions
                     if float(s.get("start_ms", 0.0)) <= now),
                    default=start,
                )
                if now > start and latest > start:
                    continue
            elif now > float(end):
                continue
            if message_hash in session["missing"] and message_hash not in session["held"]:
                session["held"][message_hash] = now

    def _file_bystander(
        self,
        node_index,
        message_hash,
        heard_ago_s,
        path="overheard",
        archive=None,
        origin_verified=None,
    ):
        """File a complete replay at an ordinary node, and record how far its time claim is out."""
        watch = self.observers.get(node_index)
        if message_hash not in self.heard_text[node_index]:
            self.heard_text[node_index].add(message_hash)
            self._note_held(node_index, message_hash, path)
            self._note_client_held(node_index, message_hash)
            self.counters.bystander_pickups += 1
            self.pickups_per_node[node_index] += 1
            if (
                self.manual_catchup_state.get("missing")
                and (node_index, message_hash) in self.manual_catchup_state["missing"]
            ):
                self.manual_catchup_state["missing"].discard(
                    (node_index, message_hash)
                )
                self.manual_catchup_state["closed"] += 1
                self.manual_catchup_state["filed"].add(node_index)
            self.recovered_deliveries.append(
                {
                    "node": node_index,
                    "message_hash": message_hash,
                    "rx_time_ms": self.mesh.now,
                    "archive": archive,
                    "age_s": int(heard_ago_s),
                    "origin_verified": origin_verified,
                }
            )
            # How far out the replay header's account is. The claim is the archive's receive
            # time, so some error is expected; this asks whether filing stays correct.
            claimed = self.mesh.now - heard_ago_s * 1000.0
            true_ms = self.generator.objects[message_hash].rx_time
            if watch is not None:
                watch["overheard"].add(message_hash)
                watch["placement_error_s"].append(abs(claimed - true_ms) / 1000.0)
            state = self.client_requests.get(node_index)
            if state is not None:
                self.client_metrics["recovered"] += 1
                self.client_metrics["placement_error_ms"].append(
                    abs(claimed - true_ms)
                )
                if state.get("pending_ms") is not None:
                    self.client_metrics["recovered_latency_ms"].append(
                        self.mesh.now - state["pending_ms"]
                    )
            return True
        return False

    def _maybe_advertise_on_close(self, server, bucket):
        """A bucket this server considers sealed is worth stating once."""
        if bucket < 0 or bucket in server.sealed:
            return
        server.sealed.add(bucket)
        jitter = self.rng.uniform(0, self.opts.advert_jitter_s * 1000.0)
        self.mesh.at(self.mesh.now + jitter, lambda: self._advertise(server, bucket))

    # ---- the protocol -----------------------------------------------------------------

    def _gate_kw(self, polite=False, check=True):
        """Only pass gate arguments when the gate is on, so old call shapes stay valid."""
        if not self.util_gate:
            return {}
        extra = {}
        if polite:
            extra["polite"] = True
        if not check:
            extra["check"] = False
        return extra

    def _tx_allowed(self, src, kind, polite=False):
        """The firmware's gate at this instant. Off unless --util-gate asked for it."""
        if not self.util_gate or not str(kind).startswith("sr:"):
            return True
        allowed, reason = UG.check(self.mesh, src, polite)
        if not allowed:
            UG.record(self.gate_refusals, src, kind, reason)
        return allowed

    def _gate_retry(self, action, server=None):
        """Try a refused frame again one drain interval later, as the firmware does."""
        self.gate_retries += 1
        delay = (
            server.pacer.interval_ms
            if server is not None
            else UG.DRAIN_RETRY_MS
        )
        self.mesh.at(self.mesh.now + delay, action)

    def _uses_channel_b(self, kind):
        """Does this frame belong on the separate catch-up channel?"""
        if not self.mesh.second_channel_preset:
            return False
        b_kinds = ("sr:item_request", "sr:item_frame", "sr:provide", "sr:not_held",
                   "sr:frame_request", "sr:enum_provide")
        session_kinds = ("sr:client_request", "sr:request_done")
        return (
            str(kind) in b_kinds
            or (self.second_channel_client_sessions and str(kind) in session_kinds)
            or (self.second_channel_adverts and str(kind).startswith("sr:advert"))
        )

    def _sr_send(
        self,
        src,
        kind,
        payload,
        length,
        dst=None,
        hop_limit=None,
        polite=False,
        check=True,
        direct=False,
    ):
        """Put one SR message on the air. Broadcast floods; addressed traffic takes the DM path."""
        if (
            src in self.passive_bystanders
            or (src in self.passive_archives and src not in self.passive_archives_released)
        ) and kind in (
            "sr:range_request",
            "sr:enum_request",
            "sr:item_request",
        ):
            return False
        if src in self.listen_only:
            return False
        if check and not self._tx_allowed(src, kind, polite):
            return False
        # SfppExchange.cpp:85 queues every SF++ frame at BACKGROUND at this firmware.
        priority = M.PRIORITY_BACKGROUND if self.mvp else None
        use_b = self._uses_channel_b(kind)
        channel = 1 if use_b else 0
        preset = self.mesh.b_preset if use_b else None
        if use_b and src not in set(self.mesh.archive_indexes):
            # A session's own cap times the away period; other B senders keep the 120 s guard.
            in_session = (
                self.second_channel_client_sessions and src in self.b_sessions
            )
            if not in_session:
                self.mesh.away_on_a(src, self.mesh.now + 120000.0)
        if use_b and kind == "sr:item_request":
            self._b_request_ms[src] = self.mesh.now
        if dst is None or direct:
            self.mesh.originate(
                src,
                STORE_FORWARD_PLUSPLUS_APP,
                length,
                kind=kind,
                payload=payload,
                # A direct frame is heard by the neighbour set, not routed via a next hop; the
                # payload's dst is what tells the one addressed receiver to act. A non-direct
                # broadcast keeps mesh.originate's own BROADCAST default.
                destination=(
                    None
                    if direct
                    else (dst if dst is not None else M.BROADCAST)
                ),
                hop_limit=hop_limit,
                priority=priority,
                channel=channel,
                preset=preset,
            )
        else:
            self._unicast(
                src, dst, kind, payload, length, hop_limit=hop_limit, priority=priority,
                channel=channel, preset=preset,
            )
        return True

    def _unicast(
        self, src, dst, kind, payload, length, attempt=0, hop_limit=None, priority=None,
        channel=0, preset=None,
    ):
        """An addressed SR message, by one of three routes.

        `flood` is what the firmware sends: an addressed frame with no want_ack and no request_id,
        so it floods within its hop limit and teaches no route. `transport` pays what a DM's
        next-hop routing and retry ladder cost; `hop-by-hop` walks a shortest path outside the
        transport - MODEL.md.
        """
        if self.dm_transport == "flood":
            return self.mesh.originate(
                src,
                STORE_FORWARD_PLUSPLUS_APP,
                length,
                kind=kind,
                payload=payload,
                destination=dst,
                want_ack=False,
                hop_limit=hop_limit,
                priority=priority,
                channel=channel,
                preset=preset,
            )
        if self.dm_transport == "transport":
            packet = self.mesh.originate(
                src,
                STORE_FORWARD_PLUSPLUS_APP,
                length,
                kind=kind,
                payload=payload,
                destination=dst,
                want_ack=True,
                priority=priority,
                channel=channel,
                preset=preset,
            )
            if packet is not None:
                self.counters.dm_via_transport += 1
            return
        path = self._path(src, dst)
        if path is None or len(path) < 2:
            return
        self._unicast_hop(path, 0, kind, payload, length, attempt,
                          channel=channel, preset=preset)

    @staticmethod
    def _addressed_hops(path):
        """Relays an addressed request took: the path's links minus the final delivery."""
        return max(0, len(path) - 2)

    def _unicast_hop(self, path, i, kind, payload, length, attempt,
                     channel=0, preset=None):
        if i >= len(path) - 1:
            # Addressed hop-by-hop carries no decrementing header; the path's links minus the
            # final one are the relays the request took, the same count as hops_taken.
            self._deliver_sr(
                path[-1], kind, payload, hops=self._addressed_hops(path)
            )
            return
        a, b = path[i], path[i + 1]
        packet = M.Packet(
            self.mesh.new_packet_id(),
            a,
            STORE_FORWARD_PLUSPLUS_APP,
            length,
            hop_limit=0,  # addressed: the next hop is named, so nobody else repeats it
            kind=kind,
            payload=payload,
            destination=path[-1],
        )
        packet.channel = channel
        packet.preset = preset
        packet.composer = path[0]
        packet.origin_class = self.mesh.node_origin_class(path[0])
        packet.source_ref = None
        packet.replay_row = None
        packet.relay = i > 0
        self.mesh.nodes[a].seen[packet.id] = self.mesh.now
        self.mesh.send(a, packet)
        # Reception on this hop is the transport's own draw, applied here because an addressed
        # packet has one intended receiver rather than everyone in earshot.
        rssi = self.mesh.rssi[a][b]
        lost = self.mesh._lost_to_phy(rssi, length) or (
            self.mesh.extra_loss and self.rng.random() < self.mesh.extra_loss
        )
        delay = self.mesh.airtime_ms(length) + self.mesh.slot_time_ms(a) * 2

        def onward():
            if lost:
                self._shrink_failure(self.servers.get(path[0]), decode=True)
                if attempt < self.opts.sr_retries:
                    self._unicast_hop(path, i, kind, payload, length, attempt + 1,
                                      channel=channel, preset=preset)
                return
            self._unicast_hop(path, i + 1, kind, payload, length, attempt,
                              channel=channel, preset=preset)

        self.mesh.at(self.mesh.now + delay, onward)

    def _path(self, src, dst):
        if not hasattr(self, "_paths"):
            self._paths = {}
        if src not in self._paths:
            previous = {src: None}
            frontier = [src]
            while frontier:
                nxt = []
                for node in frontier:
                    for peer in self.mesh.neighbours[node]:
                        if peer not in previous:
                            previous[peer] = node
                            nxt.append(peer)
                frontier = nxt
            self._paths[src] = previous
        previous = self._paths[src]
        if dst not in previous:
            return None
        path, cursor = [], dst
        while cursor is not None:
            path.append(cursor)
            cursor = previous[cursor]
        return path[::-1]

    def _deliver_sr(self, node_index, kind, payload, hops=None):
        """An addressed SR message that arrived. Broadcasts land through the mesh's own callback."""
        node = self.mesh.nodes[node_index]
        self._handle_sr(node, kind, payload, hops=hops)

    def _on_sr(self, node, packet):
        self._handle_sr(node, packet.kind, packet.payload, hops=packet.hops_taken())

    def _handle_sr(self, node, kind, payload, hops=None):
        server = self.servers.get(node.index)
        if payload is None:
            return
        if kind == "sr:request_done":
            self._recv_request_done(node, payload)
            return
        if server is None:
            return
        if (
            payload.get("dst") is not None
            and payload["dst"] != node.index
            and kind not in ("sr:item_frame",)
        ):
            # A listing page from a peer we are pulling items from still shows it is busy, even
            # when it answers another requester (SfppPuller.cpp noteListingPage, 156fc9a6e).
            if kind in ("sr:enum_provide", "sr:range_reply"):
                self._ledger_extend(node.index, payload.get("src"))
            # A replay is the one thing that is not a two-party conversation: a server should
            # keep one addressed elsewhere, which is most of the argument for broadcasting them.
            return
        if payload["src"] == node.index:
            return
        if kind.startswith("chain:"):
            cs = self.chain.servers[node.index]
            {
                "chain:announce": self.chain.on_announce,
                "chain:link_request": self.chain.on_link_request,
                "chain:link_provide": self.chain.on_link_provide,
            }[kind](cs, payload)
            return
        if kind == "sr:item_frame":
            self._offer_frame(node.index, payload)
            return
        if kind == "sr:request_done":
            self._recv_request_done(node, payload)
            return
        handler = {
            "sr:advert": self._recv_advert,
            "sr:item_request": self._recv_item_request,
            "sr:frame_request": self._recv_frame_request,
            "sr:client_request": self._recv_client_request,
            "sr:request_done": self._recv_request_done,
            "sr:enum_request": self._recv_enum_request,
            "sr:enum_provide": self._recv_enum_provide,
            "sr:sketch_request": self._recv_sketch_request,
            "sr:sketch_provide": self._recv_sketch_provide,
            "sr:window_digest_request": self._recv_window_digest_request,
            "sr:window_digest": self._recv_window_digest,
            "sr:range_request": self._recv_range_request,
            "sr:range_reply": self._recv_range_reply,
            "sr:advert_request": self._recv_advert_request,
            "sr:not_held": self._recv_not_held,
            "sr:listing_too_large": self._recv_listing_too_large,
            "sr:request_advert": self._recv_request_advert,
            # The fallback arms charge and resolve locally; the frames are still on the air so
            # their airtime and relay cost are real, but there is no peer-side state to update.
            "sr:fallback_request": self._recv_fallback_noop,
            "sr:fallback_reply": self._recv_fallback_noop,
        }[kind]
        if kind in ("sr:advert", "sr:item_request", "sr:frame_request"):
            handler(server, payload, hops=hops)
        else:
            handler(server, payload)

    def _recv_fallback_noop(self, server, payload):
        return

    def _in_catch_up_window(self):
        """Is now inside the configured quiet period?

        Reconciliation is delay-tolerant where contention is not; the cost is latency - MODEL.md.
        """
        if not self.catch_up:
            return True
        start, end = self.catch_up
        hour = (self.opts.start_hour + self.mesh.now / 3600_000.0) % 24
        return start <= hour < end if start <= end else (hour >= start or hour < end)

    def _advertise_window(self, server):
        """One sketch over this server's most recent N objects, addressed to nobody in particular."""
        if not self._in_catch_up_window():
            self.counters.adverts_deferred += 1
            return
        size = self.opts.window_size
        salt = self.rng.randrange(1, 1 << 16) if self.salt_scheme == "per-advert" else 0
        summary = server.window_summary(
            size, self.arm_capacity, self.width, salt=salt
        )
        if summary is None:
            return
        if summary.collisions:
            self.counters.sid_collisions_met += summary.collisions
            self.counters.sid_collision_adverts += 1
        length = (
            SR_ENVELOPE
            + SR_CHECKSUM
            + sketch_bytes(self.arm_capacity, self.width)
            + (2 if salt else 0)
        )
        payload = {
            "src": server.index,
            "dst": None,
            "bucket": 0,
            "window": True,
            "salt": salt,
            "sketch": summary,
            "checksum": summary.checksum,
            "count": summary.count,
            "members": server.window(size),
        }
        if self.opts.advert_transport == "dm":
            for peer in [i for i in self.servers if i != server.index]:
                sent = self._sr_send(
                    server.index,
                    "sr:advert",
                    dict(payload, dst=peer),
                    length,
                    dst=peer,
                    **self._gate_kw(polite=True),
                )
                if sent or not self.util_gate:
                    self.counters.adverts += 1
                    self.counters.advert_bytes += length
            return
        seq = self._advert_sequence(server)
        if seq is not None:
            payload["seq"] = seq
            length += ADVERT_SEQ_BYTES
        sent = self._advert_send(server, payload, length, polite=True)
        self._whole_window_sent = bool(sent)
        if sent or not self.util_gate:
            self.counters.adverts += 1
            self.counters.advert_bytes += length

    def _recv_advert_window(self, server, payload):
        """XOR two windows that were never agreed, then split the difference by whole-store holdings."""
        size = self.opts.window_size
        salt = int(payload.get("salt", 0))
        local = server.window_summary(size, self.arm_capacity, self.width, salt=salt)
        self.counters.exchanges += 1
        self.counters.adverts_heard += 1
        if local is None:
            return

        if local.checksum == payload["checksum"]:
            # Both windows are byte-identical: the only case in which the bucket design's safety
            # mechanism can still fire, so it is counted.
            self.counters.window_checksum_closed += 1
            if server.window(size) != payload["members"]:
                self.counters.silent_losses += 1
            return

        difference = local.difference(payload["sketch"].sketch())
        if difference is None:
            self.counters.decode_failures += 1
            self.counters.escalations += 1
            return

        peer = self.servers[payload["src"]]
        moved = 0
        wanted = []
        for sid in difference:
            mine = [h for h in server.held if self._sid(h, salt) == sid]
            if mine:
                for message_hash in mine:
                    # Only send what the peer genuinely lacks. Without the whole-store check this
                    # would ship back everything that had merely aged out of the peer's window.
                    if not peer.holds(message_hash):
                        self._send_object(server, payload["src"], message_hash)
                        moved += 1
            else:
                wanted.append(sid)
        if wanted:
            self._send_item_request(
                server,
                payload["src"],
                0,
                wanted,
                salt=salt,
                extra={"window": True},
                polite=True,
            )
        if difference and moved == 0 and not wanted:
            self.counters.misdecodes += 1

    def _check_window_summary(self, server, payload):
        if server.index in self.listen_only:
            return
        peer = payload["src"]
        seq = server.window_advert_seq.get(peer, 0) + 1
        server.window_advert_seq[peer] = seq
        local = self._window_summary(server)
        if local == (payload["window_count"], payload["window_checksum"]):
            server.window_mismatch_start.pop(peer, None)
            return
        self.counters.window_summary_mismatches += 1
        start = server.window_mismatch_start.setdefault(peer, seq)
        if server.window_digest_pending.get(peer, 0) > self.mesh.now:
            return
        dst = peer if self.window_summary == "directed" else None
        length = SR_ENVELOPE + 8
        self.counters.window_digest_requests += 1
        self.counters.window_digest_request_bytes += length
        self._sr_send(
            server.index,
            "sr:window_digest_request",
            {"src": server.index, "dst": dst, "window": True},
            length,
            dst=dst,
        )
        server.window_digest_pending[peer] = self.mesh.now + 30_000.0
        self.hole_found_adverts.append(seq - start)
        server.window_mismatch_start.pop(peer, None)

    def _recv_window_digest_request(self, server, payload):
        if server.index in self.listen_only:
            return
        digests = self._window_bucket_digests(server)
        body = [(bucket, count, checksum) for bucket, (count, checksum) in sorted(digests.items())]
        length = SR_ENVELOPE + 8 * len(body)
        self.counters.window_digest_replies += 1
        self.counters.window_digest_bytes += length
        broadcast = self.window_summary == "broadcast"
        self._sr_send(
            server.index,
            "sr:window_digest",
            {
                "src": server.index,
                "dst": None if broadcast else payload["src"],
                "buckets": body,
            },
            length,
            dst=None if broadcast else payload["src"],
        )

    def _recv_window_digest(self, server, payload):
        server.window_digest_pending.pop(payload["src"], None)
        if server.index in self.listen_only:
            return
        for bucket, count, checksum in payload.get("buckets") or []:
            local = self._window_bucket_digests(server).get(bucket)
            if local == (count, checksum):
                continue
            self.counters.window_digest_buckets += 1
            self._start_enum_pull(server, payload["src"], bucket)

    def _whole_window_capacity(self, server, window_count=None):
        writes = max(0, server.write_count - server.last_advert_write_count)
        server.last_advert_write_count = server.write_count
        if self.window_aware_capacity:
            if window_count is None:
                bounds = (
                    self._server_window_bounds(server)
                    if self.wage
                    else self._window_bounds()
                )
                window_count = (
                    0
                    if bounds is None
                    else len(self._range_members(server, bounds[0], bounds[1]))
                )
            capacity = whole_window_capacity(
                "window-aware", writes, window_count, writes,
                maximum=self.advert_window_max)
        elif self.advert_window_capacity_per_peer:
            observed = max(
                (
                    value
                    for (server_index, _peer), value in self.ledger_peer_difference.items()
                    if server_index == server.index
                ),
                default=writes,
            )
            capacity = whole_window_capacity(
                "per-peer", writes, 0, observed, maximum=self.advert_window_max)
        elif self.advert_window_capacity_adaptive:
            capacity = whole_window_capacity(
                "write-driven", writes, 0, writes, maximum=self.advert_window_max)
        else:
            capacity = whole_window_capacity(
                str(self.advert_window_capacity), writes, 0, writes,
                maximum=self.advert_window_max)
        if self.shrink_on_loss:
            capacity = min(capacity, self._shrink_cap(server))
        return capacity

    def _on_sfpp_relay_dedupe(self, node_index, packet):
        self.counters.relay_dedupe_dropped += 1

    def _on_sr_loss(self, src, dst, kind):
        """One store-and-forward packet lost on the air, charged to the archive that sent it.

        Broadcast adverts have no acknowledgement, so a lost one would otherwise never reach the
        failure signal. Charging the sender lets a lossy archive see that its own frames are not
        arriving and shrink them, which is the arm's hypothesis. Off unless Wsf is on.
        """
        if not self.shrink_on_loss or not kind or not str(kind).startswith("sr:"):
            return
        self._shrink_failure(self.servers.get(src), decode=True)

    def _shrink_failure(self, server, decode=False):
        """One event against the archive that saw it. Off unless Wsf is on."""
        if not self.shrink_on_loss or server is None:
            return
        server.shrink_fail_total += 1
        if decode:
            server.shrink_decode_total += 1

    def _shrink_cap(self, server):
        level = server.shrink_level if self.shrink_on_loss else 0
        return SHRINK_LEVELS[level][0]

    def _shrink_body_max(self, server):
        level = server.shrink_level if self.shrink_on_loss else 0
        return SHRINK_LEVELS[level][1]

    def _shrink_tick(self, server):
        """Close one advert interval and move at most one level, Wsf only.

        The sample is the failures and adverts heard since the previous own advert. The decision is
        taken before this advert goes out, so a step changes its capacity.
        """
        if not self.shrink_on_loss:
            return
        failures = server.shrink_fail_total - server.shrink_last_fail
        heard = server.shrink_heard_total - server.shrink_last_heard
        decode = server.shrink_decode_total - server.shrink_last_decode
        server.shrink_last_fail = server.shrink_fail_total
        server.shrink_last_heard = server.shrink_heard_total
        server.shrink_last_decode = server.shrink_decode_total
        server.shrink_samples.append((failures, heard, decode))
        del server.shrink_samples[:-SHRINK_WINDOW_INTERVALS]
        server.shrink_interval += 1
        samples = server.shrink_samples
        total_fail = sum(f for f, _, _ in samples)
        total_heard = sum(h for _, h, _ in samples)
        since = server.shrink_interval - server.shrink_last_step
        if (
            total_fail >= SHRINK_STEP_DOWN_FAILURES
            and total_heard > 0
            and total_fail >= SHRINK_STEP_DOWN_RATE * total_heard
        ):
            if server.shrink_level < len(SHRINK_LEVELS) - 1 and since >= SHRINK_STEP_COOLDOWN:
                server.shrink_level += 1
                server.shrink_last_step = server.shrink_interval
                self.shrink_step_downs += 1
            return
        clean = len(samples) >= SHRINK_WINDOW_INTERVALS and all(
            d == 0 and (f == 0 if h == 0 else f <= SHRINK_STEP_UP_RATE * h)
            for f, h, d in samples
        )
        if server.shrink_level > 0 and clean and since >= SHRINK_STEP_COOLDOWN:
            server.shrink_level -= 1
            server.shrink_last_step = server.shrink_interval
            self.shrink_step_ups += 1

    def _recv_advert_request(self, server, payload):
        """Answer an advert request for the text class, at most once per listing cooldown.

        SfppExchange.cpp:650 ignores a request for another class; an addressed request only the
        archive it names answers.
        """
        if int(payload.get("content_class", self.content_class)) != self.content_class:
            return
        dst = payload.get("dst")
        if dst is not None and dst != server.index:
            return
        last = server.last_advert_answer_ms
        if last is not None and self.mesh.now - last < self.listing_cooldown_ms:
            return
        # The answer goes out through runOnce, meeting the same pull guard as any advert. The
        # cooldown is spent only when the answer actually leaves (AdminModule/Exchange).
        self.mesh.at(
            self.mesh.now, lambda s=server: self._answer_advert_request(s)
        )

    def _answer_advert_request(self, server):
        self._whole_window_sent = False
        self._advertise_whole_window(server)
        if self._whole_window_sent:
            server.last_advert_answer_ms = self.mesh.now

    def _recv_not_held(self, server, payload):
        """A not-held reply strikes only the IDs it names, and only for the text class.

        SfppExchange.cpp:784 ignores a not-held list naming another class.
        """
        if payload.get("dst") != server.index:
            return
        ids = payload.get("ids") or []
        if int(payload.get("content_class", self.content_class)) != self.content_class:
            return
        ledger = self.hole_ledgers.get(server.index)
        if ledger is None:
            return
        source = payload.get("src")
        if not ids:
            return  # LISTING_TOO_LARGE is its own type; an empty NOT_HELD has nothing to strike
        for sid in dict.fromkeys(int(value) for value in ids):
            entry = self.ledger_inflight.get((server.index, sid))
            if entry is None or entry.get("peer") != source:
                continue  # SfppPuller::noteNotHeld only touches IDs in this peer's pull
            record = self.ledger_pulls.get(entry.get("pull"))
            if record is not None:
                # Not the source's to deliver: its loss sample counts only what it could serve.
                record["remaining"].discard(sid)
                record["by_others"] += 1
            ledger.strike(
                self.root_hash, sid, source, self.mesh.now, against_peer=False
            )
            if record is not None and not record["remaining"]:
                self._finish_pull(entry.get("pull"))

    def _recv_listing_too_large(self, server, payload):
        """A listing refusal releases only this peer's listing pull, with no lost frame.

        SfppExchange.cpp:787-801, SfppPuller.cpp:671-679.
        """
        if payload.get("dst") != server.index:
            return
        if int(payload.get("content_class", self.content_class)) != self.content_class:
            return
        ledger = self.hole_ledgers.get(server.index)
        if ledger is None:
            return
        source = payload.get("src")
        entry = self.ledger_inflight.get((server.index, 0))
        if entry is not None and entry.get("peer") == source:
            self.ledger_inflight.pop((server.index, 0), None)
            ledger.filled(self.root_hash, 0)

    def _advertise_whole_window(self, server):
        if not self._in_catch_up_window():
            self.counters.adverts_deferred += 1
            return False
        if self.elapsed_windows:
            self._trim_server(server)
        self._shrink_tick(server)
        bounds = (
            self._server_window_bounds(server)
            if self.wage
            else self._window_bounds()
        )
        window_count = (
            0 if bounds is None else len(self._range_members(server, *bounds))
        )
        capacity = self._whole_window_capacity(server, window_count=window_count)
        self.advert_capacities.append(capacity)
        if bounds is None:
            return False
        t0, t1 = bounds
        span = (server.window_ms or self.window_ms) if self.wage else self.window_ms
        summary = self._range_summary(
            server,
            t0,
            t1,
            capacity,
            include_settled=self.mvp,
        )
        length = SR_ENVELOPE + SR_CHECKSUM + sketch_bytes(capacity, self.width)
        d22 = length + WAGE_SCOPE_EXTRA_BYTES
        if self.wage:
            length += WAGE_SCOPE_EXTRA_BYTES
            d22 = length
        seq = self._advert_sequence(server)
        if seq is not None:
            length += ADVERT_SEQ_BYTES
            d22 += ADVERT_SEQ_BYTES
        payload = {
            "src": server.index,
            "dst": None,
            "whole_window": True,
            "t0": int(t0 // 1000.0),
            "t1": int(t1 // 1000.0),
            "c": capacity,
            "count": summary.count,
            "checksum": summary.checksum,
            "sketch": summary,
        }
        if seq is not None:
            payload["seq"] = seq
        # Text-only is the absent field on the wire, so these add no bytes at this firmware.
        payload["content_class"] = self.content_class
        payload["archived_classes"] = self.archived_mask
        if self.wage:
            payload["R"] = server.declared_retention_h
            payload["W"] = server.declared_window_h
            payload["N"] = len(server.held)
        if self.mvp:
            # What one more requester would see: the round-robin drain or its fair share.
            payload["pacing"] = drain_to_pacing_code(
                self._per_requester_interval_ms(server)
            )
            # The sender's own declared window, so a quarantined settle uses the peer's, not ours.
            payload["window_ms"] = int(span)
            # SketchWire's signature overhead, which tells a holder whether a requester is signed-only.
            payload["signature_overhead"] = self._own_signature_overhead(server)
            length += SIGNATURE_OVERHEAD_BYTES
            d22 += SIGNATURE_OVERHEAD_BYTES
        sent = self._advert_send(server, payload, length, polite=True)
        self._whole_window_sent = bool(sent)
        if sent or not self.util_gate:
            self.counters.adverts += 1
            self.counters.advert_bytes += length
            self.counters.advert_bytes_d22 += d22
            self.counters.whole_window_adverts += 1
        return bool(self.mvp and self.util_gate and not sent)

    def _ledger_from_whole_window(self, server, peer, payload, local, capacity, t0, t1):
        """A whole-window advert only notes holes; the ledger tick is the only sender."""
        ledger = self._ledger_for(server.index)
        if ledger is None:
            return
        last = self.ledger_peer_difference.get((server.index, peer), 0)
        known_over = local.count > capacity and last > capacity
        if known_over or abs(int(payload["count"]) - local.count) > capacity:
            self.counters.whole_window_skips += 1
            self._window_fallback(
                server, peer, payload, local, capacity, t0, t1, "over"
            )
            return
        peer_summary = payload.get("sketch")
        if peer_summary is None or getattr(peer_summary, "collisions", 0):
            self.counters.whole_window_failures += 1
            self._shrink_failure(server, decode=True)
            self._window_fallback(
                server, peer, payload, local, capacity, t0, t1, "summary"
            )
            return
        difference = (
            peer_summary.sketch().decode()
            if local.count == 0
            else local.difference(peer_summary.sketch())
        )
        if difference is None:
            self.counters.whole_window_failures += 1
            self._shrink_failure(server, decode=True)
            self._window_fallback(
                server, peer, payload, local, capacity, t0, t1, "decode"
            )
            return
        self.ledger_peer_difference[(server.index, peer)] = len(difference)
        # A quarantined ID counts as matched and starts nothing.
        difference = [
            sid
            for sid in difference
            if not ledger.quarantined(self.root_hash, sid)
        ]
        if difference:
            self._ledger_note_difference(server, peer, difference, t0, t1)

    def _window_fallback(self, server, peer, payload, local, capacity, t0, t1, reason):
        """Resolve a whole-window mismatch with the arm named on the command line.

        listing is today's path. range-split is analysis §2.6 (one sketch per hash prefix);
        staged is §2.5 (complete hash-prefix range listings with remainder decode); extension is
        §2.4 (the peer's sums c+1..c'); interval is §2.3 (a sketch over the shared interval).
        The frames are charged through _sr_send, and only peer-only IDs become holes.
        """
        if self.fallback_capacity:
            capacity = self.fallback_capacity
        ids = max(1, abs(int(payload.get("count", 0)) - local.count))
        if self.fallback_arm == "listing":
            # The count gap is the per-peer arm's first observation when the advert cannot be
            # decoded; without it the controller never leaves the write-driven starting point.
            self.ledger_peer_difference[(server.index, peer)] = ids
            self._ledger_note_listing(server, peer, ids=ids, t0=t0, t1=t1)
            return
        source = self.servers.get(peer)
        if source is None:
            self._ledger_note_listing(server, peer, ids=ids, t0=t0, t1=t1)
            return
        peer_window = float(
            payload.get("window_ms") or self.window_ms or 0.0
        )
        if self.fallback_arm == "interval":
            wt0, wt1 = WD.interval_bounds(
                self.mesh.now, self.window_ms, peer_window, self.window_margin_ms
            )
        elif self.mvp and peer_window > 0:
            wt0, wt1 = self._quantum_window_bounds(
                peer_window, self.window_margin_ms, payload.get("shift", 0)
            )
        else:
            wt0, wt1 = (
                self.mesh.now - peer_window,
                self.mesh.now - self.window_margin_ms,
            )
        peer_ids = {
            self._sid(message_hash)
            for message_hash in self._range_members(source, wt0, wt1)
        }
        local_ids = {
            self._sid(message_hash)
            for message_hash in self._range_members(server, wt0, wt1)
        }
        peer_only = peer_ids - local_ids
        own_only = local_ids - peer_ids
        difference = peer_only | own_only
        d = len(difference)
        stats = self.fallback_stats
        stats["calls"] += 1
        stats["stages"] += 1
        stats["round_trips"] += 1
        if self.fallback_arm == "range-split":
            depth = WD.range_depth(d, capacity)
            buckets = WD.range_buckets(list(difference), depth)
            if not buckets:
                buckets = [[]]
            for bucket in buckets:
                self._fallback_frame(
                    server, peer, 24, SR_ENVELOPE + SR_CHECKSUM + 4 * capacity
                )
                stats["stages"] += 0
                stats["decoded" if len(bucket) <= capacity else "listed"] += 1
            stats["stages"] = stats["stages"]
        elif self.fallback_arm == "staged":
            depth = WD.range_depth(d, capacity)
            buckets = WD.range_buckets(list(difference), depth)
            sizes = [len(bucket) for bucket in buckets]
            stages, remaining = WD.staged_stages(sizes, capacity)
            for bucket in buckets[:stages]:
                frames = max(1, math.ceil(len(bucket) / 40))
                self._fallback_frame(
                    server, peer, 24, 20 * frames + len(bucket) * 2, reply_frames=frames
                )
            stats["stages"] += stages
            stats["decoded" if remaining <= capacity else "listed"] += 1
        elif self.fallback_arm == "extension":
            target, rounds = WD.extension_target(capacity, d)
            for _ in range(max(1, rounds)):
                self._fallback_frame(
                    server, peer, 24, max(8, WD.extension_bytes(capacity, target) // max(1, rounds))
                )
            stats["stages"] += rounds
            stats["decoded" if d <= target else "listed"] += 1
        elif self.fallback_arm == "interval":
            self._fallback_frame(
                server, peer, 24, SR_ENVELOPE + SR_CHECKSUM + 4 * 48
            )
            stats["decoded" if d <= 48 else "listed"] += 1
        else:
            self._ledger_note_listing(server, peer, ids=ids)
            return
        self.ledger_peer_difference[(server.index, peer)] = d
        if peer_only:
            ledger = self._ledger_for(server.index)
            filtered = [
                sid for sid in peer_only if not ledger.quarantined(self.root_hash, sid)
            ] if ledger is not None else list(peer_only)
            if filtered:
                self._ledger_note_difference(server, peer, filtered, wt0, wt1)

    def _fallback_frame(self, server, peer, request_bytes, reply_bytes, reply_frames=1):
        """Charge one fallback request and reply, even when the gate refuses it."""
        stats = self.fallback_stats
        stats["requests"] += 1
        stats["replies"] += 1
        stats["round_trips"] += 1
        stats["frames"] += 1 + reply_frames
        stats["bytes"] += request_bytes + reply_bytes
        self._sr_send(
            server.index,
            "sr:fallback_request",
            {"src": server.index, "dst": peer, "fallback": self.fallback_arm},
            request_bytes,
            dst=peer,
        )
        per_frame = max(1, reply_bytes // max(1, reply_frames))
        for _ in range(reply_frames):
            self._sr_send(
                peer,
                "sr:fallback_reply",
                {"src": peer, "dst": server.index, "fallback": self.fallback_arm},
                per_frame,
                dst=server.index,
            )

    def _recv_whole_window_advert(self, server, payload):
        peer = payload["src"]
        self._note_peer_advert(server.index, peer)
        self._handle_whole_window_advert(server, peer, payload)

    def _handle_whole_window_advert(self, server, peer, payload):
        if int(payload.get("content_class", self.content_class)) != self.content_class:
            return  # only text is archived so far
        if "archived_classes" in payload:
            server.peer_archived_classes[peer] = int(payload["archived_classes"])
        if self.shrink_on_loss:
            server.shrink_heard_total += 1
        if getattr(self.opts, "queue_busy_advert", False) and self._pull_in_flight(server):
            self._queue_busy_window_advert(server, peer, payload)
            return
        if self._window_busy(server, peer):
            return
        if self._window_suppressed(server, payload):
            return
        capacity = int(payload.get("c", 48))
        if self.mvp and payload.get("pacing") is not None:
            self.peer_pacing[(server.index, peer)] = int(payload["pacing"])
        if "signature_overhead" in payload:
            server.peer_signature_overhead[peer] = int(
                payload.get("signature_overhead") or 0
            )
        if self.wage:
            self._recv_wage_advert(server, payload, peer, capacity)
            return
        bounds = self._window_bounds()
        if bounds is None:
            return
        if self.mvp:
            (
                t0,
                t1,
                local,
                matched,
                shift,
                matched_window_ms,
            ) = self._match_quantum_advert(server, payload, capacity)
            self.peer_advert[(server.index, peer)] = {
                "count": int(payload["count"]),
                "checksum": payload["checksum"],
                "sketch": payload.get("sketch"),
                "shift": shift,
                "window_ms": float(matched_window_ms),
                "capacity": capacity,
            }
        else:
            t0, t1 = bounds
            local = self._range_summary(server, t0, t1, capacity)
            matched = (
                local.count == payload["count"]
                and local.checksum == payload["checksum"]
            )
        self._cadence_peer_heard(server, peer, matched)
        if matched:
            return
        if local is None:
            # peerW > ownW: do not decode; the shared set is listed instead (SfppExchange.cpp:242-244).
            if self.hole_ledger:
                self._ledger_note_listing(
                    server, peer, ids=max(1, int(payload["count"])), t0=t0, t1=t1
                )
            else:
                self._start_window_range(server, peer, *bounds, capacity)
            return
        if self.hole_ledger:
            self._ledger_from_whole_window(
                server, peer, payload, local, capacity, t0, t1
            )
            return
        if abs(int(payload["count"]) - local.count) > capacity:
            self.counters.whole_window_skips += 1
            self._start_window_range(server, peer, t0, t1, capacity)
            return
        peer_summary = payload.get("sketch")
        if peer_summary is None:
            self.counters.whole_window_failures += 1
            self._shrink_failure(server, decode=True)
            self._start_window_range(server, peer, t0, t1, capacity)
            return
        if getattr(peer_summary, "collisions", 0):
            self.counters.whole_window_failures += 1
            self._shrink_failure(server, decode=True)
            self._start_window_range(server, peer, t0, t1, capacity)
            return
        difference = (
            peer_summary.sketch().decode()
            if local.count == 0
            else local.difference(peer_summary.sketch())
        )
        if difference is None:
            self.counters.whole_window_failures += 1
            self._shrink_failure(server, decode=True)
            self._start_window_range(server, peer, t0, t1, capacity)
            return
        self._range_request_items(
            {"node": server.index, "t0": t0, "t1": t1},
            peer,
            difference,
            polite=True,
        )

    def _recv_wage_advert(self, server, payload, peer, capacity):
        """Compare only over a window both archives can cover."""
        peer_window = float(payload.get("W", 0) or 0) * 3600_000.0
        own_window = float(getattr(server, "window_ms", 0.0) or 0.0)
        if peer_window <= 0 or own_window <= 0:
            return
        smallest = min(own_window, peer_window)
        if smallest < self.window_margin_ms:
            self.counters.wage_no_overlap += 1
            return
        now = self.mesh.now
        t0 = now - smallest
        t1 = now - self.window_margin_ms
        if peer_window > own_window:
            self.counters.wage_scope_requests += 1
            self._cadence_peer_heard(server, peer, False)
            if self.hole_ledger:
                self._ledger_note_listing(
                    server, peer, ids=max(1, int(payload.get("count", 1)))
                )
                return
            self._start_window_range(server, peer, t0, t1, capacity)
            return
        local = self._range_summary(
            server,
            t0,
            t1,
            capacity,
            include_settled=self.mvp,
        )
        matched = (
            local.count == payload["count"]
            and local.checksum == payload["checksum"]
        )
        self._cadence_peer_heard(server, peer, matched)
        if matched:
            return
        if local is None:
            # peerW > ownW: do not decode; the shared set is listed instead (SfppExchange.cpp:242-244).
            if self.hole_ledger:
                self._ledger_note_listing(
                    server, peer, ids=max(1, int(payload["count"])), t0=t0, t1=t1
                )
            else:
                self._start_window_range(server, peer, *bounds, capacity)
            return
        if self.hole_ledger:
            self._ledger_from_whole_window(
                server, peer, payload, local, capacity, t0, t1
            )
            return
        if abs(int(payload["count"]) - local.count) > capacity:
            self.counters.whole_window_skips += 1
            self._start_window_range(server, peer, t0, t1, capacity)
            return
        peer_summary = payload.get("sketch")
        if peer_summary is None or getattr(peer_summary, "collisions", 0):
            self.counters.whole_window_failures += 1
            self._shrink_failure(server, decode=True)
            self._start_window_range(server, peer, t0, t1, capacity)
            return
        difference = (
            peer_summary.sketch().decode()
            if local.count == 0
            else local.difference(peer_summary.sketch())
        )
        if difference is None:
            self.counters.whole_window_failures += 1
            self._shrink_failure(server, decode=True)
            self._start_window_range(server, peer, t0, t1, capacity)
            return
        self._range_request_items(
            {"node": server.index, "t0": t0, "t1": t1},
            peer,
            difference,
            polite=True,
        )

    def _pull_in_flight(self, server):
        """Whether this node has a pull outstanding, the firmware's puller_.pullInFlight()."""
        if self.range_state.get(server.index, {}).get("outstanding") is not None:
            return True
        if getattr(server, "pending_exchanges", None):
            return True
        return any(
            record.get("observer") == server.index
            for record in self.ledger_pulls.values()
        )

    def _busy_window_drain_at(self, server):
        """When the current pull is expected to end, not the window exchange's idle deadline."""
        candidates = [
            record["deadline_ms"]
            for record in self.ledger_pulls.values()
            if record.get("observer") == server.index
            and record.get("deadline_ms") is not None
        ]
        candidates.extend(getattr(server, "pending_exchanges", {}).values())
        exchange = self.window_exchange_deadline.get(server.index)
        if exchange is not None:
            candidates.append(exchange)
        when = min(candidates) if candidates else self.mesh.now + 30_000.0
        return max(when, self.mesh.now + 1_000.0)

    def _queue_busy_window_advert(self, server, peer, payload):
        """Hold a whole-window advert that arrived while a pull was in flight.

        SfppExchange.cpp:167-177 (26f43f9cb): the same peer's queued advert is replaced (newest
        wins) and a full queue drops its oldest entry; drainQueuedAdverts re-handles it once no
        pull is in flight (StoreForwardPlusPlus.cpp:172).
        """
        queue = getattr(server, "busy_window_adverts", None)
        if queue is None:
            queue = server.busy_window_adverts = []
        for index, (queued_peer, _) in enumerate(queue):
            if queued_peer == peer:
                del queue[index]
                break
        queue.append((peer, dict(payload)))
        if len(queue) > 8:
            queue.pop(0)
        self.counters.queue_busy_advert += 1
        self.mesh.at(
            self._busy_window_drain_at(server),
            lambda: self._drain_busy_window_adverts(server),
        )

    def _drain_busy_window_adverts(self, server):
        queue = getattr(server, "busy_window_adverts", None)
        if not queue:
            return
        if self._pull_in_flight(server):
            self.mesh.at(
                self._busy_window_drain_at(server),
                lambda: self._drain_busy_window_adverts(server),
            )
            return
        peer, payload = queue.pop(0)
        self._handle_whole_window_advert(server, peer, dict(payload))

    def _window_busy(self, server, peer):
        """Whether a whole-window advert from `peer` must wait, under the chosen exchange model."""
        if self.window_exchange == "global":
            return (peer,) in self.whole_window_pending
        deadline = self.window_exchange_deadline.get(server.index)
        if deadline is None:
            return False
        if self.mesh.now < deadline:
            return True
        # Idle past the firmware's exchange timeout: the exchange failed and ends (expireEnumExchange).
        self.window_exchange_deadline.pop(server.index, None)
        self.range_state.pop(server.index, None)
        self.window_exchange_expired += 1
        trigger = self.window_exchange_trigger.pop(server.index, None)
        if trigger is not None and self.window_exchange == "per-node-suppress":
            self.window_failed_summaries.setdefault(server.index, set()).add(trigger)
        return False

    def _window_suppressed(self, server, payload):
        """per-node-suppress only: a summary whose exchange failed is not pulled again until it changes.
        The firmware suppresses only a suspected short-ID collision (enumBucketSuppressed)."""
        if self.window_exchange != "per-node-suppress":
            return False
        key = (int(payload.get("count", 0)), payload.get("checksum"))
        if key in self.window_failed_summaries.get(server.index, ()):
            self.window_summaries_suppressed += 1
            return True
        self.window_exchange_trigger[server.index] = key
        return False

    def _start_window_listing(self, server, peer, t0, t1):
        """Ask for the peer's window as short-ID pages, as the firmware listing does.

        SfppExchange.cpp:605-623 sends the shared window in pages of short IDs (a 255-page cap,
        then listing_too_large); it never sends a range sketch, whose capacity is what the old
        `_start_window_range` fallback hit and dropped.
        """
        self.window_listings[(server.index, peer)] = {
            "t0": float(t0),
            "t1": float(t1),
            "pages": None,
            "page": -1,
            "ids": [],
            "hashes": [],
        }
        length = SR_ENVELOPE + 8
        payload = {
            "src": server.index,
            "dst": peer,
            "window": True,
            "t0_ms": float(t0),
            "t1_ms": float(t1),
        }

        def send():
            if not self._sr_send(
                server.index,
                "sr:enum_request",
                payload,
                length,
                dst=peer,
                **self._gate_kw(polite=True),
            ):
                self._gate_retry(send, server)
                return
            self.counters.enum_requests += 1
            self.counters.enum_request_bytes += length

        send()

    def _start_window_range(
        self, server, peer, t0, t1, capacity, serve_direct=False, request_id=None
    ):
        if self.window_exchange == "global":
            self.whole_window_pending.add((peer,))
        # A request advert carries the requester's sketch, so it is sent at the capacity sized
        # from the count gap rather than the 4-slot range probe. The Q2e probe keeps its 4.
        send_capacity = min(48, max(4, int(capacity))) if serve_direct else 4
        state = {
            "node": server.index,
            "t0": t0,
            "t1": t1,
            "probes": [peer],
            "probe_idx": 1,
            "outstanding": None,
            "queue": [],
            "target": None,
            "retried": False,
            "probe_c": send_capacity,
            "serve_direct": bool(serve_direct),
            "request_id": request_id,
        }
        self.range_state[server.index] = state
        if not self._range_send(
            state, peer, t0, t1, send_capacity, 0, **self._gate_kw(polite=True)
        ):
            self._gate_retry(
                lambda: self._range_gate_retry(state, peer, t0, t1, send_capacity),
                server,
            )

    def _range_gate_retry(self, state, target, t0, t1, capacity):
        """A gated exchange start is deferred, not charged as a failed pull."""
        if self.range_state.get(state["node"]) is not state:
            return
        if state["outstanding"] is not None:
            return
        if not self._range_send(
            state, target, t0, t1, capacity, 0, **self._gate_kw(polite=True)
        ):
            self._gate_retry(
                lambda: self._range_gate_retry(state, target, t0, t1, capacity),
                self.servers[state["node"]],
            )

    def _range_send_or_retry(self, state, target, t0, t1, capacity, depth, polite=False):
        """A refused range-arm request is deferred at the drain, not dropped."""
        if self._range_send(state, target, t0, t1, capacity, depth, polite):
            return True
        node = state.get("node")
        server = self.servers.get(node)
        if (
            not self.util_gate
            or server is None
            or node in self.listen_only
            or node in self.passive_bystanders
            or (node in self.passive_archives and node not in self.passive_archives_released)
        ):
            return False
        self._gate_retry(
            lambda: self._range_send_or_retry(
                state, target, t0, t1, capacity, depth, polite=polite
            ),
            server,
        )
        return False

    def _advertise(self, server, bucket):
        """Broadcast one bucket's summary. This is the only unsolicited message in the protocol."""
        if not self._in_catch_up_window():
            # Held rather than dropped: the bucket is still sealed and still worth advertising, just
            # not now. It will be picked up by the next interval tick inside the window.
            self.counters.adverts_deferred += 1
            return
        capacity = self.arm_capacity
        salt = self.rng.randrange(1, 1 << 16) if self.salt_scheme == "per-advert" else 0
        summary = server.summary(self.root_hash, bucket, capacity, self.width, salt=salt)
        if summary is not None and summary.collisions:
            self.counters.sid_collisions_met += summary.collisions
            self.counters.sid_collision_adverts += 1
        if summary is None:
            # The advertising side skips an empty bucket (enum plan review, answer 2); a receiver
            # with stale extras there cannot be repaired by this arm.
            return
        if self.arm in ("enum", "detector"):
            # Arm C's detector is scope + count + checksum, no sketch. The firmware still puts a
            # capacity-4 sketch on the wire because its parser refuses an empty one; the sim
            # measures the detector the plan defines, and logs the sketch separately on the bench.
            length = SR_ENVELOPE + SR_CHECKSUM
            if self.arm == "enum" and getattr(
                self.opts, "enum_advert_sketch", False
            ):
                # The firmware's advert carries a capacity-4 sketch; Q2b prices 8/16 too.
                length += sketch_bytes(capacity, self.width)
                body = summary
            else:
                body = None
        else:
            length = SR_ENVELOPE + SR_CHECKSUM + sketch_bytes(capacity, self.width)
            body = summary
        if salt:
            length += 2
        window_on = self.window_summary != "off" and self.window_ms > 0
        if window_on:
            length += 8
            window_count, window_checksum = self._window_summary(server)
        # A broadcast advert is relayed by every node in earshot, where a DM pays per peer.
        # An advert is itself the discovery mechanism, so peers are known after the first.
        if self.opts.advert_transport == "dm":
            peers = [i for i in self.servers if i != server.index]
            for peer in peers:
                sent = self._sr_send(
                    server.index,
                    "sr:advert",
                    {
                        "src": server.index,
                        "dst": peer,
                        "bucket": bucket,
                        "tip": server.tip,
                        "sketch": body,
                        "checksum": summary.checksum,
                        "count": summary.count,
                        "salt": salt,
                        "members": server.members(bucket),
                        **(
                            {
                                "window_count": window_count,
                                "window_checksum": window_checksum,
                            }
                            if window_on
                            else {}
                        ),
                    },
                    length,
                    dst=peer,
                    **self._gate_kw(polite=True),
                )
                if sent or not self.util_gate:
                    self.counters.adverts += 1
                    self.counters.advert_bytes += length
            return

        seq = self._advert_sequence(server)
        if seq is not None:
            length += ADVERT_SEQ_BYTES
        payload = {
            "src": server.index,
            "dst": None,
            "bucket": bucket,
            "tip": server.tip,
            "sketch": body,
            "checksum": summary.checksum,
            "count": summary.count,
            "salt": salt,
            # Ground truth for the safety gate only, never read by the protocol: an advert is
            # a snapshot, judged against the set it was computed over.
            "members": server.members(bucket),
            **({"seq": seq} if seq is not None else {}),
            **(
                {
                    "window_count": window_count,
                    "window_checksum": window_checksum,
                }
                if window_on
                else {}
            ),
        }
        sent = self._advert_send(server, payload, length, polite=True)
        self._whole_window_sent = bool(sent)
        if sent or not self.util_gate:
            self.counters.adverts += 1
            self.counters.advert_bytes += length

    def _recv_advert_enum(self, server, payload):
        """Arm C: a receiver of a mismatching advert pulls, always.

        The local empty bucket is count 0/checksum 0, not "skip" (enum plan review, change 2), which
        is the T2 shape: a follower was away while the authority filled a new bucket. A bucket that
        survived a collision probe is suppressed until the advertised pair changes (change 5).
        """
        bucket = payload["bucket"]
        peer = payload["src"]
        self.counters.exchanges += 1
        salt = int(payload.get("salt", 0))
        if getattr(self.opts, "advert_rotation", "round-robin") == "8f":
            peer_tip = int(payload.get("tip", -1))
            if peer_tip > server.tip and peer_tip not in server.buckets():
                if server.on_demand_bucket is None:
                    server.on_demand_bucket = peer_tip
                    self.counters.enum_on_demand += 1
                    self._start_enum_pull(server, peer, peer_tip, on_demand=True)
                else:
                    self.counters.enum_suppressed += 1
                return
        local = server.summary(self.root_hash, bucket, self.arm_capacity, self.width, salt=salt)
        local_count = local.count if local is not None else 0
        local_checksum = local.checksum if local is not None else 0
        if (local_count, local_checksum) == (payload["count"], payload["checksum"]):
            server.matched.add((peer, bucket))
            server.pending_exchanges.pop((peer, bucket), None)
            server.failed_pulls.pop((peer, bucket), None)
            server.probing.pop((peer, bucket), None)
            server.collision_poison.pop(bucket, None)
            self.counters.checksum_closed += 1
            self._verify(server, payload, bucket)
            return
        self.counters.checksum_open += 1
        server.peer_checksum[(peer, bucket)] = (
            payload["count"],
            payload["checksum"],
        )
        if server.collision_poison.get(bucket) == (
            payload["count"],
            payload["checksum"],
        ):
            self.counters.enum_suppressed += 1
            return
        sketch = payload.get("sketch")
        if sketch is not None and bucket not in server.poisoned:
            peer_sketch = sketch.sketch()
            difference = (
                peer_sketch.decode()
                if local is None
                else local.difference(peer_sketch)
            )
            if difference is not None:
                self.counters.sketch_decode_ok += 1
                self._promote_scratch(server, bucket, set(difference), salt)
                local_scope = (
                    server.held
                    if getattr(self.opts, "bucket_mode", "local") == "local"
                    else server.members(bucket)
                )
                local_ids = {self._sid(h, salt) for h in local_scope}
                wanted = [sid for sid in difference if sid not in local_ids]
                if not wanted:
                    server.matched.add((peer, bucket))
                    server.pending_exchanges.pop((peer, bucket), None)
                    server.probing.pop((peer, bucket), None)
                    self.counters.checksum_closed += 1
                    self._verify(server, payload, bucket)
                    return
                self._resolve(server, peer, bucket, difference, salt)
                return
            self.counters.sketch_decode_fail += 1
        probe_expiry = server.probing.get((peer, bucket))
        if probe_expiry is not None:
            if self.mesh.now < probe_expiry:
                self.counters.enum_suppressed += 1
                return
            server.collision_poison[bucket] = (
                payload["count"],
                payload["checksum"],
            )
            server.probing.pop((peer, bucket), None)
            self.counters.collision_suspected += 1
            return
        expiry = server.pending_exchanges.get((peer, bucket))
        if expiry is not None and self.mesh.now < expiry:
            self.counters.enum_suppressed += 1
            return
        self._start_enum_pull(server, peer, bucket)

        self._drain_busy_adverts(server)

    def _recv_advert_detector(self, server, payload):
        """Arm B: a count+checksum advert; on mismatch ask for a sketch sized to the difference."""
        bucket = payload["bucket"]
        peer = payload["src"]
        salt = int(payload.get("salt", 0))
        self.counters.exchanges += 1
        local = server.summary(self.root_hash, bucket, self.arm_capacity, self.width, salt=salt)
        local_count = local.count if local is not None else 0
        local_checksum = local.checksum if local is not None else 0
        if (local_count, local_checksum) == (payload["count"], payload["checksum"]):
            server.matched.add((peer, bucket))
            self.counters.checksum_closed += 1
            self._verify(server, payload, bucket)
            return
        self.counters.checksum_open += 1
        capacity = max(1, min(32, abs(payload["count"] - local_count)))
        length = SR_ENVELOPE + 4 + (2 if salt else 0)
        self.counters.sketch_requests += 1
        self.counters.sketch_request_bytes += length
        self._sr_send(
            server.index,
            "sr:sketch_request",
            {
                "src": server.index,
                "dst": peer,
                "bucket": bucket,
                "capacity": capacity,
                "salt": salt,
            },
            length,
            dst=peer,
        )
        server.pending_exchanges[(peer, bucket)] = self.mesh.now + ENUM_EXCHANGE_TIMEOUT_MS

    def _recv_sketch_request(self, server, payload):
        bucket = payload["bucket"]
        salt = int(payload.get("salt", 0))
        capacity = max(1, min(32, int(payload.get("capacity", 1))))
        summary = server.summary(self.root_hash, bucket, capacity, self.width, salt=salt)
        if summary is None:
            return
        length = SR_ENVELOPE + SR_CHECKSUM + sketch_bytes(capacity, self.width) + (
            2 if salt else 0
        )
        self.counters.sketch_provides += 1
        self.counters.sketch_provide_bytes += length
        broadcast = self.opts.provide_transport == "broadcast"
        self._send_served(
            server,
            "sr:sketch_provide",
            {
                "src": server.index,
                "dst": None if broadcast else payload["src"],
                "bucket": bucket,
                "capacity": capacity,
                "sketch": summary,
                "count": summary.count,
                "checksum": summary.checksum,
                "salt": salt,
            },
            length,
            dst=None if broadcast else payload["src"],
            requester=payload["src"],
        )

    def _recv_sketch_provide(self, server, payload):
        bucket = payload["bucket"]
        salt = int(payload.get("salt", 0))
        if (payload["src"], bucket) in server.pending_exchanges:
            self.counters.overheard_suppressed += 1
        server.pending_exchanges.pop((payload["src"], bucket), None)
        server.failed_pulls.pop((payload["src"], bucket), None)
        capacity = max(1, min(32, int(payload.get("capacity", 1))))
        local = server.summary(self.root_hash, bucket, capacity, self.width, salt=salt)
        difference = (
            local.difference(payload["sketch"].sketch())
            if local is not None
            else None
        )
        if difference is None or not difference:
            self.counters.wrong_decodes_met += 1
            self._start_enum_pull(server, payload["src"], bucket, salt)
            return
        self._promote_scratch(server, bucket, set(difference), salt)
        self._resolve(server, payload["src"], bucket, difference, salt)
        self._drain_busy_adverts(server)

    def _start_enum_pull(self, server, peer, bucket, salt=0, on_demand=False):
        """One directed ENUM_REQUEST, suppressed for the exchange's own window."""
        server.pending_exchanges[(peer, bucket)] = self.mesh.now + ENUM_EXCHANGE_TIMEOUT_MS
        length = SR_ENVELOPE + (2 if salt else 0)

        def sent():
            self.counters.enum_requests += 1
            self.counters.enum_request_bytes += length
            self.mesh.at(
                self.mesh.now + ENUM_RETRY_MS,
                lambda: self._retry_enum_pull(server, peer, bucket),
            )

        def send():
            if not self._sr_send(
                server.index,
                "sr:enum_request",
                {"src": server.index, "dst": peer, "bucket": bucket, "salt": salt},
                length,
                dst=peer,
                **self._gate_kw(polite=True),
            ):
                self._gate_retry(send, server)
                return
            sent()

        if on_demand:
            if not self._tx_allowed(server.index, "sr:enum_request", polite=True):
                self._gate_retry(send, server)
                return
            if self.mvp:
                # The serve window is charged only by served frames, not by a pull.
                send()
                return
            # Stage 8f's pull shares the archive's one pacer with served frames (D11/G3).
            when = server.pacer.reserve(self.mesh.now)
            if when > self.mesh.now:
                self.counters.paced_frames += 1
                self.counters.paced_wait_ms += when - self.mesh.now
                self.mesh.at(when, send)
            else:
                send()
        else:
            send()

    def _retry_enum_pull(self, server, peer, bucket):
        """One bounded ENUM_REQUEST retry while the exchange is still pending (G10)."""
        if (peer, bucket) not in server.pending_exchanges:
            return
        if not getattr(self.opts, "pull_retry", False):
            if (peer, bucket) in server.enum_pull_retried:
                server.pending_exchanges.pop((peer, bucket), None)
                if server.on_demand_bucket == bucket:
                    server.on_demand_bucket = None
                return
            if not self._sr_send(
                server.index,
                "sr:enum_request",
                {"src": server.index, "dst": peer, "bucket": bucket},
                SR_ENVELOPE,
                dst=peer,
                **self._gate_kw(polite=True),
            ):
                self._gate_retry(
                    lambda: self._retry_enum_pull(server, peer, bucket),
                    server,
                )
                return
            server.enum_pull_retried.add((peer, bucket))
            self.counters.enum_retries += 1
            self._shrink_failure(server)
            return
        self._queue_failed_pull(server, peer, bucket)

    def _queue_failed_pull(self, server, peer, bucket):
        now = self.mesh.now
        state = server.failed_pulls.get((peer, bucket))
        if state is None:
            state = {"attempts": 0, "next_ms": now, "first_ms": now, "salt": 0}
        window = self.window_ms or 72 * 3600_000.0
        if state["attempts"] >= 8 or now - state["first_ms"] > window:
            server.failed_pulls.pop((peer, bucket), None)
            server.pending_exchanges.pop((peer, bucket), None)
            if server.on_demand_bucket == bucket:
                server.on_demand_bucket = None
            return
        delay = min(300_000.0, 30_000.0 * (2 ** state["attempts"]))
        # startPendingPull is polite at the send: a refused start is deferred, not charged as
        # an attempt.
        sent = self._sr_send(
            server.index,
            "sr:enum_request",
            {"src": server.index, "dst": peer, "bucket": bucket},
            SR_ENVELOPE,
            dst=peer,
            **self._gate_kw(polite=True),
        )
        if self.util_gate and not sent:
            self._gate_retry(
                lambda: self._queue_failed_pull(server, peer, bucket),
                server,
            )
            return
        state["attempts"] += 1
        state["next_ms"] = now + delay
        server.failed_pulls[(peer, bucket)] = state
        server.pending_exchanges[(peer, bucket)] = now + delay
        self.counters.enum_retries += 1
        self._shrink_failure(server)
        self.mesh.at(
            state["next_ms"],
            lambda: self._retry_enum_pull(server, peer, bucket),
        )

    def _retry_failed_pulls(self, server, peer):
        if not getattr(self.opts, "pull_retry", False):
            return
        now = self.mesh.now
        window = self.window_ms or 72 * 3600_000.0
        for (failed_peer, bucket), state in list(server.failed_pulls.items()):
            if failed_peer != peer:
                continue
            if now - state["first_ms"] > window:
                server.failed_pulls.pop((failed_peer, bucket), None)
                server.pending_exchanges.pop((failed_peer, bucket), None)
                continue
            if now < state["next_ms"]:
                continue
            self._queue_failed_pull(server, failed_peer, bucket)

    def _exchange_busy(self, server):
        return bool(server.pending_exchanges) or any(
            state.get("ids") for state in server.enum_pending_items.values()
        )

    def _queue_busy_advert(self, server, payload):
        bucket = payload["bucket"]
        salt = int(payload.get("salt", 0))
        local = server.summary(
            self.root_hash, bucket, self.arm_capacity, self.width, salt=salt
        )
        pair = (local.count, local.checksum) if local is not None else (0, 0)
        if pair == (payload.get("count"), payload.get("checksum")):
            return
        server.busy_adverts = [x for x in server.busy_adverts if x[0] != bucket]
        server.busy_adverts.append((bucket, payload["src"], salt))
        server.busy_adverts.sort(key=lambda x: -x[0])
        del server.busy_adverts[8:]
        self.counters.busy_adverts_queued += 1
        if getattr(self.opts, "queue_busy_advert", False):
            self.counters.queue_busy_advert += 1

    def _drain_busy_adverts(self, server):
        if not getattr(self.opts, "queue_busy_advert", False) and getattr(self.opts, "busy_adverts", "firmware") != "8g":
            return
        if self._exchange_busy(server) or not server.busy_adverts:
            return
        if server.on_demand_bucket is not None:
            return
        bucket, peer, salt = server.busy_adverts.pop(0)
        server.on_demand_bucket = bucket
        self.counters.enum_on_demand += 1
        self._start_enum_pull(server, peer, bucket, salt, on_demand=True)

    def _recv_advert(self, server, payload, hops=None):
        self._peer_note_advert(server.index, payload, hops)
        if payload.get("whole_window"):
            self._recv_whole_window_advert(server, payload)
            return
        if payload.get("window"):
            self._recv_advert_window(server, payload)
            return
        if self._exchange_busy(server):
            self.counters.adverts_dropped_busy += 1
            if getattr(self.opts, "queue_busy_advert", False) or getattr(self.opts, "busy_adverts", "firmware") == "8g":
                self._queue_busy_advert(server, payload)
            return
        self.counters.adverts_heard += 1
        self._retry_failed_pulls(server, payload["src"])
        if self.window_summary != "off" and "window_count" in payload:
            self._check_window_summary(server, payload)
        bucket = payload["bucket"]
        salt = int(payload.get("salt", 0))
        if self.arm == "enum":
            self._recv_advert_enum(server, payload)
            return
        if self.arm == "detector":
            self._recv_advert_detector(server, payload)
            return
        local = server.summary(self.root_hash, bucket, self.arm_capacity, self.width, salt=salt)
        self.counters.exchanges += 1

        if local is not None and local.checksum == payload["checksum"]:
            server.matched.add((payload["src"], bucket))
            self.counters.checksum_closed += 1
            self._verify(server, payload, bucket)
            return
        self.counters.checksum_open += 1

        if (
            local is None
            and payload.get("sketch") is not None
            and bucket not in server.poisoned
        ):
            # An empty local bucket is not "escalate": the advert's sketch is the full difference.
            difference = payload["sketch"].sketch().decode()
            if difference:
                self._resolve(server, payload["src"], bucket, difference, salt)
                return
        if local is None or payload["sketch"] is None or bucket in server.poisoned:
            # Nothing to XOR against, or an arm that never sends a sketch, or a bucket whose
            # verdict is already cached. All three go to enumeration.
            self._escalate(server, payload["src"], bucket, salt)
            return

        difference = local.difference(payload["sketch"].sketch())
        if difference is None:
            self.counters.sketch_decode_fail += 1
            self._escalate(server, payload["src"], bucket, salt)
            return
        self.counters.sketch_decode_ok += 1

        self._promote_scratch(server, bucket, set(difference), salt)
        self._resolve(server, payload["src"], bucket, difference, salt)

    def _resolve(self, server, peer_index, bucket, difference, salt=0):
        """Pull only: ask for the IDs this node lacks; never push the ones it holds.

        When the decoded difference minus our own is empty, the sketch has told us nothing to
        fetch; fall back to C's list immediately (firmware ``trySketchExchange``).
        """
        local_scope = (
            server.held
            if getattr(self.opts, "bucket_mode", "local") == "local"
            else server.members(bucket)
        )
        wanted = [
            sid
            for sid in difference
            if not any(self._sid(h, salt) == sid for h in local_scope)
        ]
        if not wanted:
            self.counters.wrong_decodes_met += 1
            self._escalate(server, peer_index, bucket, salt)
            return
        sent = self._send_item_request(
            server, peer_index, bucket, wanted, salt=salt
        )
        if self.util_gate and not sent:
            return  # the gate retry owns it; do not register a second retry
        server.enum_pending_items[(peer_index, bucket)] = {
            "ids": set(wanted),
            "wanted": set(wanted),
            "retries": 0,
            "fallback": True,
            "salt": salt,
        }
        self.mesh.at(
            self.mesh.now + ENUM_RETRY_MS,
            lambda: self._retry_enum_items(server, peer_index, bucket),
        )

    def _hashes_for(self, server, sid, bucket, salt=0):
        key = (bucket, salt)
        index = server.sid_cache.get(key)
        if index is None:
            index = {}
            for message_hash in server.members(bucket):
                index.setdefault(self._sid(message_hash, salt), []).append(message_hash)
            server.sid_cache[key] = index
        return index.get(sid, [])

    def _split_object(self, obj, body_max=FRAME_BODY_MAX):
        """Split an object's ciphertext into ITEM_FRAME slices, or None past FRAME_MAX.

        Sized like SfppFrame::split: a single frame if the body fits, otherwise a first frame that
        carries the envelope and rest frames that carry only key, index and ciphertext. The split is
        a function of the object alone, so two archives emitting the same message agree. Wsf passes
        a smaller body_max so a lossy archive sends more, smaller frames.
        """
        data = obj.encrypted_bytes
        if not data:
            return None
        first = body_max - FRAME_ENVELOPE_META
        if len(data) <= first:
            return [(0, 1, data, True)]
        rest = body_max - FRAME_ENVELOPE_REST
        total = 1 + (len(data) - first + rest - 1) // rest
        if total > FRAME_MAX:
            return None
        frames = []
        offset = 0
        for index in range(total):
            limit = first if index == 0 else rest
            part = data[offset : offset + limit]
            frames.append((index, total, part, index == 0))
            offset += len(part)
        return frames

    def _per_requester_interval_ms(self, server):
        """What one more requester would see: the round-robin drain or its fair share, slower.

        SfppServe.cpp's perRequesterIntervalMs: the drain shared with every requester already
        queued, or the serve window's fair share when a fast drain would outrun the cap.
        """
        active = sum(1 for queue in server.enum_tx_queues.values() if queue)
        requesters = active + 1  # the requester that asked has not queued yet
        round_robin = server.pacer.interval_ms * requesters
        fair_share = max(1, SERVE_WINDOW_FRAMES // requesters)
        fair_share_ms = SERVE_WINDOW_MS / fair_share
        return max(round_robin, fair_share_ms)

    def _queue_served_frame(self, server, requester, kind, payload, length, dst, hop_limit, lane=None, direct=False):
        """Queue one item frame for a requester; the drain sends one frame per turn."""
        text = getattr(self, "text_campaign", None)
        if text is not None:
            return text._queue_served_frame(
                text.servers[server.index],
                requester,
                kind,
                payload,
                length,
                dst,
                hop_limit,
                direct=direct,
            )
        last_used = server.enum_queue_last_used
        server.enum_tx_queues.setdefault(requester, [])
        if requester not in server.enum_queue_order:
            server.enum_queue_order.append(requester)
        last_used[requester] = self.mesh.now
        # Text drains first: a non-text item frame waits behind every text frame queued for this
        # requester. Control frames are text's and keep priority 0.
        priority = 0
        if kind == "sr:item_frame":
            priority = (
                0
                if int(payload.get("content_class", CONTENT_CLASS_TEXT))
                == CONTENT_CLASS_TEXT
                else 1
            )
        server.enum_tx_queues[requester].append(
            {
                "kind": kind,
                "payload": dict(payload),
                "length": length,
                "dst": dst,
                "hop_limit": hop_limit,
                "direct": bool(direct),
                "priority": priority,
                "lane": lane or "archive",
            }
        )
        self._schedule_serve_drain(server, self.mesh.now)

    def _schedule_serve_drain(self, server, when):
        if server.serve_drain_scheduled:
            return
        server.serve_drain_scheduled = True
        self.mesh.at(max(when, self.mesh.now), lambda: self._drain_serve_frame(server))

    def _drain_serve_frame(self, server):
        """SfppServe.cpp's drainOneEnumFrame: one frame, round-robin, fair-shared, charged on send."""
        server.serve_drain_scheduled = False
        now = self.mesh.now
        for requester in list(server.enum_tx_queues):
            queue = server.enum_tx_queues[requester]
            if not queue or now - server.enum_queue_last_used.get(requester, now) >= SERVE_REQUESTER_TTL_MS:
                # The firmware erases an empty requester, so a later ask starts a fresh entry.
                del server.enum_tx_queues[requester]
                server.enum_serve_window_start.pop(requester, None)
                server.enum_serve_sent.pop(requester, None)
                server.enum_queue_last_used.pop(requester, None)
        server.enum_queue_order = [
            requester
            for requester in server.enum_queue_order
            if server.enum_tx_queues.get(requester)
        ]
        if not server.enum_queue_order:
            return
        # Channel B is a separate radio: its own air paces the frames, not the A serve pacer.
        for step in range(len(server.enum_queue_order)):
            index = (server.enum_queue_cursor + step) % len(server.enum_queue_order)
            requester = server.enum_queue_order[index]
            queue = server.enum_tx_queues.get(requester)
            if not queue:
                continue
            picked = next(
                (i for i, queued in enumerate(queue)
                 if self._uses_channel_b(queued["kind"])),
                None,
            )
            if picked is None:
                continue
            frame = queue[picked]
            self._emit_sr(
                server.index,
                frame["kind"],
                frame["payload"],
                frame["length"],
                frame["dst"],
                frame["hop_limit"],
                check=False,
                direct=bool(frame.get("direct")),
            )
            queue.pop(picked)
            server.enum_queue_cursor = (index + 1) % len(server.enum_queue_order)
            if any(server.enum_tx_queues.get(r) for r in server.enum_queue_order):
                self._schedule_serve_drain(
                    server,
                    self.mesh.now + max(1.0, self.mesh.airtime_ms_b(frame["length"])),
                )
            return
        ready = server.pacer.next_ready(now)
        if ready > now:
            self._schedule_serve_drain(server, ready)
            return
        fair_share = max(1, SERVE_WINDOW_FRAMES // len(server.enum_queue_order))
        # Step 5: text is drained before any non-text frame anywhere in the archive's queues.
        text_waiting = any(
            any(frame.get("priority", 0) == 0 for frame in server.enum_tx_queues.get(r, ()))
            for r in server.enum_queue_order
        )
        deferred_until = None
        for step in range(len(server.enum_queue_order)):
            index = (server.enum_queue_cursor + step) % len(server.enum_queue_order)
            requester = server.enum_queue_order[index]
            queue = server.enum_tx_queues.get(requester)
            if not queue:
                continue
            if text_waiting and not any(
                frame.get("priority", 0) == 0 for frame in queue
            ):
                continue
            start = server.enum_serve_window_start.get(requester)
            if start is None or now - start >= SERVE_WINDOW_MS:
                start = now
                server.enum_serve_window_start[requester] = now
                server.enum_serve_sent[requester] = 0
            if server.enum_serve_sent.get(requester, 0) >= fair_share:
                roll = start + SERVE_WINDOW_MS
                deferred_until = roll if deferred_until is None else min(deferred_until, roll)
                continue
            # Text first inside this requester's queue; round-robin order still decides whose turn.
            picked = next(
                (i for i, queued in enumerate(queue) if queued.get("priority", 0) == 0),
                0,
            )
            frame = queue[picked]
            lane = frame.get("lane", "archive")
            if self.client_lane is not None:
                now_ms = self.mesh.now
                for key in ("client", "archive"):
                    server.lane_times[key] = [
                        t for t in server.lane_times[key]
                        if t > now_ms - SERVE_WINDOW_MS
                    ]
                other = "archive" if lane == "client" else "client"
                other_waiting = any(
                    any(
                        q.get("lane", "archive") == other
                        for q in (server.enum_tx_queues.get(r) or ())
                    )
                    for r in server.enum_queue_order
                )
                cap = (
                    self.client_lane
                    if lane == "client"
                    else SERVE_WINDOW_FRAMES - self.client_lane
                )
                if len(server.lane_times[lane]) >= cap and other_waiting:
                    when = (
                        min(server.lane_times[lane]) + SERVE_WINDOW_MS
                        if server.lane_times[lane]
                        else now + 1.0
                    )
                    deferred_until = (
                        when if deferred_until is None else min(deferred_until, when)
                    )
                    continue
            if self.util_gate and not self._tx_allowed(server.index, frame["kind"]):
                # The drain slot is spent; the serve budget and the queue are not.
                server.pacer.spend_slot(now)
                self._schedule_serve_drain(server, now + server.pacer.interval_ms)
                return
            server.pacer.reserve(now)
            self._emit_sr(
                server.index,
                frame["kind"],
                frame["payload"],
                frame["length"],
                frame["dst"],
                frame["hop_limit"],
                check=False,
                direct=bool(frame.get("direct")),
            )
            queue.pop(picked)
            server.lane_times[lane].append(now)
            server.enum_serve_sent[requester] = server.enum_serve_sent.get(requester, 0) + 1
            server.enum_queue_cursor = (index + 1) % len(server.enum_queue_order)
            if any(server.enum_tx_queues.get(r) for r in server.enum_queue_order):
                self._schedule_serve_drain(server, server.pacer.next_ready(now))
            return
        if deferred_until is not None:
            self._schedule_serve_drain(server, max(now + 1.0, deferred_until))

    def _send_served(
        self,
        server,
        kind,
        payload,
        length,
        dst=None,
        hop_limit=None,
        requester=None,
        lane=None,
        direct=False,
    ):
        """Put one served frame on the air through this archive's single pacer.

        Every path that answers a request with several packets draws from the same budget, so two
        concurrent exchanges cannot each spend the whole limit. With the gate on, the frame is
        tested when it actually leaves, and only a sent frame spends the serve budget.
        """
        if server.index in self.listen_only:
            return
        if self.mvp and requester is not None:
            self._queue_served_frame(
                server,
                requester,
                kind,
                payload,
                length,
                dst,
                hop_limit,
                lane=lane,
                **({"direct": True} if direct else {}),
            )
            return
        if self._uses_channel_b(kind):
            # B has its own air; the A serve pacer must not throttle it.
            self._emit_sr(server.index, kind, payload, length, dst, hop_limit, check=False)
            return
        if not self.util_gate:
            when = server.pacer.reserve(self.mesh.now)
            if when <= self.mesh.now:
                self._emit_sr(
                    server.index, kind, payload, length, dst, hop_limit, check=False
                )
                return
            self.counters.paced_frames += 1
            self.counters.paced_wait_ms += when - self.mesh.now
            # Copy: the caller may reuse the dict for the next frame.
            self.mesh.at(
                when,
                lambda p=dict(payload), k=kind, n=length, d=dst, h=hop_limit, s=server.index: self._emit_sr(
                    s, k, p, n, d, h, check=False
                ),
            )
            return

        payload = dict(payload)

        def attempt():
            now = self.mesh.now
            ready = server.pacer.next_ready(now)
            if ready > now:
                self.counters.paced_frames += 1
                self.counters.paced_wait_ms += ready - now
                self.mesh.at(ready, attempt)
                return
            if not self._tx_allowed(server.index, kind):
                # The drain slot is spent; the serve budget is not, and the frame keeps its place.
                server.pacer.spend_slot(now)
                self._gate_retry(attempt, server)
                return
            server.pacer.reserve(now)  # ready == now: only a sent frame spends the budget
            self._emit_sr(
                server.index, kind, payload, length, dst, hop_limit, check=False
            )

        attempt()

    def _emit_sr(
        self,
        src,
        kind,
        payload,
        length,
        dst=None,
        hop_limit=None,
        direct=False,
        **gate_kw,
    ):
        """Call the send path without a hop-limit keyword when the arm leaves it at the default."""
        if hop_limit is None:
            return self._sr_send(
                src, kind, payload, length, dst=dst, direct=direct, **gate_kw
            )
        return self._sr_send(
            src,
            kind,
            payload,
            length,
            dst=dst,
            hop_limit=hop_limit,
            direct=direct,
            **gate_kw,
        )

    def _send_frame(
        self,
        server,
        peer_index,
        message_hash,
        heard_ago_s,
        index,
        total,
        part,
        meta,
        bucket=None,
        reply_hops=None,
        force_broadcast=False,
        reply_request_id=None,
        reply_seq=None,
        reply_withheld=None,
        lane=None,
        hop_limit=None,
        direct=False,
    ):
        body = FRAME_ENVELOPE_META if meta else FRAME_ENVELOPE_REST
        length = body + len(part)
        if reply_request_id is not None and self.reply_seq:
            length += 2
        if reply_seq is not None and self.reply_seq:
            length += 4
        if reply_withheld is not None and self.reply_seq and index == 0:
            length += 4
        obj = self.generator.objects[message_hash]
        age_s = max(0, int(heard_ago_s))
        if self.wage:
            age_s = decode_age_minifloat(encode_age_minifloat(age_s))
            length += AGE_MINIFLOAT_BYTES
        elif self.elapsed_windows:
            length += age_field_bytes(age_s)
        elif self.object_time == "stamped":
            length += 8
        self.frame_sizes.append(length)
        hop_limit = self._frame_hop_limit(reply_hops, hop_limit)
        reply_limit = self._reply_hop_limit(reply_hops)
        if hop_limit is None and reply_limit is not None:
            # The firmware sets hop_limit = sfpp_hops on every SF++ send (SfppExchange.cpp:87-88
            # at 4ee9677b1); request-plus-N is the proposed change the arms model.
            hop_limit = reply_limit
            self.counters.reply_hop_limited_frames += 1
        payload = {
            "src": server.index,
            "dst": peer_index,
            "hash": message_hash,
            "frame": 0 if total == 1 else (index | (total << 8)),
            "index": index,
            "total": total,
            "part": part,
            "meta": meta,
            "heard_ago_s": age_s,
            "encap_to": obj.destination,
            "encap_from": obj.sender,
            "packet_id": obj.packet_id,
            "origin_verified": obj.auth_class == "verified",
            "bucket": bucket,
            "stamp": (
                None
                if self.wage
                else obj.stamp_ms if self.object_time == "stamped" else None
            ),
        }
        if self.content_class != CONTENT_CLASS_TEXT:
            payload["content_class"] = self.content_class
        if reply_request_id is not None and self.reply_seq:
            payload["request_id"] = int(reply_request_id)
        if reply_seq is not None and self.reply_seq:
            payload["reply_seq"] = int(reply_seq)
        if reply_withheld is not None and self.reply_seq and index == 0:
            not_held, skipped = reply_withheld
            payload["reply_withheld"] = int(not_held) | (int(skipped) << 8)
        if reply_seq is not None and self.reply_seq:
            self.counters.reply_seq_frames += 1
        if direct:
            self.manual_catchup_state["airtime_ms"] += self.mesh.airtime_ms(length)
        self.counters.frames_sent += 1
        self.counters.provide_bytes += length
        if peer_index in self.client_requests:
            self.client_metrics["reply_bytes"] += length
        if self.opts.provide_transport == "broadcast" or force_broadcast:
            self.counters.broadcast_item_frames += 1
            # Broadcast costs the neighbourhood a relay and pays it back; whether that trade is
            # worth it is what the bystander counters measure.
            self._send_served(
                server,
                "sr:item_frame",
                payload,
                length,
                hop_limit=hop_limit,
                requester=peer_index,
                **({"lane": lane} if lane is not None else {}),
                **({"direct": True} if direct else {}),
            )
            return
        self._send_served(
            server,
            "sr:item_frame",
            payload,
            length,
            dst=peer_index,
            requester=peer_index,
            hop_limit=hop_limit,
            **({"lane": lane} if lane is not None else {}),
            **({"direct": True} if direct else {}),
        )

    def _send_object(
        self,
        server,
        peer_index,
        message_hash,
        only_indexes=None,
        bucket=None,
        reply_hops=None,
        force_broadcast=False,
        request_id=None,
        reply_index=None,
        reply_total=None,
        reply_withheld=None,
        lane=None,
        hop_limit=None,
        direct=False,
    ):
        """Replay one object as ITEM_FRAMEs. `only_indexes` answers a missing-frame request."""
        if not self._may_serve_row(server, message_hash, peer_index):
            return
        obj = self.generator.objects[message_hash]
        if self.mvp:
            # Each archive splits to its own item-body cap, not one campaign-wide value.
            body_max = (
                self._shrink_body_max(server) if self.shrink_on_loss else server.item_body_max
            )
            body_max = min(body_max, server.item_body_max)
        else:
            body_max = (
                self._shrink_body_max(server) if self.shrink_on_loss else self.frame_body_max
            )
            body_max = min(body_max, self.frame_body_max)
        frames = self._split_object(obj, body_max)
        if frames is None:
            self.counters.frames_oversize += 1
            return
        lie = (
            float(getattr(self.opts, "liar_offset_s", 3600.0)) * 1000.0
            if server.liar
            else 0.0
        )
        heard_ago_s = max(
            0,
            int((self.mesh.now + server.clock_offset_ms + lie - obj.rx_time) / 1000.0),
        )
        self.counters.provides += 1
        for index, total, part, meta in frames:
            if only_indexes is not None and index not in only_indexes:
                continue
            if only_indexes is not None:
                self.counters.frames_resent += 1
            self._send_frame(
                server,
                peer_index,
                message_hash,
                heard_ago_s,
                index,
                total,
                part,
                meta,
                bucket=bucket,
                reply_hops=reply_hops,
                force_broadcast=force_broadcast,
                reply_request_id=request_id,
                reply_seq=(
                    None
                    if reply_index is None or reply_total is None
                    else (int(reply_index) | (int(reply_total) << 8))
                ),
                reply_withheld=(reply_withheld if reply_index == 0 else None),
                hop_limit=hop_limit,
                direct=direct,
                **({"lane": lane} if lane is not None else {}),
            )

    def _wage_may_serve(self, server, message_hash, payload):
        if not self.wage:
            return True
        when = self._object_time_ms(server, message_hash)
        if self.mesh.now - when > server.window_ms:
            self.counters.serves_refused_own_window += 1
            return False
        t0 = payload.get("t0")
        t1 = payload.get("t1")
        if t0 is not None and t1 is not None:
            if not (float(t0) * 1000.0 <= when <= float(t1) * 1000.0):
                self.counters.serves_refused_requester_scope += 1
                return False
        return True

    def _recv_item_request(self, server, payload, hops=None):
        if int(payload.get("content_class", self.content_class)) != self.content_class:
            return  # only text is archived so far
        peer = self.servers[payload["src"]] if payload["src"] in self.servers else None
        requester = payload["src"]
        salt = int(payload.get("salt", 0))
        window = bool(payload.get("window"))
        not_held = []
        pending = []
        request_id = payload.get("request_id")
        skipped = 0
        # An ID named twice in one request is one ask, so it cannot spend its own refusal.
        for sid in dict.fromkeys(payload["ids"]):
            if window:
                matches = [h for h in server.held if self._sid(h, salt) == sid]
            else:
                matches = self._hashes_for(
                    server, sid, payload["bucket"], salt
                )
            if not matches and self.wage:
                self.counters.serve_refused_missing += 1
            decision = self._serve_once_decision(server, sid, 0, requester)
            if decision == "skip":
                # SfppExchange.cpp:701-707: a serve-once skip continues with no refusal.
                self.counters.serve_once_skipped += 1
                skipped += 1
                continue
            force = decision == "broadcast"
            served = False
            for message_hash in matches:
                # A broadcast is for everyone, so the triggering peer's own holdings do not
                # suppress it; an addressed serve still skips what that requester already has.
                if not force and peer is not None and peer.holds(message_hash):
                    continue
                if not self._wage_may_serve(server, message_hash, payload):
                    continue
                pending.append((message_hash, force))
                served = True
            if served:
                self._note_served(server, sid, 0, requester, broadcast=force)
                if force:
                    self.counters.serve_once_broadcasts += 1
            else:
                # Unknown, a content-less hole, or withheld from this requester:
                # SfppExchange.cpp:752-763 queues NOT_HELD before the item frames.
                not_held.append(sid)
        if self.mvp and not_held:
            length = SR_ENVELOPE + 4 * len(not_held) + (2 if salt else 0)
            self._send_served(
                server,
                "sr:not_held",
                {
                    "src": server.index,
                    "dst": requester,
                    "ids": not_held,
                    "content_class": self.content_class,
                    "salt": salt,
                },
                length,
                dst=requester,
                requester=requester,
            )
        if self.reply_seq:
            total = len(pending)
            for x, (message_hash, force) in enumerate(pending):
                self._send_object(
                    server,
                    requester,
                    message_hash,
                    bucket=payload.get("bucket"),
                    reply_hops=hops,
                    force_broadcast=force,
                    request_id=request_id,
                    reply_index=x,
                    reply_total=total,
                    reply_withheld=((0, skipped) if x == 0 and skipped else None),
                )
        else:
            for message_hash, force in pending:
                self._send_object(
                    server,
                    requester,
                    message_hash,
                    bucket=payload.get("bucket"),
                    reply_hops=hops,
                    force_broadcast=force,
                )

    def _frame_key(self, message_hash):
        return bytes(message_hash)[:FRAME_HASH_BYTES]

    def _frame_slot(self, node_index, key, total=None, now=None, owner=None):
        slots = self.frame_slots.setdefault(node_index, {})
        now = self.mesh.now if now is None else now
        # Expire first, so a stale partial set cannot complete with a new frame.
        for stale in [k for k, slot in slots.items() if slot["deadline"] <= now]:
            slots.pop(stale, None)
        slot = slots.get(key)
        if slot is None:
            limit = (
                getattr(
                    self.servers[node_index], "frame_slots", FRAME_SLOTS_ARCHIVE
                )
                if node_index in self.servers
                else FRAME_SLOTS_EMBEDDED
            )
            if len(slots) >= limit:
                if self.mvp:
                    # SfppFrame.cpp:251-276: a peer may hold only its share of the slots, and at
                    # that share it recycles its own oldest rather than flushing another's set.
                    per_peer = max(1, limit // 2)
                    held = {}
                    for entry in slots.values():
                        held[entry.get("owner")] = held.get(entry.get("owner"), 0) + 1
                    at_share = [
                        k
                        for k, entry in slots.items()
                        if held.get(entry.get("owner"), 0) >= per_peer
                    ]
                    pool = at_share or list(slots)
                else:
                    pool = list(slots)
                oldest = min(pool, key=lambda k: slots[k]["last_used"])
                slots.pop(oldest, None)
            slot = {
                "total": total or 0,
                "parts": {},
                "meta": None,
                "deadline": now + FRAME_DEADLINE_MS,
                "last_used": now,
                "requested": False,
                "sender": None,
                "owner": owner,
                "full_hash": None,
                "bucket": None,
            }
            slots[key] = slot
        slot["last_used"] = now
        return slot

    def _offer_frame(self, node_index, payload):
        """One ITEM_FRAME at one node. Completes only a hash-verified, all-or-nothing set."""
        if int(payload.get("archived_classes") or 0) != 0 or int(
            payload.get("signature_overhead") or 0
        ) != 0:
            return  # advert-only fields; a frame carrying one is from another shape
        b_requests = getattr(self, "_b_request_ms", None)
        requested_ms = b_requests.pop(node_index, None) if b_requests else None
        if requested_ms is not None:
            wait = max(0.0, self.mesh.now - float(requested_ms))
            self.b_catchup_waits.append(wait)
            if node_index in self.b_sessions:
                self.b_session_waits.append(wait)
        message_hash = payload.get("hash")
        part = payload.get("part")
        index = int(payload.get("index", 0))
        total = int(payload.get("total", 1))
        if message_hash is None or part is None or not (0 <= index < total <= FRAME_MAX):
            return
        key = self._frame_key(message_hash)
        slot = self._frame_slot(
            node_index, key, total, owner=payload.get("src")
        )
        if slot["total"] != total:
            return
        if slot["sender"] is None:
            slot["sender"] = payload.get("src")
        if index in slot["parts"]:
            return
        slot["parts"][index] = part
        if payload.get("meta") and slot["meta"] is None:
            slot["meta"] = payload
            slot["full_hash"] = message_hash
            slot["bucket"] = payload.get("bucket")
        if len(slot["parts"]) < total or slot["meta"] is None:
            can_retry = not (getattr(self, "arm", None) == "enum" and node_index in self.servers)
            if total > 1 and can_retry and not slot["requested"] and slot["meta"] is not None:
                slot["requested"] = True
                self.mesh.at(
                    self.mesh.now + FRAME_REQUEST_DELAY_MS,
                    lambda n=node_index, k=key: self._request_missing_frames(n, k),
                )
            return

        meta = slot["meta"]
        if self.hole_ledger:
            # An object older than this archive's own window is outside the set it compares.
            # SfppExchange.cpp:427-429 returns before hashing, so the refusal never strikes it.
            server = self.servers.get(node_index)
            window_ms = float(
                getattr(server, "window_ms", 0.0) or self.window_ms or 0.0
            )
            if (
                window_ms
                and int(meta.get("heard_ago_s", 0)) * 1000.0 > window_ms
            ):
                self.frame_slots[node_index].pop(key, None)
                return
        ciphertext = b"".join(slot["parts"][i] for i in range(total))
        full = T.message_hash_of(
            ciphertext,
            int(meta["encap_to"]),
            int(meta["encap_from"]),
            int(meta["packet_id"]),
        )
        if self.hole_ledger and int(meta.get("encap_to", M.BROADCAST)) != M.BROADCAST:
            # Not what live capture takes: refuse it and strike the hash recomputed from the
            # reassembled ciphertext, as SfppExchange.cpp:428-441 does.
            self.counters.frame_filing_refused += 1
            self._ledger_strike_frame(
                node_index,
                meta.get("src"),
                payload.get("dst"),
                full,
            )
            self.frame_slots[node_index].pop(key, None)
            return
        self.frame_slots[node_index].pop(key, None)
        if self._frame_key(full) != key:
            self.counters.frame_hash_mismatches += 1
            self._ledger_strike_mismatch(node_index, payload)
            return
        self.counters.frame_reassemblies += 1
        # A frame is a reply to this node's own request when it was sent to it; any other frame is
        # one it overheard on the way to someone else.
        path = "requested" if payload.get("dst") == node_index else "overheard"
        if node_index in self.servers:
            # The path rides on the campaign so `_store_reassembled` keeps the signature its other
            # callers use.
            self._frame_path = path
            try:
                self._store_reassembled(
                    self.servers[node_index],
                    full,
                    int(meta.get("heard_ago_s", 0)),
                    bucket=slot.get("bucket"),
                    stamp=meta.get("stamp"),
                )
            finally:
                self._frame_path = "requested"
            self._ledger_filled(node_index, full, payload.get("src"))
            # A request advert asked this archive to serve the gap directly: the first item frame
            # proves the answer arrived, so the listing pull and its listing hole are done.
            advert_key = (node_index, meta.get("src"))
            token = getattr(self, "request_advert_pulls", {}).pop(advert_key, None)
            if token is not None:
                record = self.ledger_pulls.get(token)
                if record is not None:
                    record["rx"] = True
                ledger = self.hole_ledgers.get(node_index)
                if ledger is not None:
                    ledger.filled(self.root_hash, 0)
                self.ledger_inflight.pop((node_index, 0), None)
                self._finish_pull(token)
                state = self.range_state.get(node_index)
                if state is not None and state.get("pull_token") == token:
                    self.range_state.pop(node_index, None)
            # Numbered catch-up reply: the place in the reply is known, so a gap is re-asked now
            # rather than after the progress deadline, and a complete reply ends the pull early.
            seq = meta.get("reply_seq")
            if getattr(self, "reply_seq", False) and seq is not None:
                request_id = meta.get("request_id")
                key = (meta.get("src"), request_id)
                x = int(seq) & 0xFF
                y = int(seq) >> 8
                seen = self.reply_seen.setdefault(key, set())
                seen.add(x)
                if x > 0 and (x - 1) not in seen:
                    context = self.reply_requests.get(key) or []
                    marker = (key, x - 1)
                    if x - 1 < len(context) and marker not in self.reply_reasked:
                        self.reply_reasked.add(marker)
                        server = self.servers.get(node_index)
                        if server is not None:
                            self.counters.reply_seq_gap_reasks += 1
                            self._send_item_request(
                                server,
                                meta.get("src"),
                                0,
                                [context[x - 1]],
                                extra={"window": True},
                                polite=True,
                            )
                withheld = meta.get("reply_withheld")
                if withheld is not None:
                    not_held = int(withheld) & 0xFF
                    skipped = int(withheld) >> 8
                    self.counters.reply_seq_not_held += not_held
                    self.counters.reply_seq_skipped += skipped
                if len(seen) >= y or withheld is not None:
                    token = self.reply_pulls.pop(key, None)
                    if token is not None:
                        self.counters.reply_seq_early_finishes += 1
                        self._finish_pull(token)
        else:
            # SfppExchange.cpp:374-398: the marker carries the frame's originVerified claim, not
            # the receiver's own ground-truth re-check of the original.
            verified = bool(meta.get("origin_verified", False))
            self._file_bystander(
                node_index,
                full,
                int(meta.get("heard_ago_s", 0)),
                path=path,
                archive=payload.get("src"),
                origin_verified=verified,
            )
            state = self.b_sessions.get(node_index)
            if state is not None:
                state["received"] = state.get("received", 0) + 1
                self._b_session_maybe_end(node_index)

    def _request_missing_frames(self, node_index, key):
        slots = self.frame_slots.get(node_index, {})
        slot = slots.get(key)
        if slot is None or len(slot["parts"]) >= slot["total"]:
            return
        sender = slot["sender"]
        if sender is None:
            return
        missing = [i for i in range(slot["total"]) if i not in slot["parts"]]
        length = SR_ENVELOPE + 4 * len(missing)
        self.counters.frame_requests += 1
        self._sr_send(
            node_index,
            "sr:frame_request",
            {
                "src": node_index,
                "dst": sender,
                "hash": slot.get("full_hash") or key,
                "ids": missing,
                "total": slot["total"],
                "bucket": slot.get("bucket"),
            },
            length,
            dst=sender,
        )

    def _recv_frame_request(self, server, payload, hops=None):
        message_hash = payload.get("hash")
        if message_hash is None or len(message_hash) < 16:
            return
        target = self.generator.objects.get(message_hash)
        if target is None:
            return
        self._send_object(
            server,
            payload["src"],
            message_hash,
            only_indexes=set(payload.get("ids") or []),
            bucket=payload.get("bucket"),
            reply_hops=hops,
        )

    def _promote_scratch(self, server, bucket, sids=None, salt=0):
        """Promote a live-heard text from scratch into the bucket it is being reconciled in.

        This is the firmware's scratch promotion: a follower that heard a text live must not fetch
        it back from the archive. With the flag off the old scratch-only behaviour is reproduced.
        """
        if not self.scratch_promotion or bucket is None:
            return 0
        promoted = 0
        for message_hash in list(server.scratch):
            if sids is not None and self._sid(message_hash, salt) not in sids:
                continue
            server.scratch.remove(message_hash)
            if hasattr(server, "sent_scratch"):
                server.sent_scratch.discard(message_hash)
            counter = bucket * BUCKET_OBJECTS + 1
            server.held[message_hash] = counter
            server.bucket[message_hash] = bucket
            server.insert_order.append(message_hash)
            self._bump_summary(server)
            self._note_held(server.index, message_hash, "promoted")
            server.store.insert(self.generator.objects[message_hash], counter)
            self._mark_bucket_changed(server, bucket)
            promoted += 1
        self.counters.scratch_promoted += promoted
        return promoted

    def _apply_stamp(self, server, message_hash, stamp):
        """Q2b stamped time: lowest stamp wins and the row is re-filed under it."""
        obj = self.generator.objects.get(message_hash)
        if obj is None:
            return
        stamp = max(0, min(int(stamp), int(self.mesh.now)))
        if obj.stamp_ms is not None and stamp >= obj.stamp_ms:
            return
        obj.stamp_ms = stamp
        self.counters.stamp_refiles += 1
        if message_hash not in server.held:
            return
        server.held.pop(message_hash, None)
        server.bucket.pop(message_hash, None)
        server.store.delete(message_hash)
        if message_hash in server.insert_order:
            server.insert_order.remove(message_hash)
        counter, bucket, _ = self._assign(server, message_hash)
        if counter is None or not server.store.insert(obj, counter):
            return
        server.held[message_hash] = counter
        server.bucket[message_hash] = bucket
        server.insert_order.append(message_hash)
        self._bump_summary(server)
        server.note_direct(message_hash, self.mesh.now, bucket)
        self._mark_bucket_changed(server, bucket)

    def _store_reassembled(self, server, message_hash, heard_ago_s, bucket=None, stamp=None):
        # Recorded before deciding whether to store: a server that already holds the message is
        # the case worth keeping both for, since that is what makes drift measurable.
        claimed_ms = (
            self.mesh.now + server.clock_offset_ms - heard_ago_s * 1000.0
        )
        server.note_replay(message_hash, claimed_ms)
        if stamp is not None:
            self._apply_stamp(server, message_hash, int(stamp))
        obj = self.generator.objects[message_hash]
        auth_class = self._recovered_auth_class(obj)
        state = self._auth_state_for(server, auth_class)
        if message_hash in server.held:
            previous = server.auth_state.get(message_hash, "active")
            if previous in ("held", "hole") and state == "active":
                server.auth_state[message_hash] = "active"
                server.auth_class[message_hash] = auth_class
                self.counters.auth_upgrades += 1
            return
        if self.wage:
            if int(heard_ago_s) * 1000.0 > server.window_ms:
                self.counters.accepts_past_own_window += 1
                return
            if self.wage_tomb and message_hash in server.tombstones:
                self.counters.resurrection_suppressed += 1
                return
        if message_hash in server.evicted_ids:
            self.counters.resurrections += 1
            server.evicted_ids.discard(message_hash)

        if bucket is not None:
            # Firmware storeRecoveredObject places the row in the requested bucket; duplicate
            # counters are legal because the only key is message_hash.
            counter = bucket * BUCKET_OBJECTS + 1
            assigned_bucket = bucket
        else:
            counter, assigned_bucket, _ = self._assign(server, message_hash)
            if counter is None:
                return
        if bucket is None:
            if self.opts.replay_ordering == "heard":
                # Filed where it belongs in this server's own stream, not at the tip: otherwise the
                # bucket it came from can never agree with the peer's. MODEL.md.
                placed = server.bucket_at(claimed_ms)
                if placed is not None:
                    bucket = placed
                    self.counters.replays_backfiled += 1
            if bucket is None:
                bucket = assigned_bucket
        if server.store.insert(obj, counter):
            server.held[message_hash] = counter
            server.bucket[message_hash] = bucket
            server.insert_order.append(message_hash)
            self._bump_summary(server)
            self._note_auth(server, message_hash, auth_class, state)
            self._note_held(server.index, message_hash, getattr(self, "_frame_path", "requested"))
            server.item_request_inflight.pop(message_hash, None)
            self._mark_bucket_changed(server, bucket)
            self.counters.objects_moved += 1
            sid = truncated_short_id(message_hash, self.width)
            for state in server.enum_pending_items.values():
                state["ids"].discard(sid)
            self._trim_server(server)
            self._check_collision_probe(server, bucket)
        self._drain_busy_adverts(server)

    def _retry_enum_items(self, server, peer, bucket):
        """Re-ask for still-missing IDs, twice, then give up (G10)."""
        state = server.enum_pending_items.get((peer, bucket))
        if not state or not state["ids"]:
            server.enum_pending_items.pop((peer, bucket), None)
            return
        if state["retries"] >= ENUM_ITEM_RETRIES:
            server.enum_pending_items.pop((peer, bucket), None)
            if state.get("fallback"):
                self._start_enum_pull(server, peer, bucket, state.get("salt", 0))
            return
        missing_only = getattr(self.opts, "resend_missing_only", False)
        ids = sorted(state["ids"] if missing_only else state.get("wanted", state["ids"]))
        if missing_only:
            self.counters.resend_missing_only += 1
        # The retry was historically one frame and was not charged as a new request; a fixed
        # lever makes each retry frame visible in the request counters.
        sent = self._send_item_request(
            server,
            peer,
            bucket,
            ids,
            count=self.frame_ids_per_request is not None,
        )
        if self.util_gate and not sent:
            return  # the gate retry owns it; do not register a second retry
        state["retries"] += 1
        self.counters.item_retries += 1
        self._shrink_failure(server)
        self.mesh.at(
            self.mesh.now + ENUM_RETRY_MS,
            lambda: self._retry_enum_items(server, peer, bucket),
        )

    def _check_collision_probe(self, server, bucket):
        """Close or poison a collision probe, once the requested objects have had time to land."""
        for (peer, probed), expiry in list(server.probing.items()):
            if probed != bucket:
                continue
            local = server.summary(self.root_hash, bucket, self.arm_capacity, self.width)
            target = server.peer_checksum.get((peer, bucket))
            if local is not None and target == (local.count, local.checksum):
                server.probing.pop((peer, probed), None)
                return
            if self.mesh.now >= expiry:
                server.collision_poison[bucket] = target
                server.probing.pop((peer, probed), None)
                self.counters.collision_suspected += 1
                return

    def _coded_tick(self, server):
        """Arm E: broadcast random linear combinations of one bucket, one per object."""
        if self.mesh.now > self.duration_ms:
            return
        buckets = sorted(server.buckets())
        if buckets:
            bucket = buckets[server.next_bucket % len(buckets)]
            server.next_bucket += 1
            members = sorted(server.members(bucket))
            total = len(members)
            for index in range(total):
                coeffs = self.rng.getrandbits(total) or 1
                length = 168  # one frame, coefficient header included
                self.counters.coded_frames += 1
                self.counters.coded_bytes += length
                self._send_served(
                    server,
                    "sr:coded",
                    {
                        "src": server.index,
                        "dst": None,
                        "bucket": bucket,
                        "index": index,
                        "total": total,
                        "coeffs": coeffs,
                        # Column order for the rank test. Not charged: arm E is a comparison
                        # cell, and this is the mapping the coefficient vector indexes.
                        "members": members,
                    },
                    length,
                )
        self.mesh.at(
            self.mesh.now + self.coded_interval_s * 1000.0,
            lambda: self._coded_tick(server),
        )

    def _add_coded_row(self, basis, mask):
        """Insert a GF(2) row; False if it is dependent on the rows already held."""
        rows = dict(basis)
        x = mask
        while x:
            high = x.bit_length() - 1
            if high not in rows:
                rows[high] = x
                basis.clear()
                basis.update(rows)
                return True
            x ^= rows[high]
        return False

    def _recv_coded_frame(self, node_index, payload):
        if node_index == self.authority and not self.leaderless:
            return
        source = self.servers[payload["src"]]
        bucket = payload["bucket"]
        columns = list(payload.get("members") or sorted(source.members(bucket)))
        coeffs = int(payload.get("coeffs", 0))

        def missing_rows(held):
            missing = [h for h in columns if h not in held]
            mask = 0
            for bit, h in enumerate(columns):
                if h in missing and (coeffs >> bit) & 1:
                    mask |= 1 << bit
            return missing, mask

        if node_index in self.servers:
            server = self.servers[node_index]
            missing, mask = missing_rows(server.held)
            key = (payload["src"], bucket, tuple(missing))
            basis = server.coded_basis.setdefault(key, {})
            if not self._add_coded_row(basis, mask):
                return
            if len(basis) < len(missing):
                return
            for h in missing:
                self._store_reassembled(server, h, 0, bucket=bucket)
                self.counters.coded_recovered += 1
            return
        # A bystander needs a rank of its own and files into heard_text, not a store.
        holder = self.bystander_coded.setdefault(node_index, {})
        missing, mask = missing_rows(self.heard_text[node_index])
        key = (payload["src"], bucket, tuple(missing))
        basis = holder.setdefault(key, {})
        if not self._add_coded_row(basis, mask):
            return
        if len(basis) < len(missing):
            return
        for h in missing:
            self._file_bystander(node_index, h, 0)

    def _escalate(self, server, peer_index, bucket, salt=0):
        """Arm A's failed decode falls back to arm C's directed list exchange."""
        self.counters.escalations += 1
        self.counters.decode_failures += 1
        self._start_enum_pull(server, peer_index, bucket, salt)

    def _listing_chunk_size(self):
        per_frame = max(1, min(40, (MAX_PAYLOAD - SR_ENVELOPE) // 4))
        if self.frame_ids_per_listing:
            per_frame = max(1, min(self.frame_ids_per_listing, per_frame))
        return per_frame

    def _signal_listing_too_large(self, server, requester):
        # SfppExchange.cpp:634-644: one addressed refusal instead of pages that never come.
        self._send_served(
            server,
            "sr:listing_too_large",
            {
                "src": server.index,
                "dst": requester,
                "content_class": self.content_class,
            },
            SR_ENVELOPE,
            dst=requester,
            requester=requester,
        )

    def _answer_window_listing(self, server, payload):
        """Page the shared-window short IDs; the firmware listing, not a range sketch.

        SfppExchange.cpp:600-626: page at maxShortIdsPerFrame, refuse at 256+ pages or when the
        per-requester queue would truncate (listing_too_large releases the pull, no partial).
        """
        requester = payload["src"]
        t0 = float(payload["t0_ms"])
        t1 = float(payload["t1_ms"])
        members = sorted(
            self._range_members(server, t0, t1),
            key=lambda h: (
                self.generator.objects[h].stamp_ms
                if h in self.generator.objects
                else 0
            ),
        )
        ids = [self._sid(h) for h in members]
        per_frame = self._listing_chunk_size()
        pages = (len(ids) + per_frame - 1) // per_frame
        queue_server = (
            self.text_campaign.servers[server.index]
            if getattr(self, "text_campaign", None) is not None
            else server
        )
        queued = len(queue_server.enum_tx_queues.get(requester, ()))
        if self.mvp and (pages > 255 or queued + pages > ENUM_TX_QUEUE_MAX):
            self._signal_listing_too_large(server, requester)
            return
        broadcast = self.opts.provide_transport == "broadcast"
        for start in range(0, max(1, len(ids)), per_frame):
            chunk = ids[start : start + per_frame]
            hashes = members[start : start + per_frame]
            length = SR_ENVELOPE + 4 * len(chunk)
            self.counters.enum_provides += 1
            self.counters.enum_provide_bytes += length
            self._send_served(
                server,
                "sr:enum_provide",
                {
                    "src": server.index,
                    "dst": None if broadcast else requester,
                    "window": True,
                    "t0_ms": t0,
                    "t1_ms": t1,
                    "page": start // per_frame,
                    "pages": max(1, pages),
                    "ids": chunk,
                    "hashes": hashes,
                },
                length,
                dst=None if broadcast else requester,
                requester=requester,
            )

    def _recv_enum_request(self, server, payload):
        if int(payload.get("content_class", self.content_class)) != self.content_class:
            return  # only text is archived so far
        if payload.get("window"):
            self._answer_window_listing(server, payload)
            return
        bucket = payload["bucket"]
        salt = int(payload.get("salt", 0))
        members = sorted(server.members(bucket))
        ids = [self._sid(h, salt) for h in members]
        per_frame = self._listing_chunk_size()
        pages = (len(ids) + per_frame - 1) // per_frame
        queue_server = (
            self.text_campaign.servers[server.index]
            if getattr(self, "text_campaign", None) is not None
            else server
        )
        queued = len(queue_server.enum_tx_queues.get(payload["src"], ()))
        if self.mvp and (
            pages > 255 or queued + pages > ENUM_TX_QUEUE_MAX
        ):
            # SfppExchange.cpp:600-626: 256+ pages, or a per-requester queue that would truncate.
            self._signal_listing_too_large(server, payload["src"])
            return
        for start in range(0, max(1, len(ids)), per_frame):
            chunk = ids[start : start + per_frame]
            stamp_bytes = 8 * len(chunk) if self.object_time == "stamped" else 0
            length = SR_ENVELOPE + 4 * len(chunk) + (2 if salt else 0) + stamp_bytes
            self.counters.enum_provides += 1
            self.counters.enum_provide_bytes += length
            broadcast = self.opts.provide_transport == "broadcast"
            self._send_served(
                server,
                "sr:enum_provide",
                {
                    "src": server.index,
                    "dst": None if broadcast else payload["src"],
                    "bucket": bucket,
                    "ids": chunk,
                    "hashes": [members[start + k] for k in range(len(chunk))],
                    "stamps": [
                        self.generator.objects[members[start + k]].stamp_ms
                        for k in range(len(chunk))
                    ]
                    if self.object_time == "stamped"
                    else None,
                    "salt": salt,
                },
                length,
                dst=None if broadcast else payload["src"],
                requester=payload["src"],
            )

    def _recv_window_listing_page(self, server, payload):
        """Assemble a window listing; on the last page request exactly the missing objects."""
        peer = payload["src"]
        key = (server.index, peer)
        state = self.window_listings.get(key)
        if state is None:
            return
        if (
            state["t0"] != float(payload["t0_ms"])
            or state["t1"] != float(payload["t1_ms"])
        ):
            return
        page = int(payload.get("page", 0))
        pages = int(payload.get("pages", 1))
        if page == 0:
            state["ids"] = []
            state["hashes"] = []
        state["pages"] = pages
        state["page"] = page
        state["ids"].extend(payload.get("ids") or [])
        state["hashes"].extend(payload.get("hashes") or [])
        if page + 1 < pages:
            return
        self.window_listings.pop(key, None)
        ledger = self.hole_ledgers.get(server.index)
        if ledger is not None:
            ledger.filled(self.root_hash, 0)
        entry = self.ledger_inflight.get((server.index, 0))
        if entry is not None:
            record = self.ledger_pulls.get(entry.get("pull"))
            if record is not None:
                record["rx"] = True
                record["by_peer"] = max(record["by_peer"], 1)
        self.ledger_inflight.pop((server.index, 0), None)
        local = {
            self._sid(h) for h in self._range_members(server, state["t0"], state["t1"])
        }
        wanted = []
        for sid, message_hash in zip(state["ids"], state["hashes"]):
            if message_hash in server.held or sid in local:
                continue
            wanted.append(message_hash)
        wanted = self._item_hashes_to_request(server, wanted)
        if wanted:
            self._send_item_request(
                server,
                peer,
                0,
                [self._sid(h) for h in wanted],
                extra={"window": True},
                polite=True,
            )

    def _recv_enum_provide(self, server, payload):
        """Explicit resolution: name what the peer has that we do not, and ask for exactly that.

        If the lists agree but the checksum does not, the bucket has a short-ID collision: ask for
        every object carrying the shared IDs, and suppress the bucket if that does not close it
        (enum plan review, change 5).
        """
        if self.hole_ledger:
            self._ledger_extend(server.index, payload.get("src"))
        if int(payload.get("content_class", self.content_class)) != self.content_class:
            return  # only text is archived so far
        if payload.get("window"):
            self._recv_window_listing_page(server, payload)
            return
        bucket = payload["bucket"]
        peer = payload["src"]
        salt = int(payload.get("salt", 0))
        if (peer, bucket) in server.pending_exchanges:
            self.counters.overheard_suppressed += 1
        server.pending_exchanges.pop((peer, bucket), None)
        server.failed_pulls.pop((peer, bucket), None)
        server.enum_pull_retried.discard((peer, bucket))
        if server.on_demand_bucket == bucket:
            server.on_demand_bucket = None
        self.mesh.at(self.mesh.now, lambda: self._drain_busy_adverts(server))
        local = server.summary(
            self.root_hash, bucket, self.arm_capacity, self.width, salt=salt
        )
        local_pair = (
            (local.count, local.checksum) if local is not None else (0, 0)
        )
        peer_pair = server.peer_checksum.get((peer, bucket))
        peer_ids = list(payload.get("ids") or [])
        peer_hashes = list(payload.get("hashes") or [])
        peer_stamps = list(payload.get("stamps") or [])
        for message_hash, stamp in zip(peer_hashes, peer_stamps):
            if stamp is not None and message_hash in server.held:
                self._apply_stamp(server, message_hash, int(stamp))
        self._promote_scratch(server, bucket, set(peer_ids), salt)
        local_scope = (
            server.held
            if getattr(self.opts, "bucket_mode", "local") == "local"
            else server.members(bucket)
        )
        local_ids = {self._sid(h, salt) for h in local_scope}
        missing_ids = [sid for sid in peer_ids if sid not in local_ids]
        if missing_ids:
            ids = missing_ids
            if self.item_dedupe:
                wanted_hashes = []
                wanted_ids = []
                for sid in ids:
                    pos = peer_ids.index(sid)
                    if pos >= len(peer_hashes):
                        continue
                    wanted_hashes.append(peer_hashes[pos])
                wanted_hashes = self._item_hashes_to_request(server, wanted_hashes)
                wanted_set = set(wanted_hashes)
                ids = [
                    sid
                    for sid in ids
                    if peer_ids.index(sid) < len(peer_hashes)
                    and peer_hashes[peer_ids.index(sid)] in wanted_set
                ]
                self._mark_item_requested(server, wanted_hashes)
            if not ids:
                return
            now = self.mesh.now
            for sid in ids:
                position = peer_ids.index(sid)
                if position >= len(peer_hashes):
                    continue
                age = now - self._object_time_ms(server, peer_hashes[position])
                if age <= 6 * 3600_000:
                    self.counters.chase_requests_0_6 += 1
                    self.counters.chase_bytes_0_6 += 4
                elif age <= 12 * 3600_000:
                    self.counters.chase_requests_6_12 += 1
                    self.counters.chase_bytes_6_12 += 4
                elif age <= 24 * 3600_000:
                    self.counters.chase_requests_12_24 += 1
                    self.counters.chase_bytes_12_24 += 4
                else:
                    self.counters.chase_requests_gt24 += 1
                    self.counters.chase_bytes_gt24 += 4
            sent = self._send_item_request(
                server, peer, bucket, ids, salt=salt
            )
            if self.util_gate and not sent:
                return
            server.enum_pending_items[(peer, bucket)] = {
                "ids": set(ids),
                "wanted": set(ids),
                "retries": 0,
            }
            self.mesh.at(
                self.mesh.now + ENUM_RETRY_MS,
                lambda: self._retry_enum_items(server, peer, bucket),
            )
            return
        if peer_pair is None or local_pair == peer_pair:
            return
        shared = sorted(set(peer_ids))
        if not shared:
            return
        # The lists matched by short ID but the checksum still differs: probe every object with a
        # shared short ID. The authority's by-short-ID lookup returns all of them (change 5).
        server.probing[(peer, bucket)] = self.mesh.now + ENUM_PROBE_IDLE_MS
        self.counters.collision_probes += 1
        self._send_item_request(server, peer, bucket, shared)

    def _verify(self, server, payload, bucket):
        """The gate. A checksum that closes must mean the two sets really were identical."""
        if server.members(bucket) != payload["members"]:
            self.counters.silent_losses += 1

    def _members_for_audit(self, server, bucket):
        # The whole store's membership for this bucket. Counter ranges miss recovered rows,
        # which all sit at bucket * BUCKET_OBJECTS + 1 and collide on purpose (D18).
        return server.members(bucket)

    @staticmethod
    def _members_from_counters(server, bucket):
        """Firmware buildBucketSummary's membership test: the counter's bucket range."""
        first = bucket * BUCKET_OBJECTS + 1
        last = first + BUCKET_OBJECTS - 1
        return {
            h for h, counter in server.held.items() if first <= counter <= last
        }

    def _final_audit(self):
        """Every server pair, every bucket, at rest: does checksum equality imply set equality?

        The end state, where nothing is in flight, so a disagreement here is unambiguous.
        """
        if self.opts.bucket_mode == "window":
            keys = sorted(i for i in self.servers if i not in self.absent_servers)
            mismatches = 0
            for i, a in enumerate(keys):
                for b in keys[i + 1 :]:
                    sa = self.servers[a].window_summary(
                        self.opts.window_size, self.arm_capacity, self.width
                    )
                    sb = self.servers[b].window_summary(
                        self.opts.window_size, self.arm_capacity, self.width
                    )
                    if sa is None or sb is None:
                        continue
                    if sa.checksum == sb.checksum and self.servers[a].window(
                        self.opts.window_size
                    ) != self.servers[b].window(self.opts.window_size):
                        mismatches += 1
            return mismatches
        keys = sorted(i for i in self.servers if i not in self.absent_servers)
        buckets = set()
        for server in self.servers.values():
            buckets |= server.buckets()
        agree_and_differ = 0
        for i, a in enumerate(keys):
            for b in keys[i + 1 :]:
                for bucket in buckets:
                    sa = self.servers[a].summary(
                        self.root_hash, bucket, self.arm_capacity, self.width
                    )
                    sb = self.servers[b].summary(
                        self.root_hash, bucket, self.arm_capacity, self.width
                    )
                    if sa is None or sb is None:
                        continue
                    if sa.checksum == sb.checksum and self._members_for_audit(
                        self.servers[a], bucket
                    ) != self._members_for_audit(self.servers[b], bucket):
                        agree_and_differ += 1
        return agree_and_differ

    # ---- interval and AIMD triggers ---------------------------------------------------

    def _chain_tick(self, server):
        """The chain has no bucket to seal, so its cadence is a timer. A tip is ~28 bytes."""
        if self.mesh.now > self.duration_ms:
            return
        if self._in_catch_up_window():
            self.chain.announce(self.chain.servers[server.index])
        else:
            self.counters.adverts_deferred += 1
        # SFPP-SR's announce is a fixed interval; the jitter was invented.
        self.mesh.at(
            self.mesh.now + server.interval_ms,
            lambda: self._chain_tick(server),
        )

    def _next_advert_bucket(self, server):
        """The firmware's one-bucket-per-interval rotation, or Stage 8f's newest-changed first."""
        rotation = getattr(self.opts, "advert_rotation", "round-robin")
        own = sorted(server.buckets())
        if not own:
            return None
        if rotation in ("newest", "8f"):
            changed = [
                b
                for b in own
                if server.bucket_generation.get(b, 0)
                > server.advertised_generation.get(b, 0)
            ]
            if changed:
                return max(changed)
        # The firmware walks a fixed bucket array, one slot per EnumInterval; an empty slot still
        # consumes its turn. Sparse content/time numbering has no fixed array, so walk what exists.
        if getattr(self.opts, "bucket_mode", "local") in ("local", "global"):
            slots = list(
                range(max(max(own) + 1, int(getattr(self.opts, "bucket_slots", 0) or 0)))
            )
        else:
            slots = own
        bucket = slots[server.next_bucket % len(slots)]
        server.next_bucket += 1
        return bucket

    def _tick(self, server):
        """Fixed-interval or AIMD advertising: pick a bucket and state it."""
        if self.mesh.now > self.duration_ms:
            return
        if self.advert_arm == "W":
            refused = self._advertise_whole_window(server)
            self._update_cadence(server)
            delay = (
                server.interval_ms
                * self._cadence_multiplier(server)
                * self.rng.uniform(0.8, 1.2)
            )
            if refused and self.mvp:
                delay = min(delay, ADVERT_RETRY_MS)
            self.mesh.at(self.mesh.now + delay, lambda: self._tick(server))
            return
        if self.opts.bucket_mode == "window":
            before = self.counters.objects_moved
            self._advertise_window(server)
            if self.opts.trigger == "aimd":
                if self.counters.objects_moved > before:
                    server.interval_ms = self.opts.advert_interval_s * 1000.0
                else:
                    server.interval_ms = min(
                        server.interval_ms * 1.5,
                        self.opts.advert_max_interval_s * 1000.0,
                    )
            self._update_cadence(server)
            delay = (
                server.interval_ms
                * self._cadence_multiplier(server)
                * self.rng.uniform(0.8, 1.2)
            )
            self.mesh.at(self.mesh.now + delay, lambda: self._tick(server))
            return

        bucket = self._next_advert_bucket(server)
        if bucket is not None:
            before = self.counters.objects_moved
            self._advertise(server, bucket)
            if self._in_catch_up_window():
                server.advertised_generation[bucket] = server.bucket_generation.get(bucket, 0)
            if self.opts.trigger == "aimd":
                # Probe found nothing -> back off; found something -> straight back to the floor.
                found = self.counters.objects_moved > before
                if found:
                    server.interval_ms = self.opts.advert_interval_s * 1000.0
                else:
                    server.interval_ms = min(
                        server.interval_ms * 1.5,
                        self.opts.advert_max_interval_s * 1000.0,
                    )
        self._update_cadence(server)
        delay = (
            server.interval_ms
            * self._cadence_multiplier(server)
            * self.rng.uniform(0.8, 1.2)
        )
        self.mesh.at(self.mesh.now + delay, lambda: self._tick(server))

    # ---- run --------------------------------------------------------------------------

    def _schedule_traceroutes(self):
        """Route discovery on a Poisson timer per node, to whoever it has heard of.

        What seeds next-hop routing on a quiet mesh, and not free - MODEL.md.
        """
        rate = getattr(self.opts, "traceroute_per_hour", 0.0)
        if rate <= 0:
            return
        count = self.opts.nodes
        mean_gap_ms = 3600_000.0 / rate
        for node in range(count):
            when = self.rng.expovariate(1.0 / mean_gap_ms)
            while when < self.duration_ms:

                def probe(src=node, at=when):
                    known = [
                        peer
                        for peer in self.mesh.nodes[src].nodedb
                        if peer != src and self.mesh.nodes[peer].online
                    ]
                    if known:
                        self.mesh.send_traceroute(src, self.rng.choice(known))

                self.mesh.at(when, probe)
                when += self.rng.expovariate(1.0 / mean_gap_ms)

    # ---- client hydration (R1/R2) ------------------------------------------------------

    def _schedule_manual_catchup(self):
        """Plan 6.5: N clients, kept off the air, ask one direct archive with hop limit 0."""
        if not (self.manual_catchup_0hop or self.manual_catchup_control) or not self.servers:
            return
        # Both directions must be audible, and the strongest pairs are used: the reference world
        # is directed and a link at the noise floor can be in the graph yet lose the request.
        pairs = []
        for node in range(len(self.mesh.nodes)):
            if node in self.servers or not self.mesh.nodes[node].online:
                continue
            for archive in sorted(self.servers):
                if (
                    archive in self.mesh.neighbours[node]
                    and node in self.mesh.neighbours[archive]
                ):
                    strength = min(
                        self.mesh.rssi[node][archive],
                        self.mesh.rssi[archive][node],
                    )
                    pairs.append((strength, node, archive))
        pairs.sort(key=lambda row: (-row[0], row[1], row[2]))
        candidates = []
        archive_for = {}
        for _strength, node, archive in pairs:
            if node in archive_for:
                continue
            archive_for[node] = archive
            candidates.append(node)
            if len(candidates) >= self.manual_catchup_clients:
                break
        if not candidates:
            return
        at = min(self.manual_catchup_at_ms, max(0.0, self.duration_ms - 60_000.0))
        for node in candidates:
            self.mesh.at(0.0, lambda n=node: self.mesh.take_down(n))
            self.mesh.at(
                at, lambda n=node, a=archive_for[node]: self._bring_up_manual_client(n, a)
            )
        self.manual_catchup_state["clients"] = candidates
        self.manual_catchup_state["at_ms"] = at

    def _bring_up_manual_client(self, node, archive):
        self.mesh.bring_up(node)
        if self.manual_catchup_control and not self.manual_catchup_0hop:
            return
        request_id = self.mesh.new_packet_id()
        # Sim-only: the request is an ordinary CLIENT_REQUEST; only the packet's hop limit marks
        # the 0-hop arm. The set lets the archive choose the direct reply without a wire field.
        self.manual_catchup_state.setdefault("request_ids", set()).add(request_id)
        payload = {
            "src": node,
            "dst": archive,
            "request_id": request_id,
            "broadcast": False,
            "since_s": 0,
            "max_items": CLIENT_REQUEST_MAX_ITEMS,
            "cursor": 0,
        }
        self.manual_catchup_state["requests"] += 1
        self.manual_catchup_state["airtime_ms"] += self.mesh.airtime_ms(
            CLIENT_REQUEST_BYTES
        )
        self.client_metrics["requests"] += 1
        self.client_metrics["request_bytes"] += CLIENT_REQUEST_BYTES
        self._sr_send(
            node,
            "sr:client_request",
            payload,
            CLIENT_REQUEST_BYTES,
            dst=archive,
            hop_limit=0,
            direct=True,
        )

    def _schedule_client_requests(self):
        """Ordinary nodes that return from an outage and ask an archive for what they missed.

        Presence is `--client-outages` outages per client, each drawn uniformly over 0..2× the
        mean length and spaced through the run. It is an assumption (S6), not a measured
        distribution; the bench and D7's real gaps calibrate it.
        """
        rate = float(getattr(self.opts, "client_requests_per_hour", 0.0) or 0.0)
        if rate <= 0:
            return
        fraction = float(getattr(self.opts, "client_fraction", 0.1) or 0.0)
        outage_hours = float(getattr(self.opts, "client_outage_hours", 0.0) or 0.0)
        outages = max(1, int(getattr(self.opts, "client_outages", 1) or 1))
        candidates = [i for i in range(len(self.mesh.nodes)) if i not in self.servers]
        if not candidates:
            return
        count = max(1, round(len(candidates) * fraction))
        chosen = self.rng.sample(candidates, min(count, len(candidates)))
        mean_gap = 3600_000.0 / rate
        for node in chosen:
            state = {
                "cursor": 0,
                "last_request_ms": 0.0,
                "pending_ms": None,
                "outage_until": 0.0,
            }
            self.client_requests[node] = state
            first = self.rng.expovariate(1.0 / mean_gap)
            if outage_hours > 0:
                step = self.duration_ms / (outages + 1)
                last_up = 0.0
                for k in range(outages):
                    down = 0.0 if k == 0 else k * step
                    until = min(
                        self.duration_ms,
                        down + self.rng.uniform(0.0, 2.0 * outage_hours) * 3600_000.0,
                    )
                    state["outage_until"] = until
                    state["last_request_ms"] = down
                    self.client_metrics["outages"] += 1
                    self.mesh.at(down, lambda n=node: self.mesh.take_down(n))
                    self.mesh.at(until, lambda n=node: self.mesh.bring_up(n))
                    last_up = max(last_up, until)
                first = last_up + first
            self.mesh.at(first, lambda n=node: self._client_request(n))

    def _nearest_archive(self, node):
        hops = self.mesh.hops_from([node])
        peers = [i for i in self.servers if i != node]
        if not peers:
            return None
        return min(peers, key=lambda i: (hops.get(i, 10**6), i))

    # ---- channel-B client catch-up sessions -------------------------------------------

    def _b_session_archive(self, node):
        """The strongest archive one B hop away in both directions, or None."""
        if node in self.servers or node not in range(len(self.mesh.nodes)):
            return None
        if not self.mesh.nodes[node].online or not self.mesh.b_neighbours:
            return None
        peers = [
            a for a in self.mesh.archive_indexes
            if node in self.mesh.b_neighbours[a]
            and a in self.mesh.b_neighbours[node]
        ]
        if not peers:
            return None
        if self.second_channel_gap_pull:
            advertised = [a for a in peers if (node, a) in self.b_gap_adverts]
            if advertised:
                peers = advertised
        return min(peers, key=lambda a: (-self.mesh.rssi[a][node], a))

    def _schedule_b_client_sessions(self):
        """Stagger one periodic session per eligible client through the first interval."""
        for node in range(len(self.mesh.nodes)):
            if self._b_session_archive(node) is None:
                continue
            offset = (
                ((node * 2654435761) % 1000) / 1000.0
                * self.second_channel_session_interval_ms
            )
            self.mesh.at(offset, lambda n=node: self._b_session_tick(n))

    def _b_session_tick(self, node):
        if self.mesh.now > self.duration_ms:
            return
        if node not in self.b_sessions:
            self._begin_b_session(node, reason="timer")
        self.mesh.at(
            self.mesh.now + self.second_channel_session_interval_ms,
            lambda: self._b_session_tick(node),
        )

    def _begin_b_session(self, node, reason="timer", cursor=0):
        """Leave A, pull the window from one B-hop archive, and return on completion or the cap."""
        if not self.second_channel_client_sessions:
            return False
        if node in self.b_sessions or self.mesh.now > self.duration_ms:
            return False
        archive = self._b_session_archive(node)
        if archive is None:
            return False
        gap_ids = self._client_gap_ids(node, archive)
        until = self.mesh.now + self.second_channel_session_cap_ms
        state = {
            "start_ms": self.mesh.now,
            "until_ms": until,
            "archive": archive,
            "request_id": None,
            "cursor": cursor,
            "reason": reason,
            "expected": 0,
            "received": 0,
            "done_pages": bool(gap_ids),
            "gap_ids": gap_ids,
        }
        if gap_ids:
            self.b_gap_sessions += 1
        self.mesh.away_on_a(node, until)
        self._b_request_ms[node] = self.mesh.now
        self.b_sessions[node] = state
        self.b_session_count += 1
        self.b_session_starts.append(self.mesh.now)
        self.b_last_session_start = self.mesh.now
        self.b_last_session_start_by_node[node] = self.mesh.now
        self.mesh.at(until, lambda n=node, s=state: self._b_session_cap(n, s))
        self._b_session_request(node, state)
        return True

    def _b_session_request(self, node, state):
        if self.b_sessions.get(node) is not state:
            return
        archive = state["archive"]
        request_id = self.mesh.new_packet_id()
        state["request_id"] = request_id
        gap_ids = state.get("gap_ids")
        if gap_ids:
            # The gap-targeted pull: name only the short IDs this client lacks.
            payload = {
                "src": node,
                "dst": archive,
                "ids": list(gap_ids),
                "bucket": None,
                "window": True,
                "salt": 0,
                "request_id": request_id,
                "content_class": self.content_class,
            }
            length = SR_ENVELOPE + 4 * len(gap_ids) + 2
            state["expected"] = len(gap_ids)
            state["done_pages"] = True
            self._sr_send(
                node,
                "sr:item_request",
                payload,
                length,
                dst=archive,
                hop_limit=1,
            )
            return
        payload = {
            "src": node,
            "dst": archive,
            "request_id": request_id,
            "broadcast": False,
            "since_s": 0,
            "max_items": CLIENT_REQUEST_MAX_ITEMS,
            "cursor": int(state.get("cursor", 0)),
        }
        self._sr_send(
            node,
            "sr:client_request",
            payload,
            CLIENT_REQUEST_BYTES,
            dst=archive,
            hop_limit=1,
        )

    def _b_session_cap(self, node, state):
        if self.b_sessions.get(node) is not state:
            return
        self._end_b_session(node)

    def _end_b_session(self, node):
        state = self.b_sessions.pop(node, None)
        if state is None:
            return
        self.mesh.return_to_a(node)
        state["end_ms"] = self.mesh.now

    def _b_session_maybe_end(self, node):
        state = self.b_sessions.get(node)
        if state is None or not state.get("done_pages"):
            return
        if state.get("received", 0) >= state.get("expected", 0):
            self._end_b_session(node)

    def _recv_b_session_done(self, node, payload):
        state = self.b_sessions.get(node)
        if state is None or payload is None:
            return
        request_id = int(payload.get("request_id", 0) or 0)
        if request_id and state.get("request_id") not in (None, request_id):
            return
        retry = float(payload.get("retry_after_s", 0) or 0)
        if retry > 0:
            self.mesh.at(
                self.mesh.now + retry * 1000.0,
                lambda: self._b_session_request(node, state),
            )
            return
        state["expected"] += int(payload.get("served", 0) or 0)
        remaining = int(payload.get("remaining", 0) or 0)
        if remaining > 0:
            state["cursor"] = int(payload.get("cursor", 0) or 0)
            self.mesh.at(
                self.mesh.now + CLIENT_REQUEST_PAGE_DELAY_MS,
                lambda: self._b_session_request(node, state),
            )
            return
        state["done_pages"] = True
        self._b_session_maybe_end(node)

    def _client_gap_ids(self, node, archive):
        """Short IDs the last advert from this archive shows the client lacks."""
        if not self.second_channel_gap_pull:
            return None
        advert = self.b_gap_adverts.get((node, archive))
        if not advert or not advert.get("whole_window"):
            return None
        sketch = advert.get("sketch")
        if sketch is None or getattr(sketch, "collisions", 0):
            return None
        from .sketchindex import BucketSummary

        capacity = int(advert.get("c", 48))
        t0 = float(advert.get("t0", 0) or 0) * 1000.0
        t1 = float(advert.get("t1", 0) or 0) * 1000.0
        local = BucketSummary(capacity)
        held = set()
        for message_hash in self.heard_text[node]:
            sid = self._sid(message_hash)
            held.add(sid)
            obj = self.generator.objects.get(message_hash)
            if obj is None:
                continue
            stamp = (
                obj.stamp_ms
                if self.object_time == "stamped" and obj.stamp_ms is not None
                else obj.rx_time
            )
            if t0 <= stamp <= t1:
                local.add(sid, self._checksum(message_hash))
        difference = local.difference(sketch.sketch())
        if difference is None:
            return None
        wanted = sorted(sid for sid in difference if sid not in held)
        return wanted or None

    def _recv_b_session_not_held(self, node, payload):
        state = self.b_sessions.get(node)
        if state is None or not state.get("gap_ids"):
            return
        state["expected"] = max(
            0, state.get("expected", 0) - len(payload.get("ids") or ())
        )
        self._b_session_maybe_end(node)

    def _maybe_gap_session(self, node, payload):
        """An advert heard on A that shows items this client lacks starts a B session."""
        if not self.second_channel_client_sessions:
            return
        if payload is None or node in self.b_sessions:
            return
        if self._b_session_archive(node) is None:
            return
        last = self.b_last_session_start_by_node.get(node, -1.0e18)
        if self.mesh.now - last < self.second_channel_session_interval_ms:
            return
        gap = False
        if payload.get("whole_window"):
            t0 = float(payload.get("t0", 0) or 0) * 1000.0
            t1 = float(payload.get("t1", 0) or 0) * 1000.0
            count = int(payload.get("count", 0) or 0)
            held = 0
            for message_hash in self.heard_text[node]:
                obj = self.generator.objects.get(message_hash)
                if obj is not None and t0 <= obj.rx_time <= t1:
                    held += 1
            gap = held < count
        elif payload.get("members"):
            gap = any(
                message_hash not in self.heard_text[node]
                for message_hash in payload["members"]
            )
        if gap:
            self._begin_b_session(node, reason="gap")

    def _client_request(self, node):
        state = self.client_requests.get(node)
        if state is None or not self.mesh.nodes[node].online:
            self.mesh.at(self.mesh.now + 10_000.0, lambda: self._client_request(node))
            return
        archive = self._nearest_archive(node)
        if archive is None:
            self.counters.client_requests_no_archive += 1
            return
        selection = getattr(self.opts, "client_request_selection", "nearest")
        request_id = self.mesh.new_packet_id()
        state["request_id"] = request_id
        payload = {
            "src": node,
            "dst": archive if selection == "nearest" else None,
            "request_id": request_id,
            "broadcast": selection != "nearest",
            "since_s": int(state["last_request_ms"] / 1000.0),
            "max_items": CLIENT_REQUEST_MAX_ITEMS,
            "cursor": state["cursor"],
        }
        length = CLIENT_REQUEST_BYTES
        if state["cursor"] == 0:
            since = float(state["last_request_ms"])
            reachable = set()
            for other in self.servers.values():
                if other.index not in self.absent_servers:
                    reachable.update(
                        h
                        for h in other.held
                        if self.generator.objects[h].rx_time >= since
                    )
            for old in self.client_sessions:
                if old["client"] == node and "end_ms" not in old:
                    old["end_ms"] = self.mesh.now
            self.client_sessions.append(
                {
                    "client": node,
                    "start_ms": self.mesh.now,
                    "missing": reachable - set(self.heard_text[node]),
                    "held": {},
                }
            )
        state["pending_ms"] = self.mesh.now
        self.client_metrics["requests"] += 1
        self.client_metrics["request_bytes"] += length
        self._sr_send(
            node,
            "sr:client_request",
            payload,
            length,
            dst=archive if selection == "nearest" else None,
        )
        delay = self.rng.expovariate(
            1.0 / (3600_000.0 / max(0.01, float(getattr(self.opts, "client_requests_per_hour", 1.0))))
        )
        self.mesh.at(self.mesh.now + delay, lambda: self._client_request(node))

    def _recv_client_request(self, server, payload):
        if payload.get("broadcast") and getattr(
            self.opts, "client_request_selection", "nearest"
        ) == "claim":
            request_id = int(payload.get("request_id", 0))
            backoff = ((server.index * 2654435761) ^ request_id) % 8000
            self.mesh.at(
                self.mesh.now + float(backoff),
                lambda: self._maybe_claim(server, payload, request_id),
            )
            return
        if payload.get("broadcast"):
            # A broadcast request without the claim rule can be answered twice; count it.
            self.counters.duplicate_serves += 1
        self._serve_client_request(server, payload)

    def _maybe_claim(self, server, payload, request_id):
        if request_id in self.claimed_requests:
            self.counters.claim_suppressed += 1
            return
        self.claimed_requests.add(request_id)
        self.counters.claims += 1
        length = SR_ENVELOPE + 8
        self._sr_send(
            server.index,
            "sr:request_done",
            {
                "src": server.index,
                "dst": payload["src"],
                "claim": True,
                "request_id": request_id,
                "served": 0,
                "remaining": 0,
                "cursor": 0,
            },
            length,
            dst=payload["src"],
        )
        self._serve_client_request(server, payload)

    def _send_request_done(
        self,
        server,
        requester,
        request,
        served,
        deferred,
        remaining,
        cursor,
        retry,
        hop_limit=None,
        manual=False,
    ):
        if manual:
            self.manual_catchup_state["airtime_ms"] += self.mesh.airtime_ms(
                SR_ENVELOPE + 8
            )
        self._sr_send(
            server.index,
            "sr:request_done",
            {
                "src": server.index,
                "dst": requester,
                "request_id": request.get("request_id"),
                "served": served,
                "deferred": deferred,
                "remaining": remaining,
                "cursor": cursor,
                "retry_after_s": retry,
            },
            SR_ENVELOPE + 8,
            dst=requester,
            hop_limit=hop_limit,
        )

    def _serve_client_request(self, server, payload):
        """Page the window, newest first; the client dedups what it already holds.

        CLIENT_REQUEST's since_s/max_items/cursor and REQUEST_DONE's served/deferred/remaining/
        cursor/retry_after_s are the landed wire (SketchWire.cpp:414-507 at c385a3274).
        """
        requester = payload["src"]
        since = float(payload.get("since_s", 0)) * 1000.0
        items = [
            h
            for h in server.held
            if self.generator.objects[h].rx_time >= since
        ]
        items.sort(
            key=lambda h: self.generator.objects[h].rx_time, reverse=True
        )
        cursor = max(0, int(payload.get("cursor", 0)))
        limit = min(
            self.client_page_cap,
            int(payload.get("max_items", 0)) or self.client_page_cap,
        )
        # A full client lane is a busy answer: nothing is queued, and the client retries.
        if (
            self.client_lane is not None
            and len(server.lane_times["client"]) >= self.client_lane
        ):
            self._send_request_done(
                server,
                requester,
                payload,
                0,
                0,
                max(0, len(items) - cursor),
                cursor,
                max(1, int(SERVE_WINDOW_MS / 1000.0)),
            )
            return
        page = items[cursor : cursor + limit]
        manual = payload.get("request_id") in self.manual_catchup_state.get(
            "request_ids", ()
        )
        hop = 0 if manual else None
        before_frames = self.counters.frames_sent
        if manual:
            clients = set(self.manual_catchup_state.get("clients") or ())
            for node in range(len(self.mesh.nodes)):
                if (
                    node in self.servers
                    or node in clients
                    or not self.mesh.nodes[node].online
                ):
                    continue
                for message_hash in page:
                    if message_hash not in self.heard_text[node]:
                        self.manual_catchup_state["missing"].add((node, message_hash))
            self.manual_catchup_state["served_objects"].update(page)
        served = 0
        deferred = 0
        for message_hash in page:
            decision = self._serve_once_decision(
                server, self._sid(message_hash), 0, requester
            )
            if decision == "skip":
                deferred += 1
                continue
            self._send_object(
                server,
                requester,
                message_hash,
                lane="client",
                hop_limit=hop,
                direct=manual,
            )
            served += 1
        if manual:
            self.manual_catchup_state["frames"] += (
                self.counters.frames_sent - before_frames
            )
        remaining = max(0, len(items) - cursor - len(page))
        retry = max(1, int(self.serve_cooldown_ms / 1000.0)) if deferred else 0
        self._send_request_done(
            server,
            requester,
            payload,
            served,
            deferred,
            remaining,
            cursor + len(page),
            retry,
            hop_limit=hop,
            manual=manual,
        )

    def _recv_request_done(self, node, payload):
        if "ids" in payload:
            # SfppExchange.cpp:303-307: an older archive sent the placeholder for both refusals.
            server = self.servers.get(node.index)
            if server is not None:
                self._recv_not_held(server, payload)
            return
        if (
            not payload.get("claim")
            and payload.get("served") is None
            and payload.get("remaining") is None
        ):
            server = self.servers.get(node.index)
            if server is not None:
                self._recv_listing_too_large(server, payload)
            return
        if payload.get("claim"):
            self.claimed_requests.add(int(payload.get("request_id", 0)))
            return
        state = self.client_requests.get(node.index)
        if state is None:
            return
        request_id = int(payload.get("request_id", 0) or 0)
        if request_id and state.get("request_id") not in (None, request_id):
            return
        retry = float(payload.get("retry_after_s", 0) or 0)
        if retry > 0:
            # Deferred by serve-once or the lane: ask for the same page again later.
            self.mesh.at(
                self.mesh.now + retry * 1000.0,
                lambda: self._client_request(node.index),
            )
            return
        if payload.get("remaining", 0) > 0:
            state["cursor"] = int(payload.get("cursor", 0))
            self.mesh.at(
                self.mesh.now + CLIENT_REQUEST_PAGE_DELAY_MS,
                lambda: self._client_request(node.index),
            )
        else:
            state["cursor"] = 0
            state["last_request_ms"] = self.mesh.now

    def _client_m23(self):
        rows = []
        for session in self.client_sessions:
            missing = session["missing"]
            held = session["held"]
            waits = sorted(
                held[h] - session["start_ms"]
                for h in missing
                if h in held and held[h] >= session["start_ms"]
            )
            size = len(missing)
            entry = {"client": session["client"], "missing": size, "held": len(waits)}
            import math

            for label, share in (
                ("tau_50_s", 0.5),
                ("tau_90_s", 0.9),
                ("tau_100_s", 1.0),
            ):
                need = math.ceil(share * size - 1e-9)
                entry[label] = (
                    round(waits[need - 1] / 1000.0, 1)
                    if size and len(waits) >= need
                    else None
                )
            entry["completeness"] = (
                round(len(waits) / size, 4) if size else None
            )
            rows.append(entry)
        if not rows:
            return None
        taus = [r["tau_90_s"] for r in rows if r["tau_90_s"] is not None]
        comps = [r["completeness"] for r in rows if r["completeness"] is not None]
        nonempty = [r for r in rows if r["missing"] > 0]
        missing_pairs = sum(r["missing"] for r in rows)
        held_pairs = sum(r["held"] for r in rows)
        reaching = {
            share: sum(1 for r in nonempty if r[f"tau_{share}_s"] is not None)
            for share in (50, 90, 100)
        }
        censored = sum(1 for r in nonempty if r["tau_90_s"] is None)
        tau90 = round(sum(taus) / len(taus), 1) if taus else None
        out = {
            "sessions": len(rows),
            "sessions_total": len(rows),
            "sessions_nonempty": len(nonempty),
            "missing_pairs": missing_pairs,
            "held_pairs": held_pairs,
            "sessions_reaching_50": reaching[50],
            "sessions_reaching_90": reaching[90],
            "sessions_reaching_100": reaching[100],
            "censored_sessions": censored,
            "tau90_s": tau90,
            "completeness": round(sum(comps) / len(comps), 4) if comps else None,
            "completeness_denominator": len(comps),
            "completeness_all_pairs": (
                round(held_pairs / missing_pairs, 4) if missing_pairs else None
            ),
            "tau90_summary": (
                f"{tau90} s ({reaching[90]}/{len(nonempty)} non-empty; "
                f"{censored} censored)"
            ),
        }
        for share in (50, 90, 100):
            key = f"tau{share}_s"
            values = [r[f"tau_{share}_s"] for r in rows
                      if r[f"tau_{share}_s"] is not None]
            out[key] = round(sum(values) / len(values), 1) if values else None
            out[f"tau{share}_denominator"] = len(values)
            out[f"tau_{share}_denominator"] = len(values)
        return out

    def _manual_catchup_report(self):
        if not (self.manual_catchup_0hop or self.manual_catchup_control):
            return None
        state = self.manual_catchup_state
        return {
            "clients": list(state.get("clients") or []),
            "requests": state["requests"],
            "served_frames": state["frames"],
            "served_objects": len(state["served_objects"]),
            "neighbours_filed": len(state["filed"]),
            "holes_closed": state["closed"],
            "airtime_s": round(state["airtime_ms"] / 1000.0, 1),
        }

    def _client_report(self):
        latencies = sorted(self.client_metrics["recovered_latency_ms"])

        def pct(p):
            if not latencies:
                return None
            return round(latencies[min(len(latencies) - 1, int(p / 100.0 * len(latencies)))], 1)

        return {
            "requests": self.client_metrics["requests"],
            "recovered": self.client_metrics["recovered"],
            "recovery_rate": (
                round(self.client_metrics["recovered"] / self.client_metrics["requests"], 4)
                if self.client_metrics["requests"]
                else None
            ),
            "latency_p50_ms": pct(50),
            "latency_p90_ms": pct(90),
            "request_bytes": self.client_metrics["request_bytes"],
            "reply_bytes": self.client_metrics["reply_bytes"],
            "outages": self.client_metrics["outages"],
            "client_requests_no_archive": self.counters.client_requests_no_archive,
            "liar_archives": sum(1 for server in self.servers.values() if server.liar),
            "claims": self.counters.claims,
            "claim_suppressed": self.counters.claim_suppressed,
            "placement_error_p50_ms": (
                round(sorted(self.client_metrics["placement_error_ms"])[len(self.client_metrics["placement_error_ms"]) // 2], 1)
                if self.client_metrics["placement_error_ms"]
                else None
            ),
            "recovered_marker": self._recovered_marker_report(),
            "m23": self._client_m23(),
        }

    def _recovered_marker_report(self):
        deliveries = self.recovered_deliveries
        if not deliveries:
            return None
        ages = sorted(d["age_s"] for d in deliveries)
        verified = sum(1 for d in deliveries if d["origin_verified"])
        return {
            "deliveries": len(deliveries),
            "age_p50_s": ages[len(ages) // 2],
            "age_p90_s": ages[min(len(ages) - 1, int(0.9 * len(ages)))],
            "origin_verified_share": round(verified / len(deliveries), 4),
            "archives": len({d["archive"] for d in deliveries if d["archive"] is not None}),
        }

    def _schedule_admin_sessions(self):
        """Can an operator actually administer a node this far away?

        A round trip that has to complete, not a broadcast some nodes may miss - MODEL.md.
        """
        rate = getattr(self.opts, "admin_probes_per_hour", 0.0)
        if rate <= 0:
            return
        max_hops = int(getattr(self.opts, "admin_max_hops", 5))
        # A session is one thing the operator wanted; an attempt is one request on the air.
        # The difference is how often a change needs pressing again.
        self.admin_sessions = {h: 0 for h in range(1, max_hops + 1)}
        self.admin_attempts = {h: 0 for h in range(1, max_hops + 1)}
        self.admin_delivered = {h: 0 for h in range(1, max_hops + 1)}
        self.admin_completed = {h: 0 for h in range(1, max_hops + 1)}
        # Why the session ended the way it did, counted once per session on its FINAL attempt. A
        # session that failed twice and worked on the third is a success, not two failures.
        self.admin_failure = {
            h: {"request_lost": 0, "reply_lost": 0} for h in range(1, max_hops + 1)
        }
        # Which attempt carried it. All in slot 1 means retries are dead weight; a tail means they
        # are doing the work, and that is the argument for the operator pressing it again.
        self.admin_on_attempt = {h: {} for h in range(1, max_hops + 1)}
        # Topological distance from every node, once: which node sits n hops away is a property of
        # the mesh, not of what has been heard.
        self._admin_targets = {}
        for src in range(self.opts.nodes):
            byhop = {}
            for peer, hops in self.mesh.hops_from([src]).items():
                if peer != src and 1 <= hops <= max_hops:
                    byhop.setdefault(hops, []).append(peer)
            self._admin_targets[src] = byhop

        mean_gap_ms = 3600_000.0 / rate
        when = self.rng.expovariate(1.0 / mean_gap_ms)
        while when < self.duration_ms:

            def probe(at=when):
                src = self.rng.randrange(self.opts.nodes)
                byhop = self._admin_targets.get(src) or {}
                if not byhop:
                    return
                hops = self.rng.choice(sorted(byhop))
                target = self.rng.choice(byhop[hops])
                self._admin_session(src, target, hops)

            self.mesh.at(when, probe)
            when += self.rng.expovariate(1.0 / mean_gap_ms)

    def _admin_session(self, src, target, hops, attempt=1):
        """One request out, one reply back, retried until the operator gives up.

        The round trip must land inside the firmware's own window; failure is per session - MODEL.md.
        """
        if attempt == 1:
            self.admin_sessions[hops] += 1
        self.admin_attempts[hops] += 1
        limit = int(getattr(self.opts, "admin_attempts", ADMIN_DEFAULT_ATTEMPTS))
        last = attempt >= limit

        def retry_or_fail(reason):
            if last:
                self.admin_failure[hops][reason] += 1
            else:
                # A person does not retry instantly. One session window is the natural spacing:
                # it is how long they would wait before deciding nothing happened.
                self.mesh.at(
                    self.mesh.now + ADMIN_SESSION_TIMEOUT_MS,
                    lambda: self._admin_session(src, target, hops, attempt + 1),
                )

        request = self.mesh.originate(
            src,
            M.ADMIN_PORTNUM,
            ADMIN_REQUEST_BYTES,
            kind="admin",
            destination=target,
            want_ack=True,
            pki=True,
            # Admin authorisation is config.security.admin_key[3] in SecurityConfig, separate
            # from NodeDB, so an authorised operator's key is never the thing in question here.
            assume_key=True,
        )
        if request is None:
            # Only an offline source reaches this, which is the operator's own radio and not a hop.
            retry_or_fail("request_lost")
            return
        request_id = request.id
        started = self.mesh.now

        def on_arrival():
            if request_id not in self.mesh.nodes[target].seen:
                retry_or_fail("request_lost")
                return
            self.admin_delivered[hops] += 1
            reply = self.mesh.originate(
                target,
                M.ADMIN_PORTNUM,
                ADMIN_REPLY_BYTES,
                kind="admin",
                destination=src,
                want_ack=True,
                pki=True,
                request_id=request_id,
                # The target has just decrypted a PKI packet from the source, so it holds that key
                # whichever tier answered, and an admin response carries no passkey to check.
                assume_key=True,
            )
            if reply is None:
                # Only an offline target reaches this now, which is a lost reply and not a key.
                retry_or_fail("reply_lost")
                return
            reply_id = reply.id

            def on_return():
                seen = reply_id in self.mesh.nodes[src].seen
                # Inside the firmware's window, or the slot has expired and the answer is refused.
                in_window = (self.mesh.now - started) <= ADMIN_SESSION_TIMEOUT_MS
                if seen and in_window:
                    self.admin_completed[hops] += 1
                    counts = self.admin_on_attempt[hops]
                    counts[attempt] = counts.get(attempt, 0) + 1
                else:
                    retry_or_fail("reply_lost")

            # Give the reply the same budget the request had before judging it.
            self.mesh.at(self.mesh.now + ADMIN_LEG_TIMEOUT_MS, on_return)

        self.mesh.at(self.mesh.now + ADMIN_LEG_TIMEOUT_MS, on_arrival)

    def _admin_report(self):
        """Whether an operator can configure a node this far away, and when not, why not.

        Rates are per session, not per request on the air - MODEL.md.
        """
        if not getattr(self, "admin_sessions", None):
            return None
        out = {}
        for hops in sorted(self.admin_sessions):
            sessions = self.admin_sessions[hops]
            done = self.admin_completed[hops]
            tries = self.admin_attempts[hops]
            reasons = self.admin_failure[hops]
            failed = sum(reasons.values())
            # A session that starts in the last attempts x leg timeout cannot finish inside the
            # run: censored by the run end, not a lost reply. Keep it out of the failure rates.
            unfinished = sessions - done - failed
            scored = sessions - unfinished
            out[str(hops)] = {
                "sessions": sessions,
                "requests_sent": tries,
                "attempts_per_session": (
                    round(tries / sessions, 2) if sessions else None
                ),
                "request_delivered": self.admin_delivered[hops],
                "session_completed": done,
                # What the operator experiences: did the change take, within the attempts they made.
                "success_rate": round(done / scored, 4) if scored else None,
                # Which attempt carried it. Everything in "1" means the retries are dead weight.
                "completed_on_attempt": {
                    str(k): v for k, v in sorted(self.admin_on_attempt[hops].items())
                },
                # Once per failed session, on its last attempt, by the leg that did not land.
                "failed_because": dict(reasons),
                "failed": failed,
                "unfinished": unfinished,
            }
        return out

    def _start_util_sampling(self, interval_ms=10000.0):
        """Every node's channel utilisation, on a cadence, for the run's own mean.

        Half the firmware's window, and air-util-TX beside it as a different measurement - MODEL.md.
        Sample in the middle of each 10 s bucket, not on its boundary. AirTime::channelUtilizationPercent
        reads the raw sum of the six-bucket ring including the partly filled current bucket (firmware
        airtime.cpp:163-169; telemetry arrives at an arbitrary phase), so a steady busy fraction reads
        11/12 of the true 60 s mean on average; a boundary read after rotation sees only 5/6. The same
        phase also gives utilizationTXPercent its firmware average: current partial minute plus 59 full
        minutes = 119/120 of the hour instead of sampling every minute boundary at 59/60.
        """
        self._util_samples = [[] for _ in self.mesh.nodes]
        self._tx_util_samples = [[] for _ in self.mesh.nodes]
        self._util_breakdown_samples = [[] for _ in self.mesh.nodes]

        def tick():
            if self.mesh.now > self.duration_ms:
                return
            for index, node in enumerate(self.mesh.nodes):
                self._util_samples[index].append(
                    node.channel_utilization_percent(self.mesh.now)
                )
                self._tx_util_samples[index].append(
                    node.utilization_tx_percent(self.mesh.now)
                )
                self._util_breakdown_samples[index].append(
                    node.channel_utilization_breakdown(self.mesh.now)
                )
            self.mesh.at(self.mesh.now + interval_ms, tick)

        self.mesh.at(interval_ms / 2.0, tick)

    def _start_counter_sampling(self):
        """Read the cumulative counters at each bin boundary, so a per-bin figure is a difference.

        On a timer, not per event, and utilisation with them because its ring is sixty seconds.
        """
        if not self.bin_ms:
            return

        def sample():
            utils = sorted(
                node.channel_utilization_percent(self.mesh.now) for node in self.mesh.nodes
            )
            self.counter_samples.append(
                {
                    "hours": round(self.mesh.now / 3600_000.0, 3),
                    "transmissions": self.mesh.stats["transmissions"],
                    "receptions": self.mesh.stats["receptions"],
                    "lost_to_collision": self.mesh.stats["lost_to_collision"],
                    "lost_to_phy": self.mesh.stats.get("lost_to_phy", 0),
                    "queue_drops": self.mesh.stats["queue_drops"],
                    "airtime_ms": self.mesh.stats["airtime_ms"],
                    # The percentage a device reports, as a distribution. p90 rather than the mean
                    # because a mesh is busy where its busiest nodes are.
                    "chutil_median": round(utils[len(utils) // 2], 2) if utils else 0.0,
                    "chutil_p90": (
                        round(utils[min(len(utils) - 1, int(0.9 * len(utils)))], 2)
                        if utils
                        else 0.0
                    ),
                    "chutil_max": round(utils[-1], 2) if utils else 0.0,
                }
            )
            # The estimator's own view, summed so the report can divide it back to a mean, and
            # scaled because that is the array the recommendation walk reads.
            for node in self.mesh.nodes:
                scaling = node.hop_scaling
                if scaling is None:
                    continue
                total = self.hop_hist_sums.setdefault(
                    node.index, [0.0] * len(scaling.last_scaled_per_hop)
                )
                for hop, count in enumerate(scaling.last_scaled_per_hop):
                    total[hop] += count
                self.hop_hist_samples[node.index] = (
                    self.hop_hist_samples.get(node.index, 0) + 1
                )
            if self.mesh.now + self.bin_ms <= self.duration_ms:
                self.mesh.at(self.mesh.now + self.bin_ms, sample)

        # One at zero so the first bin has a floor to difference against.
        self.mesh.at(0.0, sample)

    def _enable_trace(self, path, every_s=300.0):
        """Opt-in event trace for pictures, off unless SFPP_TRACE_OUT names a file. One JSON per line.

        Records every store-and-forward transmission on air (relays included), archives going down
        and coming back, and every `every_s` of sim time each archive's held count and what it is
        missing against the union of all archives. It changes nothing the run computes.
        """
        import json as _json

        out = open(path, "w", buffering=1)
        write = lambda row: out.write(_json.dumps(row, separators=(",", ":")) + "\n")
        write({"e": "meta", "nodes": len(self.mesh.nodes), "archives": sorted(self.servers),
               "duration_ms": self.duration_ms, "every_s": every_s})
        mesh = self.mesh
        deliver = mesh._deliver

        def traced(tx):
            kind = getattr(tx.packet, "kind", None)
            if kind and str(kind).startswith("sr:"):
                write({"e": "tx", "t": round(tx.start, 1), "end": round(tx.end, 1), "node": tx.tx_node,
                       "kind": kind, "len": tx.packet.length})
            return deliver(tx)

        mesh._deliver = traced
        take_down, bring_up = mesh.take_down, mesh.bring_up

        def down(node, *a, **k):
            write({"e": "down", "t": round(mesh.now, 1), "node": node})
            return take_down(node, *a, **k)

        def up(node, *a, **k):
            write({"e": "up", "t": round(mesh.now, 1), "node": node})
            return bring_up(node, *a, **k)

        mesh.take_down, mesh.bring_up = down, up

        def snapshot():
            union = set()
            for server in self.servers.values():
                union.update(server.held)
            write({"e": "held", "t": round(mesh.now, 1), "union": len(union),
                   "held": {str(i): len(srv.held) for i, srv in self.servers.items()},
                   "missing": {str(i): len(union.difference(srv.held)) for i, srv in self.servers.items()},
                   "absent": sorted(self.absent_servers)})
            if mesh.now + every_s * 1000.0 <= self.duration_ms:
                mesh.at(mesh.now + every_s * 1000.0, snapshot)

        mesh.at(0.0, snapshot)

    def world_identity(self):
        """The name and content hash of the world this run stood on, for the report."""
        path = getattr(self.opts, "topology_file", None)
        if path:
            try:
                data = Path(path).read_bytes()
            except OSError:
                return {"name": Path(path).stem, "path": str(path), "sha256": None}
            return {
                "name": RW.NAME if RW.is_reference(path) else f"topology:{Path(path).stem}",
                "path": str(path),
                "sha256": hashlib.sha256(data).hexdigest(),
            }
        if self.scenario is not None:
            return {"name": self.scenario.name, "path": None, "sha256": None}
        return {"name": f"generated:{getattr(self.opts, 'topology', 'uniform')}", "path": None, "sha256": None}

    def _work_counters(self):
        holes = quarantined = 0
        for ledger in self.hole_ledgers.values():
            holes += len(ledger.holes)
            quarantined += sum(
                1 for hole in ledger.holes if getattr(hole, "state", None) == "quarantined"
            )
        return {
            "events": self.mesh.events_processed,
            "ledger_ticks": self._ledger_ticks,
            "settle_calls": self._settle_calls,
            "summaries": self._settle_summaries,
            "holes": holes,
            "quarantined": quarantined,
        }

    def _origin_accounting_report(self):
        """The exact origin ledgers: offered, transmitted, rebroadcast, airtime and gateway heard."""
        offered = self._oa_offered
        replay_rows = [
            dict(row) for _, row in sorted(self._oa_replay_rows.items())
        ]
        suppressed = {}
        for row in replay_rows:
            if not row.get("composed"):
                reason = row.get("refusal_reason") or "unknown"
                suppressed[reason] = suppressed.get(reason, 0) + 1
        offered_out = {
            "total": offered["total"],
            "by_origin": dict(offered["by_origin"]),
            "by_origin_kind": {
                origin: dict(kinds)
                for origin, kinds in offered["by_origin_kind"].items()
            },
            "by_source": dict(offered["by_source"]),
            "attempted": len(replay_rows),
            "composed": sum(1 for row in replay_rows if row.get("composed")),
            "suppressed_by_reason": suppressed,
            "replay_rows": replay_rows,
            "replay": {
                "total": self._oa_replay_offered["total"],
                "by_origin": dict(self._oa_replay_offered["by_origin"]),
                "by_origin_kind": {
                    origin: dict(kinds)
                    for origin, kinds in self._oa_replay_offered["by_origin_kind"].items()
                },
                "by_source": dict(self._oa_replay_offered["by_source"]),
                "attempted": len(replay_rows),
                "composed": sum(1 for row in replay_rows if row.get("composed")),
                "suppressed": sum(1 for row in replay_rows if not row.get("composed")),
                "suppressed_by_reason": suppressed,
            },
            "generated": {
                "total": self._oa_generated_offered["total"],
                "by_origin": dict(self._oa_generated_offered["by_origin"]),
                "by_origin_kind": {
                    origin: dict(kinds)
                    for origin, kinds in self._oa_generated_offered["by_origin_kind"].items()
                },
                "by_source": dict(self._oa_generated_offered["by_source"]),
            },
            "warmup": {
                "total": self._oa_warmup["total"],
                "by_origin": dict(self._oa_warmup["by_origin"]),
                "by_origin_kind": {
                    origin: dict(kinds)
                    for origin, kinds in self._oa_warmup["by_origin_kind"].items()
                },
                "by_source": dict(self._oa_warmup["by_source"]),
            },
        }
        distinct_transmitted = sum(
            1 for pid in self._oa_origin_tx_ids if pid in self._oa_offered_packets
        )
        offered_out["transmitted_distinct"] = distinct_transmitted
        offered_out["offered_not_transmitted"] = (
            offered["total"] - distinct_transmitted
        )
        offered_out["originator_retries"] = max(
            0, self._oa_transmitted["total"] - distinct_transmitted
        )
        no_bit = sorted(getattr(self.mesh, "no_bit_nodes", ()))
        hidden_start = getattr(self.mesh, "hidden_node_start", None)
        limit = hidden_start if hidden_start else len(self.mesh.nodes)
        in_world = sorted(i for i in range(limit) if i not in set(no_bit))
        suffix = (
            no_bit
            and no_bit == list(range(no_bit[0], no_bit[-1] + 1))
            and no_bit[0] == len(in_world)
        )
        header = {
            "schema": ORIGIN_ACCOUNTING_SCHEMA,
            "source_exact": bool(self._oa_source_exact),
            "in_world_count": len(in_world),
            "no_bit_start": no_bit[0] if suffix else None,
            "warmup_policy": {
                "offered": "excludes warmup; warmup recorded separately",
                "heard": "excludes warmup and invisible; target gateways only",
                "transmitted": "all transmissions including warmup",
                "airtime_ms": "all transmissions including warmup",
            },
        }
        if not suffix:
            header["in_world_nodes"] = in_world
            header["no_bit_nodes"] = no_bit
        heard = self._oa_heard
        return {
            **header,
            "offered": offered_out,
            "transmitted": {
                "total": self._oa_transmitted["total"],
                "by_origin": dict(self._oa_transmitted["by_origin"]),
                "by_origin_kind": {
                    origin: dict(kinds)
                    for origin, kinds in self._oa_transmitted["by_origin_kind"].items()
                },
                "by_source": dict(self._oa_transmitted["by_source"]),
            },
            "rebroadcast": {
                "total": self._oa_rebroadcast["total"],
                "by_origin": dict(self._oa_rebroadcast["by_origin"]),
                "by_origin_kind": {
                    origin: dict(kinds)
                    for origin, kinds in self._oa_rebroadcast["by_origin_kind"].items()
                },
                "by_source": dict(self._oa_rebroadcast["by_source"]),
            },
            "airtime_ms": _round_numbers(self._oa_airtime),
            "heard": {
                "total": heard["total"],
                "by_origin": dict(heard["by_origin"]),
                "by_origin_kind": {
                    origin: dict(kinds)
                    for origin, kinds in heard["by_origin_kind"].items()
                },
                "by_source": dict(heard["by_source"]),
                "by_gateway": {
                    key: {
                        "total": bucket["total"],
                        "by_origin": dict(bucket["by_origin"]),
                        "by_origin_kind": {
                            origin: dict(kinds)
                            for origin, kinds in bucket["by_origin_kind"].items()
                        },
                        "by_source": dict(bucket["by_source"]),
                    }
                    for key, bucket in sorted(
                        (
                            (str(gateway), self._oa_gateways.get(str(gateway))
                             or _origin_bucket())
                            for gateway in (
                                set(int(key) for key in self._oa_gateways)
                                | set(getattr(self, "_target_observers", ()))
                            )
                        ),
                        key=lambda item: int(item[0]),
                    )
                },
            },
            "per_node_receptions": {
                key: {
                    "total": bucket["total"],
                    "by_origin": dict(bucket["by_origin"]),
                    "by_origin_kind": {
                        origin: dict(kinds)
                        for origin, kinds in bucket["by_origin_kind"].items()
                    },
                    "by_source": dict(bucket["by_source"]),
                }
                for key, bucket in sorted(
                    self._oa_per_node.items(), key=lambda item: int(item[0])
                )
            },
        }

    def _setup_position_study(self, opts):
        """Common position truth, priming and freshness: each off by default, none changes a plain run."""
        truth = getattr(opts, "position_truth", "packet")
        priming = bool(getattr(opts, "position_priming", False))
        fresh = bool(getattr(opts, "position_freshness", False))
        self.position_freshness = None
        self.treatment_boundary = None
        self._study_boundary = priming or fresh
        if fresh and truth != "common":
            raise ValueError("--position-freshness needs --position-truth common")
        if priming and not self.warmup_ms:
            raise ValueError("--position-priming needs --warmup-hours: the warm-up is the priming")
        self.mesh.position_truth = truth
        if priming:
            self.mesh._priming_active = True
        if fresh:
            from .position_freshness import PositionFreshness
            receivers = list(range(self.generator.traffic_node_count))
            degree = {i: len(self.mesh.neighbours[i]) for i in receivers}
            ranked = sorted(degree.values())
            cutoff = ranked[(len(ranked) - 1) // 4] if ranked else 0
            weak = [i for i in receivers if degree[i] <= cutoff]
            self.position_freshness = PositionFreshness(
                receivers, {"weak": weak}, getattr(opts, "position_freshness_check_s", 900.0))
            self.mesh.on_position_truth = self.position_freshness.on_truth

            def received(rx, packet, now, tracker=self.position_freshness):
                key = packet.position_key if packet.position_key is not None else packet.origin
                tracker.on_received(rx, key, packet.position_cell, packet.fix_ms, now)

            self.mesh.on_position_received = received

    def _freshness_report(self):
        self.position_freshness.finish(self.duration_ms)
        return self.position_freshness.report()

    def _treatment_boundary(self):
        """The one event that ends priming and starts measuring; hashes the state it leaves."""
        self.treatment_boundary = {"ms": self.mesh.now, "digest": self.mesh.state_digest(),
                                   "primed": bool(self.mesh._priming_active)}
        self.mesh.end_priming()
        if self.position_freshness is not None:
            self.position_freshness.start_measurement(self.mesh.now)
            step = self.position_freshness.check_every_ms
            at = self.mesh.now + step
            while at <= self.duration_ms:
                self.mesh.at(at, lambda t=at: self.position_freshness.check(t))
                at += step

    def run(self):
        started = time.time()
        started_cpu = time.process_time()
        if os.environ.get("SFPP_TRACE_OUT"):
            self._enable_trace(os.environ["SFPP_TRACE_OUT"])
        self.generator.bin_ms = self.bin_ms
        if self._study_boundary:
            self.mesh.at(self.warmup_ms, self._treatment_boundary)
        self.generator.schedule(self.duration_ms)
        if self.hidden_generator is not None:
            self.hidden_generator.schedule(self.duration_ms)
        self._schedule_traceroutes()
        self._schedule_admin_sessions()
        self._schedule_client_requests()
        self._schedule_manual_catchup()
        self.mesh.start_hop_scaling()
        self._start_util_sampling(10000.0)
        self._start_counter_sampling()
        if self.hole_ledger:
            self.mesh.at(0.0, self._ledger_tick)
            # Each class proxy has its own hole ledger; it needs its own tick to pull.
            for proxy in self.class_campaigns.values():
                self.mesh.at(0.0, proxy._ledger_tick)
        if getattr(self.opts, "trace_interval_s", 0):
            self.mesh.start_adaptive_trace(
                interval_ms=self.opts.trace_interval_s * 1000.0,
                generator=self.generator,
            )
        if self.arm == "coded" and not self.opts.baseline:
            coded_servers = (
                list(self.servers.values())
                if self.leaderless
                else [self.servers[self.authority]]
                if self.authority in self.servers
                else []
            )
            for server in coded_servers:
                if server.index in self.listen_only:
                    continue
                self.mesh.at(
                    self.rng.uniform(0, self.coded_interval_s * 1000.0),
                    lambda s=server: self._coded_tick(s),
                )
        if self.chain is not None:
            # The bench's chain has one stratum-0 writer: only it announces, and followers walk.
            # The sim used to have every archive announce, which let a follower's tip repair the
            # writer's missed messages - a behaviour the firmware does not have.
            for server in self.servers.values():
                if server.index in self.listen_only:
                    continue
                start = self.rng.uniform(0, server.interval_ms)
                self.mesh.at(start, lambda s=server: self._chain_tick(s))
        elif self.arm in ("sketch", "enum", "detector") and not self.opts.baseline:
            # Leaderless is the primary case: every archive advertises and pulls. The authority
            # mode is the oracle cell, the firmware's G2 stepping stone.
            tick_servers = (
                list(self.servers.values())
                if self.leaderless
                else (
                    [self.servers[self.authority]]
                    if self.authority in self.servers
                    else []
                )
            )
            for server in tick_servers:
                server.interval_ms = self.opts.advert_interval_s * 1000.0
                start = self.rng.uniform(0, server.interval_ms)
                self.mesh.at(start, lambda s=server: self._tick(s))
        elif not self.opts.baseline and self.opts.trigger in (
            "interval",
            "aimd",
            "bucket+interval",
        ):
            for server in self.servers.values():
                start = self.rng.uniform(0, server.interval_ms)
                self.mesh.at(start, lambda s=server: self._tick(s))

        if (
            self.class_campaign is not None
            and self.advertise_class
            and not self.opts.baseline
        ):
            # A class is normally advertised on request only; this switch prices routine class
            # adverts in the volume run. The proxy's tick carries the class on every advert.
            proxy = self.class_campaign
            for server in proxy.servers.values():
                server.interval_ms = self.opts.advert_interval_s * 1000.0
                start = self.rng.uniform(0, server.interval_ms)
                self.mesh.at(start, lambda s=server: proxy._tick(s))

        if self.holdoff_adverts and self.passive_archives and not self.holdoff_from_return:
            self.start_hybrid_holdoff()
        # A progress line is the runner's stall signal, and an unbuffered log is the difference
        # between a slow run and an empty one. Sim minutes, not wall.
        every_ms = 15 * 60 * 1000.0
        total_s = self.duration_ms / 1000.0

        def progress():
            print(
                progress_line(
                    self.mesh.now / 1000.0,
                    total_s,
                    started,
                    time.time(),
                    started_cpu,
                    time.process_time(),
                    self._work_counters(),
                ),
                flush=True,
            )
            if self.mesh.now + every_ms <= self.duration_ms:
                self.mesh.at(self.mesh.now + every_ms, progress)

        print(
            progress_line(
                0,
                total_s,
                started,
                time.time(),
                started_cpu,
                time.process_time(),
                self._work_counters(),
            ),
            flush=True,
        )
        self.mesh.at(every_ms, progress)
        self.mesh.run(self.duration_ms + 900_000)
        self.final_audit_failures = 0 if self.opts.baseline else self._final_audit()
        return self._report(time.time() - started)

    def _models_report(self):
        """The resolved model stack, by name where one exists rather than by a bare integer."""
        from lib.phy import path_loss_model_name

        conf = self.conf
        return {
            "path_loss": path_loss_model_name(conf.MODEL),
            "noise": getattr(self.opts, "noise_model", "thermal"),
            "payload_loss": (
                conf.PHY_LOSS_MODEL_NAME if conf.PHY_LOSS_MODEL_ENABLED else None
            ),
            "link_calibration": bool(
                getattr(conf, "LINK_CALIBRATION_MODEL_ENABLED", False)
            ),
            "capture_collision": bool(
                getattr(conf, "CAPTURE_COLLISION_MODEL_ENABLED", False)
            ),
            "asymmetric_links": bool(getattr(conf, "MODEL_ASYMMETRIC_LINKS", False)),
        }

    @staticmethod
    def _text_history_groups(heard_text, texts, node_xy, archive_xy,
                             degrees=None, presence=None, archive_hops=None,
                             ring=None):
        """Per-node text-history completeness, with the bottom fifth and the far group.

        `heard_text` is one set of held text hashes per node; `node_xy` and `archive_xy` are
        positions. The far group is the fifth of nodes farthest from the nearest archive.
        """
        import math
        import statistics as st

        total = len(texts)
        n = len(heard_text)
        if not total or not n:
            return {"nodes": n, "p50": None, "bottom_fifth_mean": None,
                    "far_fifth_mean": None}
        wanted = set(texts)
        completeness = [len(set(row) & wanted) / total for row in heard_text]
        k = max(1, n // 5)
        bottom = sorted(range(n), key=lambda i: completeness[i])[:k]
        def group(indices):
            out = {"completeness": round(
                st.mean(completeness[i] for i in indices), 4)}
            if degrees is not None:
                out["degree"] = round(st.mean(degrees[i] for i in indices), 2)
            if presence is not None:
                vals = [presence[i] for i in indices if presence[i] is not None]
                out["presence"] = round(st.mean(vals), 3) if vals else None
            if archive_hops is not None:
                vals = sorted(archive_hops[i] for i in indices
                              if archive_hops[i] is not None)
                out["archive_hops_p50"] = (
                    round(st.median(vals), 1) if vals else None)
                out["archive_hops_p90"] = (
                    round(vals[min(len(vals) - 1, int(round(0.9 * (len(vals) - 1))))], 1)
                    if vals else None)
            if ring is not None:
                out["ring_share"] = round(st.mean(
                    1.0 if ring[i] else 0.0 for i in indices), 3)
            return out

        out = {
            "nodes": n,
            "per_node": [round(x, 4) for x in completeness],
            "p50": round(st.median(completeness), 4),
            "bottom_fifth_mean": group(bottom)["completeness"],
            "bottom_fifth": group(bottom),
            "far_fifth_mean": None,
        }
        if archive_xy:
            distance = [
                min(math.hypot(xy[0] - a[0], xy[1] - a[1]) for a in archive_xy)
                for xy in node_xy
            ]
            far = sorted(range(n), key=lambda i: -distance[i])[:k]
            out["far_fifth_mean"] = group(far)["completeness"]
            out["far_fifth"] = group(far)
        return out

    def _archive_hops(self, archives):
        """BFS from the archives over the world's own >=0.1 link graph.

        The mesh's `neighbours` drop links below the preset's sensitivity, which cuts some
        directed paths the world itself has. The world file is strongly connected at
        availability >=0.1, which is the graph the placement and targets use.
        """
        adjacency = {}
        scenario = getattr(self, "scenario", None)
        if scenario is not None and getattr(scenario, "links", None):
            avail = getattr(scenario, "link_availability", {}) or {}
            for (a, b), _snr in scenario.links.items():
                value = avail.get((a, b))
                if value is None or value >= 0.1:
                    adjacency.setdefault(a, []).append(b)
        else:
            adjacency = {i: list(row) for i, row in enumerate(self.mesh.neighbours)}
        depth = {a: 0 for a in archives if a in adjacency or a in range(self.opts.nodes)}
        frontier = list(depth)
        while frontier:
            nxt = []
            for node in frontier:
                for peer in adjacency.get(node, ()):
                    if peer not in depth:
                        depth[peer] = depth[node] + 1
                        nxt.append(peer)
            frontier = nxt
        return depth

    def _fidelity_report(self):
        replay = getattr(self.opts, "replay", None)
        return {
            "length_model": self.length_model,
            "length_profile_sha256": self.length_hash,
            "replay_sha256": hashlib.sha256(Path(replay).read_bytes()).hexdigest() if replay else None,
            "demand_sha256": self.generator.demand.hexdigest(),
            "hidden_demand_sha256": self.hidden_generator.demand.hexdigest() if self.hidden_generator else None,
            "length_airtime": self.mesh.length_airtime,
            "collisions_by_kind": self.mesh.collisions_by_kind,
            "capture_wins_by_kind": self.mesh.capture_wins_by_kind,
            "util_components_pct": [
                {k: statistics.mean(sample[k] for sample in samples) for k in samples[0]} if samples else {}
                for samples in self._util_breakdown_samples],
        }

    def _text_populations(self):
        replayed = {pid for pid, meta in self.generator.text_provenance.items() if meta[0]}
        def is_replay(key):
            return key[1] in replayed or key in self.payload_free_text_seen
        seen = self.heard_by_class.get("text", {})
        n = len(replayed) + self.payload_free_text_offered
        r = sum(is_replay(key) for key in seen)
        total = self.generator.originated.get("text", 0)
        return {
            label: {"offers": count, "receipts": receipts,
                    "recipients_per_offer": receipts / count if count else None}
            for label, count, receipts in (
                ("generated", total - n, len(seen) - r),
                ("replayed", n, r), ("combined", total, len(seen)))
        }

    def _report(self, wall_seconds):
        total = len(self.generator.text_order)
        depth_all = {}
        for i in range(self.opts.nodes):
            depth_all[i] = None

        # Baseline reception: what each node actually heard, and why it missed the rest.
        rates = (
            [len(self.heard_text[i]) / total for i in range(self.opts.nodes)]
            if total
            else []
        )
        # The same texts split by how they arrived. `rates` counts a text a node holds by any
        # route, which is the user-facing answer; on its own it credits the archive's replays to
        # the flood, so an arm can move it without the broadcast reaching one node more.
        overheard = (
            [self.pickups_per_node[i] / total for i in range(self.opts.nodes)]
            if total
            else []
        )
        on_air = [rates[i] - overheard[i] for i in range(len(rates))]
        reach = self._reach_ceiling()
        archives = sorted(self.servers)
        hops = self._archive_hops(archives) if archives else {}
        ring = [False] * self.opts.nodes
        topology_file = getattr(self.opts, "topology_file", None)
        if topology_file:
            try:
                rows = json.loads(Path(topology_file).read_text())["nodes"]
                for row in rows:
                    i = int(row.get("index", -1))
                    if 0 <= i < len(ring) and str(row.get("position_source", "")) in (
                        "placed-ring", "placed-ambiguous"):
                        ring[i] = True
            except (OSError, ValueError, KeyError):
                pass
        presence = []
        for i in range(self.opts.nodes):
            values = [
                value for (a, _b), value in self.mesh.link_availability.items()
                if a == i and value is not None
            ]
            presence.append(
                sorted(values)[len(values) // 2] if values else None)
        history = self._text_history_groups(
            [self.heard_text[i] for i in range(self.opts.nodes)],
            self.generator.text_order,
            [(node.x, node.y) for node in self.mesh.nodes],
            [(self.mesh.nodes[server.index].x, self.mesh.nodes[server.index].y)
             for server in self.servers.values()],
            degrees=[len(self.mesh.neighbours[i]) for i in range(self.opts.nodes)],
            presence=presence,
            archive_hops=[hops.get(i, 99) for i in range(self.opts.nodes)],
            ring=ring,
        )

        report = {
            "seed": self.seed,
            # Two questions: whether this run is comparable with another, and exactly which code
            # made it. A commit does not order and does not survive a rebase.
            "sim_version": SIM_VERSION,
            # Whether SF++ ran at all, and which world supplied the geometry and links. A report
            # that does not name its world cannot be compared with one measured over another.
            "sfpp_enabled": self.arm != "none" and not getattr(self.opts, "baseline", False),
            "text_history": history,
            "second_channel": (
                {
                    "node_channel_util_percent": self._dist([
                        node.channel_b.channel_utilization_percent(self.mesh.now)
                        for node in self.mesh.nodes
                    ]),
                    "tau90_s": (
                        round(sorted(self.b_catchup_waits)[
                            max(0, int(0.9 * len(self.b_catchup_waits)) - 1)] / 1000.0, 1)
                        if self.b_catchup_waits else None),
                    "frames": len(self.b_catchup_waits),
                    "away_seconds_total": round(sum(self.mesh.away_ms) / 1000.0, 1),
                    "away_seconds_per_single_radio_client": (
                        round(sum(self.mesh.away_ms) / 1000.0
                              / max(1, self.opts.nodes - len(self.mesh.archive_indexes)), 1)),
                    "cache_audience": (lambda audience: {
                        "nodes": len(audience),
                        "indices": audience,
                        "completeness": (
                            round(sum(history["per_node"][i] for i in audience)
                                  / max(1, len(audience)), 4)
                            if audience else None),
                    })(sorted({
                        i for a in self.mesh.archive_indexes
                        for i in (self.mesh.b_neighbours[a] if self.mesh.b_neighbours else [])
                        if i not in self.mesh.archive_indexes
                    })),
                    **({"client_sessions": (lambda eligible: {
                        "count": self.b_session_count,
                        "eligible_clients": eligible,
                        "per_client_hour": round(
                            self.b_session_count
                            / max(1, eligible)
                            / max(1e-9, self.duration_ms / 3600_000.0),
                            2,
                        ),
                        "away_missed_packets": self.mesh.away_missed,
                        "interval_min": round(
                            self.second_channel_session_interval_ms / 60_000.0, 1),
                        "cap_s": round(
                            self.second_channel_session_cap_ms / 1000.0, 1),
                        "gap_pull_sessions": self.b_gap_sessions,
                    })(sum(
                        1 for i in range(len(self.mesh.nodes))
                        if self._b_session_archive(i) is not None
                    ))} if self.second_channel_client_sessions else {}),
                    **({"client_session_tau90_s": (
                        round(sorted(self.b_session_waits)[
                            max(0, int(0.9 * len(self.b_session_waits)) - 1)] / 1000.0, 1)
                        if self.b_session_waits else None
                    )} if self.second_channel_client_sessions else {}),
                    "nodes": len(self.mesh.nodes),
                }
                if self.mesh.b_neighbours is not None else None
            ),
            "world": self.world_identity(),
            "wall_seconds": round(wall_seconds, 1),
            # A plain run passing the guard is fully covered; record the detail where it can differ.
            **({"coverage": self.coverage}
               if self.coverage["warmup_h"] > 0.0 or "tiling" in self.coverage else {}),
            **({"treatment_boundary": self.treatment_boundary} if self.treatment_boundary else {}),
            **({"position_freshness": self._freshness_report()} if self.position_freshness else {}),
            "opts": {
                k: v
                for k, v in vars(self.opts).items()
                if not k.startswith("_") and k not in ("func",)
                and not (
                    (k in ("snr_stretch_s", "snr_stretch_pivot")
                     and getattr(self.opts, "snr_stretch_s", None) is None)
                    or (k in ("relay_presence_base", "availability_evidence_scale")
                        and getattr(self.opts, k, None) is None)
                    or (k == "outside_entry_mode"
                        and getattr(self.opts, k, "replay") == "replay")
                    or (k == "outside_orphan_tail_hop"
                        and getattr(self.opts, k, None) is None)
                    or (k == "replay_tile" and v is None)
                    or (k == "position_truth" and v == "packet")
                    or (k in ("position_priming", "position_freshness") and not v)
                    or (k == "position_freshness_check_s" and v == 900.0)
                    or (k == "hidden_population_scale"
                        and not getattr(self.opts, k, None))
                    or (k == "availability_seed")
                    or (k == "firmware_lengths" and not v)
                    or (k == "hidden_dm_model" and v is None)
                    or (k == "hidden_dm_size_scale" and v == 1.0)
                    or (k == "length_defaults" and v == "legacy")
                )
            },
            "mesh": {
                **self.mesh.link_stats(),
                "nodes": self.opts.nodes,
                "area_km": round(self.area / 1000.0, 2),
                "nodes_per_km2": round(self.opts.nodes / (self.area / 1000.0) ** 2, 2),
                "hop_limit": self.opts.hop_limit,
                "routers": sum(1 for n in self.mesh.nodes if n.role == M.ROUTER),
                "routers_late": sum(
                    1 for n in self.mesh.nodes if n.role == M.ROUTER_LATE
                ),
                "client_base": sum(
                    1 for n in self.mesh.nodes if n.role == M.CLIENT_BASE
                ),
                # Which firmware's rules produced this row. Without it a JSON from before the 2.8
                # fold-in is indistinguishable from one after it.
                "firmware_profile": self.mesh.profile.name,
                "topology": getattr(self.mesh, "topology", "uniform"),
                "topology_inclusion": self.topology_inclusion,
                "diameter": self.mesh.diameter(),
            },
            # Which models produced this row. A JSON that does not name them cannot be compared with
            # one measured under different physics, and every one of these has a weaker default.
            "models": self._models_report(),
            # The setup switches this run applied, and an identity for them. The code stamp is the
            # same for two runs of one tree; without this a same-seed pair differing only by a
            # switch would look interchangeable.
            "setup": {
                "overrides": {
                    name: self.conf_overrides[name]
                    for name in sorted(self.conf_overrides)
                },
                "fingerprint": self.conf_fingerprint,
            },
            # Behaviour no release ships. Empty on an unmodified profile; non-empty means this run
            # measured a proposal, and no reading of it is a statement about firmware.
            "proposals": sorted(self.mesh.profile.engaged_proposals()),
            "link_quality": self.mesh.link_quality(),
            # The ground this was computed over, null on a flat run: a report that does not say
            # which geometry cannot be compared with one that does.
            "ground": self._ground_report(),
            "client": self._client_report(),
            "d19": self._d19_metrics(),
            # What --mvp resolved to, so a reader can see the preset's contents without argparse.
            "mvp": self._mvp_report(),
            # Null unless DMs were asked for. Delivery judged at the addressed recipient.
            "dm": self._dm_report(),
            # Null when the preset and node count are a combination a real mesh is in. A note, not a
            # guard, so an out-of-range number cannot be quoted later as though it came from one.
            "outside_deployed_range": M.preset_realism(self.opts.preset, self.opts.nodes),
            # Only where a stretch was asked for: the census is against the unstretched link set, so
            # at stretch 1.0 it is all zeros by construction and says nothing.
            "stretch": (
                self.mesh.stretch_census()
                if getattr(self.opts, "stretch", 1.0) != 1.0
                else None
            ),
            "admin": self._admin_report(),
            "by_class": self._class_report(),
            "origin_accounting": self._origin_accounting_report(),
            **({"outside_entry": self.outside_entry_report}
               if self.outside_entry_report else {}),
            **({"outside_orphan_tail": self.outside_orphan_tail_report}
               if self.outside_orphan_tail_report else {}),
            **({"hidden_population": {
                **self.hidden_population_meta,
                "originated_by_class": dict(self.hidden_generator.originated),
            }} if self.hidden_population_meta else {}),
            # One row per observer-heard packet: kind, observers, the shallowest hop it was
            # heard at, and the sender index. The composition-by-gateway-count view reads this.
            "observer_packets": [
                {
                    "kind": kind,
                    "nodes": entry.get("nodes", 0),
                    "hop": min(entry["hops"]) if entry.get("hops") else None,
                    "sender": entry.get("sender"),
                    "proxy": bool(entry.get("proxy", False)),
                    "tail": bool(entry.get("tail", False)),
                    "synthetic": bool(entry.get("synthetic", False)),
                    "origin_class": entry.get("origin_class"),
                    "source_ref": entry.get("source_ref"),
                    "replay_row": entry.get("replay_row"),
                    "observers": sorted(entry.get("observers") or ()),
                }
                for kind, packets in self.observer_by_class.items()
                for entry in packets.values()
            ],
            "by_hop_limit": self._hop_report(),
            "series": self._series_report(),
            "hops_away": self._hops_away_report(),
            "hop_scaling": self._hop_scaling_report(),
            "adaptive": self._adaptive_report(),
            **(
                {
                    "unmeasured_links": {
                        "mode": self.mesh.unmeasured_mode,
                        "reach_mode": self.mesh.unmeasured_reach_mode,
                        "density": self.mesh.unmeasured_density,
                        "fade_db": self.mesh.unmeasured_fade_db,
                        "shadow_db": self.mesh.unmeasured_shadow_db,
                    }
                }
                if getattr(self.mesh, "unmeasured_links", False)
                else {}
            ),
            "traffic": {
                **({"transactions": self.mesh.transactions.report(self.warmup_ms),
                    "hidden_transactions": self.mesh.transactions.report(self.warmup_ms, hidden_only=True),
                    "transaction_intent_sha256": self.mesh.transactions.intent_hash(self.warmup_ms),
                    "hidden_dm_model": self.hidden_dm_model,
                    "hidden_dm_model_sha256": self.hidden_dm_model_sha256}
                   if getattr(self.mesh, "transactions", None) is not None else {}),
                **({"calculated_length_assumptions": {"store_forward": "heartbeat period 900 s, secondary 0",
                       "routing": "selected error_reason, request_id, one-byte bitfield and optional proof/PKC"}}
                   if getattr(self.mesh, "firmware_lengths", False) else {}),
                "originated": dict(self.generator.originated),
                # The same counts split by the emitting role, and the role population, so the
                # observed per-role frequency can be checked against the realised run.
                "originated_by_role": {
                    name: dict(counts)
                    for name, counts in self.generator.originated_by_role.items()
                },
                "originated_by_sender": {
                    name: {str(i): count for i, count in counts.items()}
                    for name, counts in self.generator.originated_by_sender.items()
                },
                "role_counts": self.generator.role_counts(),
                # The assigned per-node rates behind the run: share, p50/p90/max and all-node mean
                # beside the observed table, identical on every seed because no RNG is drawn.
                "role_rate_setup": self.generator.role_rate_setup,
                "originated_hop_start": dict(self.originated_hop_start),
                "originated_hop_start_by_kind": self.originated_hop_start_by_kind,
                "configured_hop_base_setup": getattr(
                    self.mesh, "configured_hop_base_setup", {}
                ),
                "source_fit_setup": getattr(self.mesh, "source_fit_setup", {}),
                "congestion_coefficient": round(self.generator.congestion, 3),
                "congestion_input": self.generator.congestion_input,
                # What the mesh can see of its own size, unbounded by any hot store. The gap
                # between this and the coefficient's input is the saturation round four prices.
                "observed_senders": T.observed_senders(self.mesh),
                "text_objects": total,
                **({"fidelity": self._fidelity_report()} if getattr(self, "paired_demand", False) else {}),
                **({"text_packets": self._text_populations()}
                   if getattr(self.generator, "corrected_counts", False) else {}),
                "airtime_ms": round(self.mesh.stats["airtime_ms"], 1),
                # Aggregate demand, NOT the firmware's ChannelUtilization: above 1.0 means a mesh
                # asking for more than one radio can carry, which is the signal. TRAPS 10.
                "channel_utilisation": round(
                    self.mesh.stats["airtime_ms"] / self.duration_ms, 3
                ),
                # AirTime::channelUtilizationPercent per node: what a real device reports, and
                # what sizes its contention window. Cannot exceed 100. MODEL.md.
                "node_channel_util_percent": self._dist(
                    [
                        sum(samples) / len(samples)
                        for samples in self._util_samples
                        if samples
                    ]
                ),
                # Per-node means, for a like-for-like comparison with the capture's device_metrics.
                "node_channel_util_values": [
                    round(sum(samples) / len(samples), 4) if samples else None
                    for samples in self._util_samples
                ],
                # Per-node 10 s series (the firmware ring's own resolution) and the time above
                # the 25 %/40 % gate thresholds; the telemetry-instant values stay in
                # node_channel_util_values for like-for-like with the real telemetry.
                "node_channel_util_series_10s": [
                    [round(x, 1) for x in samples] if self.mesh.nodes[i].role in ("ROUTER", "ROUTER_LATE", "CLIENT_BASE") else None
                    for i, samples in enumerate(self._util_samples)
                ],
                "node_air_util_series_10s": [
                    [round(x, 2) for x in samples] if self.mesh.nodes[i].role in ("ROUTER", "ROUTER_LATE", "CLIENT_BASE") else None
                    for i, samples in enumerate(self._tx_util_samples)
                ],
                "router_trace": router_trace_rows(
                    self.mesh.nodes,
                    self._util_samples,
                    getattr(self, "_util_breakdown_samples", []),
                    getattr(self.mesh, "duty_blocked_by_node", None),
                ),
                "node_air_util_tx_values": [
                    round(sum(samples) / len(samples), 4) if samples else None
                    for samples in self._tx_util_samples
                ],
                "node_roles": [node.role for node in self.mesh.nodes],
                # The calibration reads the tail per report, not only the per-node means: the
                # share of every utilisation sample above the 25 % polite gate. westcoast-mesh: 11.1 %
                # of router reports, worst router 64.5 %.
                "node_util_over_25_share": round(
                    sum(1 for samples in self._util_samples for value in samples if value > 25)
                    / max(1, sum(len(samples) for samples in self._util_samples)),
                    4,
                ),
                "router_channel_util_percent": self._dist(
                    [
                        sum(samples) / len(samples)
                        for i, samples in enumerate(self._util_samples)
                        if samples
                        and self.mesh.nodes[i].role in (M.ROUTER, M.ROUTER_LATE)
                    ]
                ),
                # westcoast-mesh's 11.1% is the router-like share of reports above 25%, not the all-node
                # 1.9%; the per-node router share distribution carries the p90 27% / worst 64.5%.
                "router_util_over_25_share": round(
                    sum(
                        1
                        for i, samples in enumerate(self._util_samples)
                        if self.mesh.nodes[i].role in (M.ROUTER, M.ROUTER_LATE)
                        for value in samples
                        if value > 25
                    )
                    / max(
                        1,
                        sum(
                            len(samples)
                            for i, samples in enumerate(self._util_samples)
                            if self.mesh.nodes[i].role in (M.ROUTER, M.ROUTER_LATE)
                        ),
                    ),
                    4,
                ),
                "router_node_util_over_25_share": self._dist(
                    [
                        sum(1 for value in samples if value > 25) / len(samples)
                        for i, samples in enumerate(self._util_samples)
                        if samples
                        and self.mesh.nodes[i].role in (M.ROUTER, M.ROUTER_LATE)
                    ]
                ),
                # AirTime::utilizationTXPercent: what this node SENT in the last hour, and what a
                # duty cycle binds against. Mean and worst, because it binds per device.
                "node_air_util_tx_percent": self._dist(
                    [
                        sum(samples) / len(samples)
                        for samples in self._tx_util_samples
                        if samples
                    ]
                ),
                "airtime_by_kind": {
                    str(k): round(v / 1000.0, 1)
                    for k, v in self.mesh.airtime_by_kind.items()
                },
                # The same split by what was carried and by how often the mesh contended for the
                # channel. Every kind, archive traffic included, so a share can be taken against
                # the whole offered load rather than against the archive's own total.
                "packets_by_kind": {
                    str(k): v for k, v in self.mesh.packets_by_kind.items()
                },
                "bytes_by_kind": {
                    str(k): v for k, v in self.mesh.bytes_by_kind.items()
                },
                **{k: v for k, v in self.mesh.stats.items() if k != "airtime_ms"},
                # What the gate-retry spacing could not settle inside this run, and the known-error
                # bound: the airtime of sends that landed inside one interval of a delayed one,
                # over the position plus telemetry airtime. Output only; no decision reads it.
                "retry_pending_at_end": len(self.mesh._gate_retry_pending),
                "gate_retry_known_error_bound": self._gate_retry_bound(),
            },
            "baseline": {
                **({
                    "payload_free_text_policy": self.payload_free_texts,
                    "payload_free_text_offered": self.payload_free_text_offered,
                    "payload_free_text_receptions": self.payload_free_text_receptions,
                    "payload_free_text_deliveries": self.payload_free_text_deliveries,
                } if getattr(self, "payload_free_texts", "ignore") != "legacy" else {}),
                "text_reception_mean": round(statistics.mean(rates), 4) if rates else 0,
                "text_reception_median": (
                    round(statistics.median(rates), 4) if rates else 0
                ),
                "text_reception_min": round(min(rates), 4) if rates else 0,
                "text_reception_max": round(max(rates), 4) if rates else 0,
                # First chance: what the broadcast itself delivered. This is the reach an arm has
                # to move to have changed the mesh rather than added a second delivery path.
                "text_on_air_mean": round(statistics.mean(on_air), 4) if on_air else 0,
                "text_on_air_median": (
                    round(statistics.median(on_air), 4) if on_air else 0
                ),
                "text_on_air_min": round(min(on_air), 4) if on_air else 0,
                "text_on_air_max": round(max(on_air), 4) if on_air else 0,
                # Second chance: filed from an overheard replay. Zero for every protocol that
                # never puts one on the air, which is what makes the split readable.
                "text_overheard_mean": (
                    round(statistics.mean(overheard), 4) if overheard else 0
                ),
                "text_overheard_max": round(max(overheard), 4) if overheard else 0,
                "reach_ceiling_mean": round(statistics.mean(reach), 4) if reach else 0,
                "missed_beyond_hop_limit": (
                    round(statistics.mean([1 - r for r in reach]), 4) if reach else 0
                ),
                "missed_within_reach": (
                    round(
                        statistics.mean(
                            [max(0.0, reach[i] - rates[i]) for i in range(len(rates))]
                        ),
                        4,
                    )
                    if rates
                    else 0
                ),
            },
        }

        # How long an ordinary node took to hold a text for the first time, from when it was
        # composed. Output only: no decision reads it, and a text no node held is not sampled.
        latency_ms = []
        for rows in self.first_held.values():
            for message_hash, (held_at, _path) in rows.items():
                obj = self.generator.objects.get(message_hash)
                if obj is not None and obj.rx_time is not None:
                    latency_ms.append(max(0.0, held_at - obj.rx_time))
        report["delivery_latency_ms"] = (
            self._dist(latency_ms) if latency_ms else None
        )

        if self.designated and total:
            direct = [len(self.heard_text[i]) / total for i in self.designated]
            others = [
                len(self.heard_text[i]) / total
                for i in range(self.opts.nodes)
                if i not in self.designated
            ]
            report["designated"] = {
                "nodes": self.designated,
                "running_archive": bool(self.servers),
                # What these nodes heard off the air themselves. Under --protocol none this is the
                # control: the same nodes, same places, no archive.
                "direct_reception_mean": round(statistics.mean(direct), 4),
                "direct_reception_each": [round(x, 4) for x in direct],
                "rest_of_mesh_reception_mean": (
                    round(statistics.mean(others), 4) if others else 0
                ),
                "rest_of_mesh_reception": self._dist(others),
            }
            if self.servers:
                held = [len(s.held) / total for s in self.servers.values()]
                report["designated"]["held_mean"] = round(statistics.mean(held), 4)
                report["designated"]["reconciled_gain_mean"] = round(
                    statistics.mean(held) - statistics.mean(direct), 4
                )

        if self.observers:
            rows = []
            for index, w in sorted(self.observers.items()):
                direct = len(w["direct"])
                extra = len(w["overheard"] - w["direct"])
                errors = w["placement_error_s"]
                rows.append(
                    {
                        "node": index,
                        "degree": w["degree"],
                        "hop_limit": w["hop_limit"],
                        "hops_to_nearest_server": w["hops_to_server"],
                        "direct": direct,
                        "overheard_new": extra,
                        "direct_fraction": round(direct / total, 4) if total else 0,
                        "with_overheard_fraction": (
                            round((direct + extra) / total, 4) if total else 0
                        ),
                        "median_placement_error_s": (
                            round(statistics.median(errors), 1) if errors else None
                        ),
                        "max_placement_error_s": (
                            round(max(errors), 1) if errors else None
                        ),
                    }
                )
            report["observers"] = rows

        if not self.opts.baseline:
            union = set()
            for server in self.servers.values():
                union |= set(server.held)
            per_server = (
                [len(s.held) / total for s in self.servers.values()] if total else []
            )
            report["sfpp"] = {
                "servers": sorted(self.servers),
                # Requested and placed, separately. A role-bounded strategy asked for more than the
                # mesh has returns fewer, and a sweep that records only the request turns several
                # different questions into one indistinguishable row.
                "servers_requested": getattr(self, "servers_requested", None),
                "servers_placed": len(self.designated),
                "separation_hops": self.server_separation(),
                "held_per_server": [len(s.held) for s in self.servers.values()],
                "held_fraction_mean": (
                    round(statistics.mean(per_server), 4) if per_server else 0
                ),
                "held_fraction_min": round(min(per_server), 4) if per_server else 0,
                "union_fraction": round(len(union) / total, 4) if total else 0,
                "sr_airtime_ms": round(
                    sum(
                        v
                        for k, v in self.mesh.airtime_by_kind.items()
                        if str(k).startswith(("sr:", "chain:"))
                    ),
                    1,
                ),
                "sr_airtime_share": round(
                    sum(
                        v
                        for k, v in self.mesh.airtime_by_kind.items()
                        if str(k).startswith(("sr:", "chain:"))
                    )
                    / max(1.0, self.mesh.stats["airtime_ms"]),
                    4,
                ),
                **self.counters.as_dict(),
                "audit_checksum_agrees_sets_differ": self.final_audit_failures,
                **self._drift_report(),
                **self._stretch_report(total),
            }
        if self.manual_catchup_0hop or self.manual_catchup_control:
            # Only the arms carry this, so a default run's report stays bit-identical.
            report["manual_catchup"] = self._manual_catchup_report()
        return report

    def _d19_metrics(self):
        """D19: loss, coverage and live p10 over ordinary nodes at W = min(24 h, run)."""
        window_ms = min(self.duration_ms, 24 * 3600_000.0)
        # The mesh keeps running for a 15-minute quiet tail; D19's W is the run's text horizon, not
        # that tail. Using now - W would drop a short run's only texts and report a false zero.
        cutoff = max(0.0, self.duration_ms - window_ms)
        texts = [
            h
            for h, obj in self.generator.objects.items()
            if obj.rx_time >= cutoff
        ]
        excluded = set(self.designated) if self.designated else set(self.servers)
        ordinary = [
            i for i in range(len(self.mesh.nodes)) if i not in excluded
        ] or list(range(len(self.mesh.nodes)))
        coverage = []
        loss = []
        live = []
        for i in ordinary:
            offline = self.mesh.nodes[i].offline_ms + (
                (self.mesh.now - self.mesh.nodes[i].offline_since)
                if self.mesh.nodes[i].offline_since is not None
                else 0.0
            )
            if self.mesh.now - offline < window_ms / 2.0:
                continue
            sent = len(texts)
            held = len(set(texts) & self.heard_text[i])
            coverage.append(held / sent if sent else 0.0)
            loss.append(1.0 - (held / sent) if sent else 0.0)
            live.append(len(set(texts) & self.live_text[i]) / sent if sent else 0.0)
        busy_p90 = 0.0
        busy_index = None
        for i in range(len(self.mesh.nodes)):
            samples = sorted(self._util_samples[i])
            if samples:
                value = samples[min(len(samples) - 1, int(0.9 * (len(samples) - 1)))]
            else:
                value = self.mesh.nodes[i].channel_utilization_percent(self.mesh.now)
            if busy_index is None or value > busy_p90:
                busy_p90 = value
                busy_index = i
        # The hotspot's identity, so a single hub can be told from a busy mesh. Degree is the
        # topology's distinct neighbours where the world carries fixed links.
        degree = None
        role = None
        if busy_index is not None:
            links = getattr(self.mesh, "fixed_links", None) or {}
            neighbours = set()
            for (a, b) in links:
                if a == busy_index:
                    neighbours.add(b)
                elif b == busy_index:
                    neighbours.add(a)
            degree = len(neighbours) if links else None
            role = self.mesh.nodes[busy_index].role
        scored = len(ordinary) >= 10 and bool(texts)
        return {
            "window_s": round(window_ms / 1000.0, 1),
            "ordinary_nodes": len(ordinary),
            "scored": scored,
            "coverage_p10": round(sorted(coverage)[int(0.1 * (len(coverage) - 1))], 4)
            if scored and coverage
            else None,
            "never_held_share_mean": round(statistics.mean(loss), 4)
            if scored and loss
            else None,
            "never_held_share_p90": round(sorted(loss)[int(0.9 * (len(loss) - 1))], 4)
            if scored and loss
            else None,
            "live_text_p10": round(sorted(live)[int(0.1 * (len(live) - 1))], 4)
            if scored and live
            else None,
            "live_text_mean": round(statistics.mean(live), 4) if scored and live else None,
            "busiest_node_channel_util_p90": round(busy_p90, 3),
            "busiest_node_index": busy_index,
            "busiest_node_degree": degree,
            "busiest_node_role": role,
        }

    @staticmethod
    def _dist(values):
        """Min, p10, median, mean, p90, max. A mean alone hides the tail, and on a stretched mesh the
        worst-served node is the one the archive exists for - so it gets reported, not averaged away.
        """
        if not values:
            return {}
        v = sorted(values)
        pick = lambda q: v[min(len(v) - 1, int(q * (len(v) - 1)))]  # noqa: E731
        return {
            "min": round(v[0], 4),
            "p10": round(pick(0.10), 4),
            "median": round(statistics.median(v), 4),
            "mean": round(statistics.mean(v), 4),
            "p90": round(pick(0.90), 4),
            "max": round(v[-1], 4),
        }

    @staticmethod
    def _receiver_histogram(receivers):
        """Counts per number of observing gateways, including packets no observer heard."""
        counts = {}
        for value in receivers:
            key = str(int(value))
            counts[key] = counts.get(key, 0) + 1
        return dict(sorted(counts.items(), key=lambda item: int(item[0])))

    def _stretch_report(self, total):
        """On a mesh wider than any hop limit, what could only ever arrive via an archive?

        heard, unreachable and recoverable, the last being the design's value - MODEL.md.
        """
        if not total or not self.servers:
            return {}
        n = self.opts.nodes
        # Who can reach whom, bounded by the sender's own hop limit.
        reach = {}
        for sender in range(n):
            depth = self.mesh.hops_from([sender])
            limit = self.mesh.hop_limit_for(sender)
            reach[sender] = {t for t, h in depth.items() if 0 < h <= limit}

        server_holds = {i: set(sv.held) for i, sv in self.servers.items()}
        recoverable, unreachable, delivered = [], [], []
        for i in range(n):
            if i in self.servers:
                continue
            # Servers this node could query: within its own hop limit.
            depth_i = self.mesh.hops_from([i])
            limit_i = self.mesh.hop_limit_for(i)
            mine = [s for s in self.servers if 0 < depth_i.get(s, 999) <= limit_i]
            in_reach = set()
            for s in mine:
                in_reach |= server_holds[s]
            unreach = 0
            rec = 0
            got = 0
            held_here = self.heard_text[i]
            for h in self.generator.objects:
                sender = self.generator.objects[h].sender
                if i in reach.get(sender, ()):
                    continue  # was reachable directly
                unreach += 1
                if h in in_reach:
                    rec += 1
                if h in held_here:
                    # Proof of archive-delivered coverage: no path within the sender's hop limit
                    # reaches this node, and it has the message, so it arrived as a replay.
                    got += 1
            unreachable.append(unreach / total)
            recoverable.append(rec / total)
            delivered.append(got / total)
        if not unreachable:
            return {}
        # Per-node share of that node's own unreachable text which actually arrived. The worst node
        # here is the honest headline: the mean is dragged up by nodes that had little to recover.
        per_node_share = [
            (delivered[k] / unreachable[k]) if unreachable[k] > 0 else None
            for k in range(len(unreachable))
        ]
        share_vals = [x for x in per_node_share if x is not None]
        return {
            "structurally_unreachable": self._dist(unreachable),
            "recoverable_from_reachable_archive": self._dist(recoverable),
            "delivered_though_unreachable": self._dist(delivered),
            "per_node_share_of_unreachable_delivered": self._dist(share_vals),
            "nodes_with_zero_delivered": sum(
                1
                for k in range(len(delivered))
                if unreachable[k] > 0 and delivered[k] == 0
            ),
            "nodes_measured": len(unreachable),
            "structurally_unreachable_mean": round(statistics.mean(unreachable), 4),
            "recoverable_from_reachable_archive_mean": round(
                statistics.mean(recoverable), 4
            ),
            "share_of_unreachable_recoverable": round(
                statistics.mean(recoverable) / max(1e-9, statistics.mean(unreachable)),
                4,
            ),
            # The one unambiguous figure: text this node holds that nothing but a replay could have
            # brought it. Not an upper bound, not an inference from what a server holds - delivered.
            "delivered_though_unreachable_mean": round(statistics.mean(delivered), 4),
            "share_of_unreachable_delivered": round(
                statistics.mean(delivered) / max(1e-9, statistics.mean(unreachable)), 4
            ),
        }

    def _drift_report(self):
        """What holding both copies buys: how far apart two accounts of the same message are.

        The spread is the drift between archives; a claim outside it is a lie - MODEL.md.
        """
        spreads = []
        disagreements = 0
        for server in self.servers.values():
            for first_heard, claims in server.provenance.values():
                if not claims:
                    continue
                if first_heard is not None:
                    spreads.append(abs(min(claims) - first_heard) / 1000.0)
                if len(set(int(c / 1000) for c in claims)) > 1:
                    disagreements += 1
        return {
            "replay_claim_spread_median_s": (
                round(statistics.median(spreads), 1) if spreads else None
            ),
            "replay_claim_spread_p90_s": (
                round(sorted(spreads)[int(0.9 * (len(spreads) - 1))], 1)
                if spreads
                else None
            ),
            "replays_with_conflicting_claims": disagreements,
        }

    def _class_repair(self, kind):
        """Repair lag for one archived class, from the first archive that held each object.

        The volume run needs the class's own cost beside text's. The shared-set model keeps one
        store for every archived class, so this reads the same first-held times by object class.
        """
        source = self.class_campaigns.get(kind, self)
        order = source.generator.class_order.get(kind) or []
        live = {"live", "own"}
        archives = sorted(i for i in source.servers if i not in self.absent_servers)
        first_any = {}
        for i in archives:
            rows = source.first_held.get(i, {})
            for h in order:
                row = rows.get(h)
                if row is not None:
                    first_any[h] = min(first_any.get(h, row[0]), row[0])
        lags = []
        never = 0
        for i in archives:
            rows = source.first_held.get(i, {})
            for h in order:
                if h not in first_any:
                    continue
                row = rows.get(h)
                if row is not None and row[1] in live:
                    continue
                if row is None:
                    never += 1
                else:
                    lags.append(row[0] - first_any[h])
        if not lags and not never:
            return None
        lags.sort()
        def at(share):
            need = max(1, int(len(lags) * share + 0.999999))
            return round(lags[need - 1] / 1000.0, 1) if len(lags) >= need else None
        return {
            "objects": len(order),
            "pairs": len(lags) + never,
            "never_repaired": never,
            "p50_s": at(0.5),
            "p90_s": at(0.9),
        }

    @staticmethod
    def _observer_direct_bins(observed, observers, links, sources=None, only_source=None):
        """Direct success per observer link, binned by the world's link SNR.

        An opportunity is a conditioned packet from the sender at an observer that has a decode
        link; a success is any 0-hop copy at that observer, not only the first copy. `only_source`
        keeps one presence source, so the table-sourced links can be checked against the table.
        """
        bins = {}
        for entry in observed.values():
            sender = entry.get("sender")
            if sender is None:
                continue
            direct = entry.get("direct") or ()
            for observer in observers:
                snr = links.get((sender, observer))
                if snr is None:
                    continue
                if only_source is not None and (sources or {}).get((sender, observer)) != only_source:
                    continue
                edge = int((float(snr) + 20) // 3) * 3 - 20
                row = bins.setdefault(str(edge), {"opportunities": 0, "successes": 0})
                row["opportunities"] += 1
                if observer in direct:
                    row["successes"] += 1
        for row in bins.values():
            row["rate"] = (
                round(row["successes"] / row["opportunities"], 4)
                if row["opportunities"] else None
            )
        return bins

    def _class_report(self):
        """Sent against heard, per class, with per-node distributions and airtime actually spent.

        Distributions, because the mean hides the node the archive argument is about - MODEL.md.
        """
        out = {}
        for name, sent in self.generator.originated.items():
            seen = self.heard_by_class.get(name, {})
            receipts = len(seen)
            per_node = [0] * self.opts.nodes
            for node_index, _pid in seen:
                per_node[node_index] += 1
            shares = [c / sent for c in per_node] if sent else []
            air = self.mesh.airtime_by_kind.get(name, 0.0)
            provenance = (getattr(self, "heard_provenance", None) or {}).get(name, {})
            receptions_by_origin = {}
            per_node_by_origin_counts = {}
            for (node_index, _pid), info in provenance.items():
                origin = info.get("origin_class") or "in_world"
                receptions_by_origin[origin] = receptions_by_origin.get(origin, 0) + 1
                vector = per_node_by_origin_counts.setdefault(
                    origin, [0] * self.opts.nodes
                )
                if node_index < len(vector):
                    vector[node_index] += 1
            per_node_by_origin = {
                origin: ([round(c / sent, 4) for c in vector] if sent else [])
                for origin, vector in per_node_by_origin_counts.items()
            }
            out[name] = {
                "originated": sent,
                "receptions": receipts,
                "receptions_by_origin": receptions_by_origin,
                # Mean nodes that heard each originated packet - the useful figure, since a broadcast
                # has many intended receivers rather than one.
                "mean_receivers_per_packet": round(receipts / sent, 2) if sent else 0,
                "reception_rate": (
                    round(receipts / (sent * max(1, self.opts.nodes - 1)), 4)
                    if sent
                    else 0
                ),
                "airtime_s": round(air / 1000.0, 1),
                "airtime_share": round(
                    air / max(1.0, self.mesh.stats["airtime_ms"]), 4
                ),
                # Per-node share of this class each node received, as a distribution. A mean hides the
                # node that heard almost none of it, which is the node the archive exists for.
                "per_node_reception": self._dist(shares),
                "per_node_by_origin": per_node_by_origin,
                "nodes_receiving_none": sum(1 for c in per_node if c == 0),
                "archived": name in self.archived_kinds,
            }
            heard = self.archive_by_class.get(name) or {}
            if heard and sent:
                # The calibration's hearing side: how many of the world's archives heard each
                # originated broadcast, the hops it had taken there, and the last-hop SNR. The
                # zero-receiver packets are kept in the distribution, so the mean is per origin.
                receivers = [entry["nodes"] for entry in heard.values()]
                receivers += [0] * max(0, sent - len(receivers))
                hops = [hop for entry in heard.values() for hop in entry["hops"]]
                snr = [value for entry in heard.values() for value in entry["snr"]]
                archive_by_origin = {}
                for entry in heard.values():
                    origin = entry.get("origin_class") or "in_world"
                    row = archive_by_origin.setdefault(
                        origin, {"packets": 0, "nodes": 0}
                    )
                    row["packets"] += 1
                    row["nodes"] += entry.get("nodes", 0)
                for row in archive_by_origin.values():
                    row["archive_heard_share"] = round(row["packets"] / sent, 4)
                out[name].update(
                    {
                        "archive_heard_by_origin": archive_by_origin,
                        "archive_heard_share": round(len(heard) / sent, 4),
                        "archive_receivers_per_packet": self._dist(receivers),
                        "archive_hops": self._dist(hops),
                        "archive_hop_counts": {
                            str(hop): hops.count(hop) for hop in sorted(set(hops))
                        },
                        "archive_snr": self._dist(snr),
                    }
                )
            observed = self.observer_by_class.get(name) or {}
            if observed:
                training = self._target_observers - self._holdout_observers
                conditioned = len(observed)
                training_heard = sum(
                    1 for entry in observed.values() if entry["observers"] & training)
                holdout_heard = sum(
                    1 for entry in observed.values()
                    if entry["observers"] & self._holdout_observers)
                receivers = [entry["nodes"] for entry in observed.values()]
                hops = [hop for entry in observed.values() for hop in entry["hops"]]
                snr = [value for entry in observed.values() for value in entry["snr"]]
                links = getattr(self.mesh, "fixed_links", None) or {}
                sources = getattr(self.scenario, "link_availability_source", None) or {}
                bins = self._observer_direct_bins(
                    observed, self._target_observers, links, sources)
                table_bins = self._observer_direct_bins(
                    observed, self._target_observers, links, sources,
                    only_source="table")
                per_observer = {str(o): 0 for o in sorted(training)}
                for entry in observed.values():
                    for o in entry["observers"] & training:
                        per_observer[str(o)] += 1
                shares = (
                    sorted(per_observer[str(o)] / conditioned for o in sorted(training))
                    if conditioned else []
                )
                out[name].update(
                    {
                        "observer_conditioned_packets": conditioned,
                        "observer_training_per_observer": {
                            o: round(v / conditioned, 4) if conditioned else None
                            for o, v in per_observer.items()
                        },
                        "observer_training_share_dist": (
                            self._dist(shares) if shares else None),
                        "observer_training_heard_share": round(
                            training_heard / conditioned, 4) if conditioned else None,
                        "observer_holdout_heard_share": round(
                            holdout_heard / conditioned, 4) if conditioned else None,
                        "observer_receivers_per_packet": self._dist(receivers),
                        "observer_receivers_per_packet_histogram": Campaign._receiver_histogram(receivers),
                        "observer_hops": self._dist(hops),
                        "observer_hop_counts": {
                            str(hop): hops.count(hop) for hop in sorted(set(hops))
                        },
                        "observer_snr": self._dist(snr),
                        "observer_direct_success_by_snr": bins,
                        "observer_direct_success_by_snr_table": table_bins,
                    }
                )
                if self.observer_mask is not None:
                    states = [
                        reach_mod.states(entry["observers"], self._up_at(entry.get("sim_t")),
                                         self._target_observers)
                        for entry in observed.values()
                    ]
                    out[name]["observer_three_state"] = reach_mod.aggregate(states)
                    by_source = {}
                    for entry in observed.values():
                        by_source.setdefault(entry["sender"], []).append(
                            reach_mod.states(entry["observers"],
                                             self._up_at(entry.get("sim_t")),
                                             self._target_observers))
                    out[name]["observer_three_state_by_source"] = {
                        str(src): reach_mod.aggregate(rows)
                        for src, rows in sorted(by_source.items())
                    }
                    direct_by_source = {}
                    relayed_by_source = {}
                    for entry in observed.values():
                        up = self._up_at(entry.get("sim_t"))
                        src = entry["sender"]
                        direct_row, relay_row = reach_mod.parts(
                            entry["direct"], entry["observers"], up,
                            self._target_observers)
                        direct_by_source.setdefault(src, []).append(direct_row)
                        relayed_by_source.setdefault(src, []).append(relay_row)
                    out[name]["observer_three_state_direct_by_source"] = {
                        str(src): reach_mod.aggregate(rows)
                        for src, rows in sorted(direct_by_source.items())
                    }
                    out[name]["observer_three_state_relayed_by_source"] = {
                        str(src): reach_mod.aggregate(rows)
                        for src, rows in sorted(relayed_by_source.items())
                    }
                    hop_by_source = {}
                    for entry in observed.values():
                        up = self._up_at(entry.get("sim_t"))
                        src = entry["sender"]
                        for label, row in reach_mod.hop_states(
                                entry.get("at_hop") or {}, up,
                                self._target_observers).items():
                            hop_by_source.setdefault(label, {}).setdefault(
                                src, []).append(row)
                    out[name]["observer_three_state_by_hop_by_source"] = {
                        label: {str(src): reach_mod.aggregate(rows)
                                for src, rows in sorted(by_src.items())}
                        for label, by_src in hop_by_source.items()
                    }
            if name in self.archived_kinds and name != "text":
                out[name]["repair"] = self._class_repair(name)
            # The vector the distribution was taken from. Six statistics cannot show which node is
            # the deaf one, or that two classes fail at the same node; on a mesh this size that is
            # the question. Node order is this run's own, so it means nothing across seeds.
            if self.opts.nodes <= PER_NODE_DETAIL_MAX_NODES:
                out[name]["per_node"] = [round(s, 4) for s in shares]
                # `per_node` is what the radio delivered, so text carries the replay pickups
                # beside it rather than inside it: a scatter that adds them silently would show a
                # node hearing more of the mesh than it did.
                if name == "text" and sent:
                    out[name]["per_node_overheard"] = [
                        round(c / sent, 4) for c in self.pickups_per_node
                    ]
        # One row across every class: a per-class table answers "did text get through" but not
        # "did this node hear the mesh at all", and an arm that trades one for another hides there.
        total_sent = sum(self.generator.originated.values())
        if total_sent:
            per_node = [0] * self.opts.nodes
            for name in self.generator.originated:
                for node_index, _pid in self.heard_by_class.get(name, {}):
                    per_node[node_index] += 1
            shares = [c / total_sent for c in per_node]
            out["all"] = {
                "originated": total_sent,
                "receptions": sum(
                    len(self.heard_by_class.get(n, {})) for n in self.generator.originated
                ),
                "mean_receivers_per_packet": round(
                    sum(len(self.heard_by_class.get(n, {})) for n in self.generator.originated)
                    / total_sent,
                    2,
                ),
                "reception_rate": round(
                    sum(len(self.heard_by_class.get(n, {})) for n in self.generator.originated)
                    / (total_sent * max(1, self.opts.nodes - 1)),
                    4,
                ),
                "airtime_s": round(self.mesh.stats["airtime_ms"] / 1000.0, 1),
                "airtime_share": 1.0,
                "per_node_reception": self._dist(shares),
                "nodes_receiving_none": sum(1 for c in per_node if c == 0),
                "archived": False,
            }
            # The same vector for every class at once: "did this node hear the mesh at all", which
            # is the row a per-node reading starts from.
            if self.opts.nodes <= PER_NODE_DETAIL_MAX_NODES:
                out["all"]["per_node"] = [round(s, 4) for s in shares]
        return out

    def _gate_retry_bound(self):
        """Known-error bound from gate-retry spacing, as a share of position+telemetry airtime."""
        periodic_ms = sum(
            self.mesh.airtime_by_kind.get(kind, 0.0)
            for kind in ("position", "telemetry")
        )
        close_ms = self.mesh.stats.get("delayed_then_close_airtime_ms", 0.0)
        return round(close_ms / periodic_ms, 6) if periodic_ms > 0 else None

    def _dm_report(self):
        """Did the DM reach the node it was addressed to?

        The measure an addressed protocol is judged on, with `no_key` kept apart - MODEL.md.
        """
        sent = len(self.generator.dm_sent)
        no_key = self.generator.dm_no_key
        unaddressable = self.generator.dm_no_addressable
        if not sent and not no_key and not unaddressable:
            return None
        delivered = len(self.dm_delivered)
        hops = [h for h, _ in self.dm_delivered.values()]
        latency = [ms for _, ms in self.dm_delivered.values()]
        attempted = sent + no_key + unaddressable
        return {
            "attempted": attempted,
            "composed": sent,
            "no_key": no_key,
            # The user had nobody to pick: this node held no peer's key yet. Early-run, before
            # nodeinfo has spread, and the reason a first DM from a fresh node has nowhere to go.
            "no_addressable_peer": unaddressable,
            "delivered": delivered,
            # Of the DMs that reached the air. The honest success rate for the transport.
            "reception": round(delivered / sent, 4) if sent else 0.0,
            # Of everything the user tried to send, including what was never composed.
            "reception_of_attempted": round(delivered / attempted, 4) if attempted else 0.0,
            "lost": sent - delivered,
            "archived": bool(getattr(self.opts, "archive_dms", False)),
            "hops": self._dist(hops) if hops else None,
            "latency_ms": self._dist(latency) if latency else None,
            # Both counted over the same set - nodes eligible to be either end of a DM - because
            # "69 of 65" is what comparing two different populations looks like.
            "eligible_nodes": len(self.generator.dm_targets),
            "originating_nodes": len(self.generator.dm_pool),
            "emitting_nodes": len(self.generator.emitters.get("dm", ())),
        }

    def _ground_report(self):
        """What the run stood on, and what each loss term cost per pair.

        Null without a scenario rather than a dict of zeros - MODEL.md.
        """
        if self.scenario is None:
            return None
        out = dict(self.scenario.summary())
        out["terrain_applied"] = self.terrain is not None
        out["clutter_applied"] = bool(getattr(self.conf, "CLUTTER_ENABLED", False))
        # Loaded, NOT applied: this transport layers its own gains onto the raw budget, and the
        # fit was trained without them. Claiming "applied" would be TRAPS 3.
        out["link_calibration_loaded"] = bool(
            getattr(self.conf, "LINK_CALIBRATION_MODEL_ENABLED", False)
        )
        out["link_calibration_applied"] = False
        terms = getattr(self.mesh, "loss_terms", None)
        if terms and terms.get("pairs"):
            pairs = terms["pairs"]
            out["mean_loss_db"] = {
                "terrain": round(terms["terrain_db"] / pairs, 3),
                "clutter": round(terms["clutter_db"] / pairs, 3),
                "pairs": pairs,
            }
            # Pairs beyond anything the fit was trained on, which fell back to the raw budget:
            # the honest measure of how much of a run's geometry the calibration covers.
            out["pairs_beyond_calibration"] = terms.get("beyond_calibration", 0)
            out["calibration_envelope_m"] = getattr(
                self.conf, "LINK_CALIBRATION_MAX_M", None
            )
        return out

    def _hops_away_report(self):
        """Per-node histogram of how far the text it received had travelled, plus the topology's own.

        Observed against topology, and the gap between them is the archive's case - MODEL.md.
        """
        observed, topo = {}, {}
        for i in range(self.opts.nodes):
            h = self.hops_away_hist.get(i) or {}
            if h:
                total = sum(h.values())
                observed[str(i)] = {
                    "counts": {str(k): v for k, v in sorted(h.items())},
                    "mean_hops": round(sum(k * v for k, v in h.items()) / total, 2),
                    "max_hops": max(h),
                }
            depth = self.mesh.hops_from([i])
            d = {}
            for target, hops in depth.items():
                if hops > 0:
                    d[hops] = d.get(hops, 0) + 1
            if d:
                topo[str(i)] = {str(k): v for k, v in sorted(d.items())}

        # A handful of named nodes rather than all of them or none. The per-node histograms above are
        # 60 to 500 entries and nobody reads them, which is why this exists; picking is the work.
        typical = self._typical_nodes(observed, topo)

        # Mesh-wide rollups, so a sweep has something scalar to compare without unpacking 60 nodes.
        agg = {}
        for h in self.hops_away_hist.values():
            for k, v in h.items():
                agg[k] = agg.get(k, 0) + v
        total = sum(agg.values()) or 1
        return {
            "observed_per_node": observed,
            "topology_per_node": topo,
            "mesh_observed_counts": {str(k): v for k, v in sorted(agg.items())},
            "mesh_observed_share": {
                str(k): round(v / total, 4) for k, v in sorted(agg.items())
            },
            "mesh_mean_hops": round(sum(k * v for k, v in agg.items()) / total, 2),
            "typical_nodes": typical,
        }

    def _typical_nodes(self, observed, topo):
        """A few nodes worth actually printing, each labelled with what it stands for.

        Chosen by observed reach, in two different units, and `truth` has no zero bucket - MODEL.md.
        """
        ranked = sorted(
            observed, key=lambda i: sum(observed[i]["counts"].values())
        )
        if not ranked:
            return []
        count = len(ranked)

        def at(fraction):
            return ranked[min(count - 1, int(fraction * count))]

        picks = [
            ("worst", ranked[0]),
            ("p10", at(0.10)),
            ("median", at(0.50)),
            ("p90", at(0.90)),
            ("best", ranked[-1]),
        ]
        seen, out = set(), []
        for label, index in picks:
            if index in seen:
                # A small mesh can land two labels on one node. Say so rather than printing it twice.
                out[-1]["stands_for"] += f", {label}"
                continue
            seen.add(index)
            node = int(index)
            samples = self.hop_hist_samples.get(node, 0)
            sums = self.hop_hist_sums.get(node)
            estimated = (
                {str(hop): round(v / samples, 2) for hop, v in enumerate(sums) if v}
                if sums and samples
                else None
            )
            scaling = self.mesh.nodes[node].hop_scaling
            out.append(
                {
                    "node": node,
                    "stands_for": label,
                    "receptions": sum(observed[index]["counts"].values()),
                    "hop_limit": self.mesh.hop_limit_for(node),
                    "degree": len(self.mesh.neighbours[node]),
                    # Units in the names, deliberately: peers and receptions are different
                    # quantities, and a reader given both side by side will compare them.
                    "truth_peers_at_hop": topo.get(index),
                    "observed_receptions_at_hop": observed[index]["counts"],
                    "observed_mean_hops": observed[index]["mean_hops"],
                    # None unless the series was sampled - the average needs samples to average.
                    "estimated_peers_at_hop": estimated,
                    "estimate_samples": samples,
                    # The recommendation and the state it came from: a full table with a raised
                    # denominator is a different claim from a table with room in it.
                    "suggested_hop": (
                        scaling.last_suggested_hop if scaling is not None else None
                    ),
                    "table_fill_percent": (
                        scaling.fill_percentage if scaling is not None else None
                    ),
                    "filtering_denominator": (
                        scaling.filtering_denominator if scaling is not None else None
                    ),
                    "dropped_full": (
                        scaling.dropped_full if scaling is not None else None
                    ),
                }
            )
        # How many nodes each pick speaks for, so nobody reads one node as a population.
        for row in out:
            row["of_nodes"] = count
        return out

    def _series_report(self):
        """Reception and load per bin of simulated time, or None if the run did not ask for it.

        Read `rate` against its own `originated`, never across bins alone - MODEL.md.
        """
        if not self.bin_ms:
            return None
        bins = sorted(set(self.received_bins) | set(self.generator.originated_bins))
        peers = max(1, self.opts.nodes - 1)
        rows = []
        for index in bins:
            originated = self.generator.originated_bins.get(index, {})
            received = self.received_bins.get(index, {})
            classes = {}
            for name in sorted(set(originated) | set(received)):
                sent = originated.get(name, 0)
                got = received.get(name, 0)
                classes[name] = {
                    "originated": sent,
                    "receptions": got,
                    # by_class.reception_rate partitioned by time, not recomputed, so a row and
                    # the whole-run figure are the same quantity.
                    "rate": round(got / (sent * peers), 4) if sent else None,
                }
            rows.append(
                {
                    "hours": round(index * self.bin_ms / 3600_000.0, 3),
                    # The hour of day this bin sits in, so a diurnal shape can be read without the
                    # reader working out where --start-hour put the run.
                    "hour_of_day": round(
                        (self.opts.start_hour + index * self.bin_ms / 3600_000.0) % 24, 2
                    ),
                    "by_class": classes,
                }
            )

        # The sampled counters, differenced into per-bin amounts. The first sample is the floor.
        load = []
        for previous, current in zip(self.counter_samples, self.counter_samples[1:]):
            load.append(
                {
                    "hours": current["hours"],
                    "transmissions": current["transmissions"] - previous["transmissions"],
                    "receptions": current["receptions"] - previous["receptions"],
                    "lost_to_collision": current["lost_to_collision"]
                    - previous["lost_to_collision"],
                    "lost_to_phy": current["lost_to_phy"] - previous["lost_to_phy"],
                    "queue_drops": current["queue_drops"] - previous["queue_drops"],
                    "airtime_s": round(
                        (current["airtime_ms"] - previous["airtime_ms"]) / 1000.0, 1
                    ),
                    # Not a difference: a percentage sampled at that moment, which is what a device
                    # would have reported. Differencing it would be meaningless.
                    "chutil_median": current["chutil_median"],
                    "chutil_p90": current["chutil_p90"],
                    "chutil_max": current["chutil_max"],
                }
            )
        return {
            "bin_s": int(self.bin_ms / 1000.0),
            "bins": len(rows),
            "reception": rows,
            "load": load,
        }

    def _hop_report(self):
        """Reception and traversal split by the node's own configured hop limit."""
        out = {}
        for limit, st in sorted(self.hop_stats.items()):
            count = len(st["nodes"])
            out[str(limit)] = {
                "nodes": count,
                "receptions_per_node": round(st["received"] / count, 1) if count else 0,
                "mean_hops_traversed": (
                    round(sum(st["hops"]) / len(st["hops"]), 2) if st["hops"] else 0
                ),
            }
        return out

    def _adaptive_report(self):
        """What the adaptive quantities did over time, not just where they ended.

        A converged mesh and an oscillating one have the same mean and differ here.
        """
        trace = self.mesh.adaptive_trace
        if not trace:
            return {"samples": 0}
        by_node = {}
        for row in trace:
            by_node.setdefault(row["node"], []).append(row)
        settled, reversals, ranges = 0, 0, []
        for rows in by_node.values():
            series = [r["required_hop"] for r in rows]
            half = series[len(series) // 2 :]
            if half and len(set(half)) == 1:
                settled += 1
            ranges.append(max(series) - min(series))
            direction = 0
            for before, after in zip(series, series[1:]):
                step = (after > before) - (after < before)
                if step and direction and step != direction:
                    reversals += 1
                if step:
                    direction = step
        return {
            "samples": len(trace),
            "interval_s": self.opts.trace_interval_s,
            "nodes": len(by_node),
            "settled_share": round(settled / len(by_node), 3),
            "reversals": reversals,
            "hop_range_mean": round(statistics.mean(ranges), 3),
            "hop_range_max": max(ranges),
            "series": trace,
        }

    def _hop_scaling_report(self):
        """Truth, observation and estimate for the mesh, averaged over the nodes that have rolled.

        The gap between the last two is what the estimator costs - TRANSPORT.md.
        """
        reports = [self.mesh.hop_report(i) for i in range(self.opts.nodes)]
        rolled = [r for r in reports if r.get("rolls")]
        if not rolled:
            return {"nodes_rolled": 0}
        hops = M.HopScaling.MAX_HOP + 1
        mean = lambda key: [
            round(statistics.mean(r[key][h] for r in rolled), 2) for h in range(hops)
        ]
        suggested = [r["suggested_hop"] for r in rolled]
        return {
            "nodes_rolled": len(rolled),
            "truth_per_hop": mean("truth"),
            "observed_per_hop": mean("observed"),
            "estimated_per_hop": mean("estimated"),
            "truth_total_mean": round(
                statistics.mean(r["truth_total"] for r in rolled), 2
            ),
            "observed_total_mean": round(
                statistics.mean(r["observed_total"] for r in rolled), 2
            ),
            "estimated_total_mean": round(
                statistics.mean(r["estimated_total"] for r in rolled), 2
            ),
            "entries_mean": round(statistics.mean(r["entries"] for r in rolled), 2),
            "sampling_denominator_max": max(
                r["sampling_denominator"] for r in rolled
            ),
            "suggested_hop_mean": round(statistics.mean(suggested), 2),
            "suggested_hop_spread": [min(suggested), max(suggested)],
            "dropped_full": sum(r["dropped_full"] for r in rolled),
        }

    def _reach_ceiling(self):
        """The best a node could do: the share of senders whose packets can physically reach it.

        Bounded per sender by that sender's own hop limit - MODEL.md.
        """
        out = []
        n = self.opts.nodes
        reachable_from = {}
        for sender in range(n):
            depth = self.mesh.hops_from([sender])
            limit = self.mesh.hop_limit_for(sender)
            reachable_from[sender] = {
                target for target, hops in depth.items() if 0 < hops <= limit
            }
        for i in range(n):
            within = sum(1 for j in range(n) if j != i and i in reachable_from[j])
            out.append(within / (n - 1))
        return out

    def _place_class_campaigns(self):
        """Give each archived class its own servers, sketches, holes and adverts.

        Text stays the campaign the run has always built. Each class gets a proxy campaign sharing
        the mesh, generator, RNG and counters, but with per-class servers under a class root: so
        its window summary, holes, settled set and adverts cannot touch text's or each other's.
        """
        if not self.archive_classes or not self.servers:
            return
        import hashlib

        for kind in self.archive_classes:
            proxy = object.__new__(Campaign)
            proxy.__dict__ = dict(self.__dict__)
            proxy.class_campaign = None
            proxy.class_campaigns = {}
            proxy.text_campaign = self
            proxy.content_class = CONTENT_CLASS[kind]
            proxy.archived_kinds = {kind}
            proxy.archived_mask = self.archived_mask
            proxy.servers = {}
            for i, server in self.servers.items():
                store = SfppStore(
                    os.path.join(self.db_dir, f"s{i}-{kind}.db"), i
                )
                cs = Server(i, store, self.opts)
                cs.sid_fn = self._sid
                for attr in (
                    "retention_ms",
                    "window_ms",
                    "declared_retention_h",
                    "declared_window_h",
                    "clock_offset_ms",
                    "liar",
                    "item_body_max",
                    "frame_slots",
                ):
                    setattr(cs, attr, getattr(server, attr))
                proxy.servers[i] = cs
            proxy.root_hash = hashlib.sha256(
                self.root_hash + kind.encode()
            ).digest()[:16]
            for attr in (
                "hole_ledgers",
                "ledger_inflight",
                "ledger_pulls",
                "ledger_listing_ids",
                "last_listing_ms",
                "ledger_requests",
                "ledger_peer_difference",
                "peer_advert",
                "advert_seq",
                "peer_pacing",
                "recent_serves",
            ):
                setattr(proxy, attr, type(getattr(self, attr))())
            proxy.detection = {"held": {}, "requested": {}}
            proxy.ledger_pull_next = 0
            proxy.session_returns = []
            proxy.class_returns = {}
            proxy.first_held = {}
            proxy.heard_text = {i: set() for i in range(self.opts.nodes)}
            proxy.live_text = {i: set() for i in range(self.opts.nodes)}
            proxy.pickups_per_node = [0] * self.opts.nodes
            proxy.observers = {}
            proxy.preload_hashes = set()
            proxy.chain = None
            self.class_campaigns[kind] = proxy
        self.class_campaign = (
            self.class_campaigns[self.archive_classes[0]]
            if self.archive_classes
            else None
        )

    def register_class_returns(self, archive):
        """Each class's recoverable set at an archive return, for its own M13."""
        for kind, proxy in self.class_campaigns.items():
            scored = [
                h
                for h in dict.fromkeys(
                    proxy.generator.class_order.get(kind, ())
                )
                if h not in proxy.preload_hashes
            ]
            held = proxy.servers[archive].held
            others = set()
            for index, server in proxy.servers.items():
                if index != archive and index not in self.absent_servers:
                    others.update(server.held)
            missed = [h for h in scored if h not in held]
            recoverable = [h for h in missed if h in others]
            self.class_returns.setdefault(kind, []).append(
                {
                    "archive": archive,
                    "t_return_ms": float(self.mesh.now),
                    "missed": len(missed),
                    "recoverable": recoverable,
                }
            )

    def close(self):
        if getattr(self, "frame_trace", None) is not None:
            self.frame_trace.close()
            self.frame_trace = None
        for server in self.servers.values():
            server.store.close()
        for proxy in getattr(self, "class_campaigns", {}).values():
            for server in proxy.servers.values():
                server.store.close()
        if getattr(self, "_db_tmp", None) is not None:
            self._db_tmp.cleanup()
        else:
            shutil.rmtree(self.db_dir, ignore_errors=True)


def _profile_for(opts):
    """The rule set, with the branch-only and compiled-out mechanisms the flags asked for.

    --profile-flag stays alongside, so one pathology can be simulated without a whole version.
    """
    name = getattr(opts, "profile", "2.8")
    dm_mode = getattr(opts, "dm_mode", "directed-with-late-flood")
    overrides = {}
    for item in getattr(opts, "profile_flag", []) or []:
        key, _, raw = item.partition("=")
        val = raw.strip().lower()
        if val in ("true", "1", "yes", "on"):
            parsed = True
        elif val in ("false", "0", "no", "off"):
            parsed = False
        elif val in ("none", ""):
            parsed = None
        else:
            parsed = float(val) if "." in val else int(val)
        overrides[key.strip()] = parsed
    if getattr(opts, "extra_repeats", False):
        overrides["extra_repeats"] = True
    if getattr(opts, "coding_rate_ladder", False):
        overrides["coding_rate_ladder"] = True
    if getattr(opts, "coding_rate_var", False):
        overrides["coding_rate_var"] = True
    if getattr(opts, "tx_power_var", False):
        overrides["tx_power_var"] = True
    if getattr(opts, "no_adopt_hop_recommendation", False):
        overrides["adopt_hop_recommendation"] = False
    if dm_mode == "flood-only":
        overrides["next_hop_routing"] = False
    elif dm_mode == "m4-early-flood":
        overrides["early_flood_on_unverified"] = True
    return M.Profile(name, **overrides) if overrides else name


def _hot_store_size(opts):
    """The hot-store cap to hand every node, or None to let the platform mix decide.

    One constant drives the store and the congestion input; a platform mix overrides the flag.
    """
    if getattr(opts, "platform_mix", "uniform") != "uniform":
        return None
    return getattr(opts, "max_num_nodes", None)


def _index_bytes(text):
    """Parse `INDEX:BYTES` for a per-node item-frame body cap."""
    index, _, value = text.partition(":")
    return int(index), int(value)


DROP_CLASSES = (
    "position", "telemetry", "nodeinfo", "text", "dm",
    "store_forward", "node_status", "mesh_beacon", "neighbourinfo",
    "nodeinfo_directed", "position_directed", "routing", "traceroute",
    "neighbourinfo_nolora", "map_report",
    # the 21.7-day named profile's classes
    "nodeinfo_reply", "pki_dm", "routing_ack", "position_request",
)


def _drop_classes(text):
    """Parse `name[,name]` for the traffic classes a run removes from the air."""
    names = [name.strip() for name in text.split(",") if name.strip()]
    unknown = [name for name in names if name not in DROP_CLASSES]
    if unknown:
        raise argparse.ArgumentTypeError(
            "unknown traffic class: %s (choose from %s)"
            % (", ".join(unknown), ", ".join(DROP_CLASSES))
        )
    return names


class _NamedProfileAction(argparse.Action):
    """Record that the caller named a profile, so the default can resolve at fit time."""

    def __call__(self, parser, namespace, values, option_string=None):
        setattr(namespace, self.dest, values)
        setattr(namespace, "traffic_profile_named", True)


def _replay_tile_arg(text):
    if text == "auto":
        return text
    try:
        count = int(text)
    except ValueError:
        count = 0
    if count < 1:
        raise argparse.ArgumentTypeError("--replay-tile needs a positive integer or auto")
    return count


def build_parser(length_defaults=None):
    # Local: the vendored tree is on the path only once sfpp.mesh has resolved it.
    from lib.phy import PATH_LOSS_MODELS

    ap = LengthDefaultsParser()
    ap.set_defaults(traffic_profile_named=False)
    ap.add_argument("--hours", type=float, default=72.0)
    ap.add_argument("--nodes", type=int, default=60)
    ap.add_argument("--area", type=float, default=8000.0)
    ap.add_argument(
        "--min-dist",
        type=float,
        default=300.0,
        help="minimum spacing when placing nodes: two radios closer than this are one node for "
        "every purpose the sim measures",
    )
    ap.add_argument("--hop-limit", type=int, default=3)
    ap.add_argument("--router-fraction", type=float, default=0.1)
    ap.add_argument("--router-late-fraction", type=float, default=0.0)
    ap.add_argument("--client-base-fraction", type=float, default=0.0)
    ap.add_argument(
        "--favourite-routers",
        action="store_true",
        help="router-like nodes favourite each other, so relays between them keep their hop limit",
    )
    ap.add_argument(
        "--rebroadcast-mode",
        default=None,
        help="mesh-wide override for every node. Left unset, each node keeps its role default: a "
        "ROUTER on CORE_PORTNUMS_ONLY (NodeDB.cpp:1864) and every other role on ALL",
        choices=(
            M.REBROADCAST_ALL,
            M.REBROADCAST_ALL_SKIP_DECODING,
            M.REBROADCAST_LOCAL_ONLY,
            M.REBROADCAST_KNOWN_ONLY,
            M.REBROADCAST_CORE_PORTNUMS_ONLY,
            M.REBROADCAST_NONE,
        ),
    )
    ap.add_argument(
        "--client-base-mode",
        default="develop",
        choices=("current", "develop", "pr12545"),
        help="CLIENT_BASE duplicate/timing rules: current is the release-profile model, develop is "
        "the merged favourite-heard rule, pr12545 is the in-flight favourites-free direct/indirect "
        "fill-in",
    )
    ap.add_argument(
        "--rebroadcast-timing",
        default="current",
        choices=("current", "pr12544"),
        help="current SNR slots give high-SNR receivers the larger window; pr12544 reverses the rings",
    )
    ap.add_argument(
        "--relay-order",
        default="snr",
        choices=("snr", "flat"),
        help="contention ordering: snr ranks relays by the received SNR (firmware), flat drops "
        "the SNR term so only the random slot draw decides - an A/B on the first relayer",
    )
    ap.add_argument(
        "--opaque-hop-cost",
        default="current",
        choices=("current", "pr12459"),
        help="current always decrements an opaque relay's hop limit; pr12459 keeps it for a favourite router relay",
    )
    ap.add_argument(
        "--zero-hop-relay",
        default="current",
        choices=("current", "pr12289"),
        help="current drops a relay at hop limit 0; pr12289 lets a zero-cost eligible packet relay once more",
    )
    ap.add_argument(
        "--profile",
        default="2.8",
        choices=M.VERSIONS + ("legacy",),
        help="which firmware release series' MAC and routing rules to obey, each taken at the "
        "final release of that series; legacy is this transport's own pre-fold-in model, not a "
        "firmware version",
    )
    ap.add_argument(
        "--old-profile",
        default="legacy",
        choices=M.VERSIONS + ("legacy",),
        help="the rules the --legacy-fraction share of nodes runs instead of --profile",
    )
    ap.add_argument(
        "--trace-interval-s",
        type=int,
        default=0,
        help="sample every adaptive quantity per node this often, and keep the series. A "
        "converged mean and an oscillating one look identical at the end of a run; 0 disables it",
    )
    ap.add_argument(
        "--no-adopt-hop-recommendation",
        action="store_true",
        help="compute the hop recommendation but do not apply it, holding the feedback loop open "
        "as the control against a mesh whose nodes all adopt it",
    )
    ap.add_argument(
        "--traceroute-per-hour",
        type=float,
        default=0.0,
        help="route discoveries per node per hour. A reply teaches a next hop for every node "
        "beyond the learner in the route, so this is what next-hop routing costs to seed",
    )
    ap.add_argument(
        "--dm-transport",
        default="hop-by-hop",
        choices=("hop-by-hop", "flood", "transport"),
        help="route an addressed SR message through the transport: `flood` sends it as the "
        "firmware does, addressed with no want_ack so it floods within its hop limit, while "
        "`transport` runs a DM's next-hop routing and retry ladder; or walk a precomputed "
        "shortest path outside the transport, as every published chain-arm cost was measured",
    )
    ap.add_argument(
        "--dm-mode",
        default="directed-with-late-flood",
        choices=("flood-only", "directed-with-late-flood", "m4-early-flood"),
        help="how a DM escalates: never directed, directed until the last retry (the shipped "
        "behaviour), or flooding one retry sooner whenever the route is not verified (M4, which "
        "is written and compiled out)",
    )
    ap.add_argument(
        "--coding-rate-ladder",
        action="store_true",
        help="raise the coding rate on each retransmission - base, base+1, then 4/8 (branch "
        "CRCRRCRRR, no release has it)",
    )
    ap.add_argument(
        "--coding-rate-var",
        action="store_true",
        help="choose the coding rate per link from the margin the sender itself has heard: one step "
        "toward 4/5 where a link has margin to spend, one step toward 4/8 where it has not. Not in "
        "any release. Which way there is room depends on the preset (MeshRadio.h): 4/5 on the short "
        "and medium presets, 4/6 on NARROW_FAST, NARROW_SLOW and TINY_SLOW, 4/8 on LONG_TURBO, "
        "LONG_MODERATE and LONG_SLOW - so the three 4/6 presets are the only ones that can move both "
        "ways, and a step landing on the preset's own rate is recorded as no decision",
    )
    ap.add_argument(
        "--coding-rate-var-margin-db",
        type=float,
        default=10.0,
        help="the margin over sensitivity above which --coding-rate-var calls a link comfortable. "
        "The arm of that proposal: raising it makes more links count as weak",
    )
    ap.add_argument(
        "--tx-power-var",
        action="store_true",
        help="choose transmit power per addressed packet, coming down to leave "
        "--tx-power-var-headroom-db over sensitivity on the link it will use. Never up: the "
        "configured power is the ceiling a region allows. Not in any release",
    )
    ap.add_argument(
        "--tx-power-var-headroom-db",
        type=float,
        default=6.0,
        help="what --tx-power-var leaves on the link after coming down. The arm of that proposal",
    )
    ap.add_argument(
        "--tx-power-var-broadcast",
        action="store_true",
        help="let --tx-power-var reduce broadcasts too, sized to the weakest neighbour the sender "
        "has *heard*. Off by default because that is not the weakest neighbour it has: measured at "
        "24 nodes over an hour it costs text reach 0.532 -> 0.079, every reduction at the cap, since "
        "the peers a node has not heard yet are the ones it stops reaching. Kept as the honest "
        "measurement of the aggressive reading",
    )
    ap.add_argument(
        "--extra-repeats",
        action="store_true",
        help="RepeatScalingModule: tolerate a second heard copy of a text before cancelling our "
        "own queued rebroadcast, unless the mesh is busy (branch extra-repeats, no release has it)",
    )
    ap.add_argument(
        "--congestion-mode",
        default="adaptive",
        choices=("adaptive", "static"),
        help="adaptive recomputes the broadcast throttle per node from that node's own online "
        "count at the moment it sends, as the firmware does; static applies one mesh-wide "
        "coefficient for the whole run",
    )
    ap.add_argument(
        "--tm-rate-window-s",
        type=float,
        default=0.0,
        help="TrafficManagementModule's per-sender rate window in seconds; 0 disables the model. "
        "A packet over rate_limit_max_packets in the window is consumed and not relayed "
        "(TrafficManagementModule.cpp:1168-1183)",
    )
    ap.add_argument(
        "--tm-rate-max-packets",
        type=int,
        default=0,
        help="TrafficManagementModule's rate_limit_max_packets; 0 disables the model",
    )
    ap.add_argument(
        "--duty-cycle-percent",
        type=float,
        default=None,
        help="override the region's duty cycle for every node; unset uses the region's own limit, "
        "as Router.cpp:492-514 does",
    )
    ap.add_argument(
        "--no-duty-cycle",
        action="store_true",
        help="do not enforce the duty cycle; node_air_util_tx_percent is still reported",
    )
    ap.add_argument(
        "--util-gate",
        action="store_true",
        help="the firmware's utilisation gate for SF++ traffic: adverts and exchange starts "
        "under 25%% channel utilisation, every send under 40%%, both under half the region duty "
        "cycle. Off by default",
    )
    ap.add_argument(
        "--rx-busy-mode",
        dest="rx_busy_mode",
        default="legacy",
        choices=M.RX_BUSY_MODES,
        help="receive channel-busy accounting. `legacy` charges every frame above the CAD "
        "floor before decode; `firmware-split` charges only own TX, decoded receptions and the "
        "chosen payload-CRC share of above-sensitivity interference/PHY failures. Default legacy",
    )
    ap.add_argument(
        "--busy-union",
        dest="busy_union",
        default="exact",
        choices=M.BUSY_UNION_MODES,
        help="channel-busy interval merging. `exact` merges overlapping frames with bounded "
        "history and per-bucket credit; `legacy` keeps the latest-end rule. Default exact",
    )
    ap.add_argument(
        "--rx-crc-share",
        dest="rx_crc_share",
        type=_rx_crc_share,
        default=0.0,
        help="share (0-1) of above-sensitivity interference/PHY/capture failures charged as "
        "payload-CRC busy time under --rx-busy-mode firmware-split; 0 drops them, 1 keeps all. "
        "A non-zero share is refused under legacy because the dial is inert there. Default 0",
    )
    ap.add_argument(
        "--unseen-traffic-scale",
        dest="unseen_traffic_scale",
        type=_unseen_traffic_scale,
        default=0.0,
        help="scale (0-1) of load-only external frames charged as rx_unseen busy time from a "
        "per-node target map; 0 is off and leaves every other path unchanged. Default 0",
    )
    ap.add_argument(
        "--unseen-traffic-target-file",
        dest="unseen_traffic_target_file",
        default=None,
        help="JSON mapping world node indices to target channel-time points at scale 1; "
        "required when --unseen-traffic-scale > 0",
    )
    ap.add_argument(
        "--unmeasured-links",
        action="store_true",
        default=False,
        help="add the deterministic load-only sub-noise pair population from the topology's "
        "radio_model.path_loss fit; crossing frames charge rx_all and never deliver or hear. "
        "The reach mode is not implemented. Off by default",
    )
    ap.add_argument(
        "--unmeasured-density",
        dest="unmeasured_density",
        type=_unseen_traffic_scale,
        default=1.0,
        help="share (0-1) of unlinked ordered pairs selected by deterministic pair hash; "
        "default 1.0",
    )
    ap.add_argument(
        "--unmeasured-fade-db",
        dest="unmeasured_fade_db",
        type=_nonnegative_float,
        default=2.0,
        help="per-frame fading spread in dB for the unmeasured population; default 2.0",
    )
    ap.add_argument(
        "--unmeasured-shadow-db",
        dest="unmeasured_shadow_db",
        type=_nonnegative_float,
        default=M.UNMEASURED_SHADOW_SD_DB,
        help="per-pair static shadowing spread in dB around the path-loss median; "
        "default 18.728",
    )
    ap.add_argument(
        "--capture-lock",
        dest="capture_lock",
        default="consistent",
        choices=M.CAPTURE_LOCK_MODES,
        help="receiver-lock capture model. `consistent` resolves lock across all audible "
        "overlapping frames; `legacy` keeps the earliest-interferer comparison. Default consistent",
    )
    ap.add_argument(
        "--interval-units",
        dest="interval_units",
        default="firmware",
        choices=T.INTERVAL_UNITS_MODES,
        help="periodic interval helpers. `firmware` returns 3600/rate seconds and checks an "
        "explicit interval before role defaults; `legacy` keeps the old helper. Default firmware",
    )
    ap.add_argument(
        "--position-floor",
        dest="position_floor",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="hold a static position to the firmware's 6 h 6 min stationary floor. On by "
        "default, because the firmware's floor is unconditional (PositionModule.cpp); "
        "--no-position-floor is the off arm",
    )
    ap.add_argument(
        "--position-relay-dedup",
        dest="position_relay_dedup",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="drop an unchanged position a relay hears inside the 6 h TrafficManagement "
        "window. On by default, because relay-side dedup ships enabled (NodeDB.cpp); "
        "--no-position-relay-dedup is the off arm",
    )
    ap.add_argument(
        "--position-relay-dedup-share",
        dest="position_relay_dedup_share",
        type=float,
        default=1.0,
        help="share (0-1) of relays that run the 2.8.x position dedup; the rest relay every "
        "position. Default 1, every relay. A fixed hashed ranking picks them, so the sets nest",
    )
    ap.add_argument(
        "--position-truth",
        dest="position_truth",
        choices=("packet", "common"),
        default="packet",
        help="`common` draws each origin's position changes from one stream keyed by origin and "
        "candidate ordinal, so suppression and retries cannot move the truth; `packet` (default, "
        "byte-identical) draws them from the packet id",
    )
    ap.add_argument(
        "--position-priming",
        dest="position_priming",
        action="store_true",
        default=False,
        help="treat the warm-up as priming: every eligible relay keeps a shadow dedup history and "
        "each sender its stationary-floor state, nothing is dropped or held back, and the arm's "
        "dedup and floor settings take effect at the warm-up's end. Needs --warmup-hours",
    )
    ap.add_argument(
        "--position-freshness",
        dest="position_freshness",
        action="store_true",
        default=False,
        help="measure position freshness per origin and receiver (age of the last fix, share "
        "fresh within 15 min, 1 h, 6 h and 24 h, never-reached pairs, delay to a changed "
        "position) from the end of the warm-up; needs --position-truth common",
    )
    ap.add_argument(
        "--position-freshness-check-s",
        dest="position_freshness_check_s",
        type=float,
        default=900.0,
        help="seconds between freshness checks",
    )
    ap.add_argument("--length-defaults", choices=("legacy", "capture"),
                    default=length_defaults or LENGTH_DEFAULTS_MODE,
                    help="historical sizing defaults or linked capture models with paired demands")
    ap.add_argument("--paired-demand", action=argparse.BooleanOptionalAction, default=argparse.SUPPRESS)
    ap.add_argument("--length-model", choices=("normal", "empirical"), default=argparse.SUPPRESS)
    ap.add_argument("--length-profile", default=argparse.SUPPRESS)
    ap.add_argument("--replay-text-identity", choices=("off", "on"), default=argparse.SUPPRESS)
    ap.add_argument(
        "--payload-free-texts",
        dest="payload_free_texts",
        default=argparse.SUPPRESS,
        choices=("legacy", "ignore", "count"),
        help="payload-free replay text rows. count includes packet receipts only. `ignore` excludes them from received-text "
        "metrics and labels the ignored counts; `legacy` keeps their old None reception. "
        "Default count in capture mode, ignore in legacy mode",
    )
    ap.add_argument(
        "--dupe-reack",
        dest="dupe_reack",
        default="firmware",
        choices=M.DUPE_REACK_MODES,
        help="re-acknowledge a repeated addressed want_ack message. `firmware` re-sends the "
        "ACK when no ACK for that message is still queued; `legacy` keeps the old silence. "
        "Default firmware",
    )
    ap.add_argument(
        "--retry-defer-queued",
        dest="retry_defer_queued",
        default="firmware",
        choices=M.RETRY_DEFER_QUEUED_MODES,
        help="retransmission timer when the original is still in the TX queue. `firmware` "
        "defers without consuming an attempt or enqueuing a duplicate copy; `legacy` keeps the "
        "old duplicate retry. Default firmware",
    )
    ap.add_argument(
        "--prune-overlap",
        dest="prune_overlap",
        default="firmware",
        choices=M.PRUNE_OVERLAP_MODES,
        help="transmission prune filter. `firmware` retains entries by end time back to the "
        "earliest outstanding start, so in-flight frames keep overlapping interferers; `legacy` "
        "keeps the old start-time filter. Default firmware",
    )
    ap.add_argument(
        "--position-dedup-order",
        dest="position_dedup_order",
        default="firmware",
        choices=M.POSITION_DEDUP_ORDER_MODES,
        help="position dedup ordering. `firmware` runs duplicate and role handling first and "
        "filters fresh IDs only; `legacy` keeps the position filter first. Default firmware",
    )
    ap.add_argument(
        "--firmware-relay-retx",
        action="store_true",
        help="give an intermediate next-hop relay its own directed retransmission ladder and "
        "send the 0-hop ACK that stops it when the next hop is us. Off by default, so only the "
        "originator retries as before",
    )
    ap.add_argument(
        "--firmware-reply-construction",
        action="store_true",
        help="build replies as the firmware does: response hop limit from the request, inherit "
        "want_ack, RELIABLE priority, and the 3 min position/neighbour and 30 min NodeInfo reply "
        "throttles. Off by default",
    )
    ap.add_argument(
        "--firmware-nodeinfo-suppression",
        action="store_true",
        help="NodeInfoModule's 12 h requester suppression and its 30 min reply throttle, plus "
        "the new-node and channel-change NodeInfo triggers. Off by default",
    )
    ap.add_argument(
        "--firmware-nodeinfo-direct",
        action="store_true",
        help="TrafficManagement's cached NodeInfo direct answers: a router may answer a request "
        "within one hop from a <6 h key-proven entry, hop 0, with the per-requester/target/global "
        "throttles. Off by default (the firmware config is 0)",
    )
    ap.add_argument(
        "--hidden-dm-model", default=argparse.SUPPRESS, help="pooled hidden-request and residual-routing inference model",
    )
    ap.add_argument("--no-hidden-dm-model", dest="hidden_dm_model", action="store_const", const=None, default=argparse.SUPPRESS)
    ap.add_argument(
        "--hidden-dm-size-scale", type=float, default=1.0, help="scale inferred DM Data length before PKC overhead",
    )
    ap.add_argument(
        "--firmware-lengths", action=argparse.BooleanOptionalAction, default=argparse.SUPPRESS,
        help="calculate Routing ACK/NAK and store-forward heartbeat Data lengths; on in capture mode",
    )
    ap.add_argument(
        "--firmware-pki-failure",
        action="store_true",
        help="unknown-key encrypted packet to us sends PKI_UNKNOWN_PUBKEY NAK and our NodeInfo; "
        "an ACK to a keyed peer carries the 8-byte proof. Off by default",
    )
    ap.add_argument(
        "--firmware-traceroute-response",
        action="store_true",
        help="traceroute replies take the response hop limit, refuse a multi-hop broadcast "
        "request, and carry the per-hop SNR arrays. Off by default",
    )
    ap.add_argument(
        "--signature-policy",
        default=M.SIGNATURE_POLICY_COMPATIBLE,
        choices=(
            M.SIGNATURE_POLICY_COMPATIBLE,
            M.SIGNATURE_POLICY_BALANCED,
            M.SIGNATURE_POLICY_STRICT,
        ),
        help="config.security.packet_signature_policy for the mesh and every receiver: what a "
        "node sends and what it accepts under an unsigned or unverifiable packet",
    )
    ap.add_argument(
        "--archive-signature-policy",
        default=None,
        choices=(
            M.SIGNATURE_POLICY_COMPATIBLE,
            M.SIGNATURE_POLICY_BALANCED,
            M.SIGNATURE_POLICY_STRICT,
        ),
        help="signing policy for the designated archives only; unset follows --signature-policy, "
        "and --signed is the shorthand for BALANCED archives",
    )
    ap.add_argument(
        "--signing-policy-map",
        default="",
        help="per-node signing policy overrides, e.g. 3:STRICT,7:BALANCED; unset keeps the mesh default",
    )
    ap.add_argument(
        "--discard-unattested",
        action="store_false",
        dest="hold_unattested",
        default=True,
        help="a Strict archive discards an unattested recovered object's content (verified_hole) "
        "instead of holding it (held_undispensable, the default)",
    )
    ap.add_argument(
        "--warm-num-nodes",
        type=int,
        default=None,
        help="WARM_NODE_COUNT: identities kept for peers evicted from the hot store, so a DM to "
        "them still encrypts. Omit to size it from each node's board; 0 disables the tier",
    )
    ap.add_argument(
        "--legacy-fraction",
        type=float,
        default=0.0,
        help="share of nodes running --old-profile rather than --profile, for a mixed-version mesh",
    )
    ap.add_argument(
        "--profile-flag",
        action="append",
        default=[],
        metavar="NAME=VALUE",
        help="override one rule, repeatable. Specific pre-2.5 pathologies live here rather than as "
        "a profile, e.g. --profile-flag clamp_cw=true for the unclamped Arduino map() window",
    )
    ap.add_argument(
        "--admin-attempts",
        type=int,
        default=ADMIN_DEFAULT_ATTEMPTS,
        help="how many times an operator presses a configuration change before giving up. Not a "
        "firmware constant - the firmware has no retry loop here - so it is an assumption about the "
        "person. Each attempt gets the firmware's own 300 s outstanding-request window",
    )
    ap.add_argument(
        "--dm-per-hour",
        type=float,
        default=0.0,
        help="direct messages per originating node per hour. Zero by default, because every result "
        "published before this existed was measured without them. Ends are drawn from CLIENT and "
        "CLIENT_MUTE only - a router is infrastructure on a mast, and the addressed traffic it sees "
        "in the field is an admin session, which is modelled separately",
    )
    ap.add_argument(
        "--invisible-traffic-scale",
        type=float,
        default=0.0,
        help="add an invisible twin of every broadcast class at this multiple of its visible "
        "rate: on air and relayed, counted in chutil/airutil, but never uplinked, so it never "
        "enters observer_packets or the Target 1/3 counts (private-channel / PKI / unflagged "
        "traffic). On replay runs it also clones the replay outside rows at the same scale, "
        "keeping their source and host mix. 0 disables it",
    )
    ap.add_argument(
        "--outside-entry-mode",
        dest="outside_entry_mode",
        default="replay",
        choices=("replay", "hop0", "direct"),
        help="where replay outside rows enter the mesh. replay keeps each row's stored host "
        "and hop_limit (default, byte-identical); hop0 emits each row at one deterministic "
        "in-world capture hearer with the highest remaining hop_limit and that observed "
        "remaining value as hop_limit, keeping replay entry for rows with no in-world "
        "hearing; direct is the strict direct-hop-0 target-gateway sensitivity arm "
        "(hop_limit - 1, rows without a direct hearing dropped)",
    )
    ap.add_argument(
        "--replay-tile",
        dest="replay_tile",
        type=_replay_tile_arg,
        default=None,
        help="repeat the replay and the observer uptime mask this many times back to back, or `auto` "
        "for as many as the run needs, so a run longer than its capture window still has outside "
        "traffic and observers throughout; tile 0 is the untiled replay. Absent keeps the single "
        "window (default, byte-identical)",
    )
    ap.add_argument(
        "--outside-orphan-tail-hop",
        dest="outside_orphan_tail_hop",
        type=int,
        default=None,
        help="emit replay tail rows with no in-world capture hearing (frozen hop0 entry "
        "map has no host) at this hop_limit instead of the stored source median; absent "
        "keeps the stored hop_limit (default, byte-identical)",
    )
    ap.add_argument(
        "--source-fit",
        default=None,
        help="fit-window replay whose measured per-source hop_start and active-source set "
        "replace the role-based per-node assignment; a held-out replay is refused",
    )
    ap.add_argument(
        "--source-hop-map",
        default=None,
        help="index_map.json from a dense filtered world; translates the fit replay's old src "
        "indices and drops removed senders",
    )
    ap.add_argument(
        "--traffic-profile",
        default="default",
        action=_NamedProfileAction,
        choices=tuple(T.PROFILES),
        help="the traffic mix. `default` is the checked-in capture profile (broadcast, directed "
        "and NO_LORA at their measured per-role rates); `neutral` carries its role and per-hour "
        "rates but no per-node rates, so it fits any world; `broadcast-only` is the old mix with "
        "no directed traffic, for reproducing pre-profile runs; `westcoast` and `eastcoast` are "
        "the 21.7-day named mixes",
    )
    ap.add_argument(
        "--dm-originator-fraction",
        type=float,
        default=1.0,
        help="share of nodes anyone ever types on. Below 1.0 sprinkles unattended nodes - a solar "
        "repeater, a sensor, an owner who reads and never writes - which still relay everything and "
        "are still valid destinations, but never start a conversation",
    )
    ap.add_argument(
        "--archive-dms",
        action="store_true",
        help="put DMs in the archive as well as on the air. Off by default: SF++ archives broadcast "
        "text on the primary channel, so by default a DM is contention the archive cannot help with, "
        "and turning this on measures a protocol change rather than the shipped one",
    )
    ap.add_argument(
        "--drop-class",
        action="append",
        type=_drop_classes,
        default=[],
        metavar="NAME[,NAME]",
        help="remove a traffic class from the air while keeping its schedule draws, so every "
        "other class stays paired with the run without the flag; repeatable",
    )
    ap.add_argument(
        "--archive-class",
        action="append",
        default=[],
        choices=("position", "telemetry", "nodeinfo"),
        help="archive one more content class beside text, in its own class set; repeatable",
    )
    ap.add_argument(
        "--advertise-class",
        action="store_true",
        help="send routine adverts for the archived second class as well as text",
    )
    ap.add_argument(
        "--diurnal",
        default="commuter",
        choices=("flat", "sinusoid", "commuter"),
        help="time-of-day shape for human-driven traffic; device timers stay flat",
    )
    ap.add_argument("--start-hour", type=float, default=8.0)
    ap.add_argument(
        "--catch-up-hours",
        default="",
        help='defer reconciliation to the quiet hours, e.g. "02-06". Empty means reconcile any time',
    )
    ap.add_argument(
        "--no-congestion-scaling",
        action="store_true",
        default=True,
        help="disable the firmware's node-count broadcast scaling. On by default: the measured "
        "profiles are already post-scaling, so scaling them again would double-count it",
    )
    ap.add_argument(
        "--congestion-scaling",
        dest="no_congestion_scaling",
        action="store_false",
        help="apply the firmware's node-count coefficient; the non-neutral arm for a configured "
        "interval or a synthetic load",
    )
    ap.add_argument(
        "--hop-target-nodes",
        type=int,
        default=M.HopScaling.TARGET_AFFECTED_NODES,
        help="how many nodes the hop recommendation aims to reach - HopScalingModule's literal 40. "
        "The observed-hop experiment tunes it to 80; see --hop-assign observed",
    )
    ap.add_argument(
        "--congestion-pivot",
        type=int,
        default=T.CONGESTION_PIVOT,
        help="node count below which nothing throttles at all. The firmware's is 40, a literal in "
        "Default.h; raising it lets a larger mesh keep its intervals",
    )
    ap.add_argument(
        "--congestion-input",
        default="hotstore",
        choices=("hotstore", "truesize", "utilisation"),
        help="what drives the throttle: the hot store (what the firmware does, and saturates), "
        "true mesh size (the unbounded ideal), or measured channel utilisation",
    )
    ap.add_argument(
        "--sr-retries",
        type=int,
        default=2,
        help="retries per addressed hop before a reconciliation message is given up on",
    )
    ap.add_argument(
        "--broadcast-interval-s",
        type=float,
        default=None,
        help="one interval for every device class; 3600 is the firmware client default",
    )
    ap.add_argument(
        "--text-per-hour",
        type=float,
        default=None,
        help="texts each eligible node composes per hour (the mix's 1.2 by default). The load "
        "axis of the default campaign moves this and the device intervals together",
    )
    ap.add_argument(
        "--observed-per-role-rates",
        action="store_true",
        default=True,
        help="send position, telemetry and NodeInfo at the observed per-role frequency and sender "
        "spread (CLIENT, CLIENT_BASE, CLIENT_MUTE, ROUTER, ROUTER_LATE) instead of one population "
        "interval. On by default; an explicit --*-interval-s overrides it",
    )
    ap.add_argument(
        "--no-observed-per-role-rates",
        dest="observed_per_role_rates",
        action="store_false",
        help="the pre-spread base: one population interval per class, for reproducing old runs",
    )
    ap.add_argument(
        "--position-interval-s",
        type=float,
        default=None,
        help="a device's position broadcast interval; 3600 s is 1 per hour, the firmware default. "
        "Routers clamp to 12 h (43200 s) on the default channel",
    )
    ap.add_argument(
        "--telemetry-interval-s",
        type=float,
        default=None,
        help="a device's telemetry broadcast interval; 3600 s is 1 per hour, the firmware default. "
        "Routers default to 12 h, but an explicit value applies as configured",
    )
    ap.add_argument(
        "--role-assign",
        default="",
        help="role assignment from the topology: 'degree:<share>' puts ROUTER on the top "
        "<share> of nodes by distinct-neighbour count and CLIENT on the rest; off keeps the "
        "world's recorded roles",
    )
    ap.add_argument(
        "--density",
        type=float,
        default=1.0,
        help="the load axis as mesh density: n times the senders on the same nodes. Every rate "
        "is multiplied by n before congestion scaling, and the coefficient is read at n x "
        "N_online (Default.h:119-158): clients rise by n x coef(N)/coef(nN), routers, "
        "nodeinfo and texts by n. 1 is today's mesh",
    )
    ap.add_argument(
        "--nodeinfo-interval-s",
        type=float,
        default=None,
        help="a device's NodeInfo interval; 10800 s is 3 hours, the firmware default",
    )
    ap.add_argument(
        "--max-num-nodes",
        type=int,
        default=120,
        help="MAX_NUM_NODES. Bounds the congestion input as getNumOnlineMeshNodes does, and "
        "sizes every node's NodeDB and packet-history ring unless --platform-mix gives them "
        "boards of their own. 10 = STM32WL, 120 = nRF52840, 250 = 16MB ESP32-S3",
    )
    ap.add_argument(
        "--role-mix",
        default="",
        choices=[""] + sorted(M.ROLE_MIXES),
        help="assign roles from a measured census instead of --router-fraction. Empty keeps the "
        "old behaviour; westcoast-mesh-2026-08 is 1769 real nodes (60%% CLIENT, 18%% CLIENT_MUTE, "
        "16%% CLIENT_BASE, 4%% ROUTER, 3%% ROUTER_LATE)",
    )
    ap.add_argument(
        "--platform-mix",
        default="uniform",
        choices=sorted(set(M.PLATFORM_MIXES) | set(M.PLATFORM_HOT_STORE)),
        help="board mix, which sets each node's hot store: a named mix, or one board for all. "
        "uniform = every node at the 120-entry default, as before platforms were modelled",
    )
    ap.add_argument(
        "--siting-mix",
        default="uniform",
        choices=sorted(set(M.SITING_MIXES) | set(M.SITINGS)),
        help="where the nodes physically are, as a gain offset on every link: a named mix, or one "
        "siting for all. Not from the firmware and not measured - a stated assumption, and a large "
        "one, since roof and basement differ by 26 dB",
    )
    ap.add_argument(
        "--role-placement",
        default="degree",
        choices=["degree", "inverse", "random"],
        help="where the router-like roles go. degree puts them on the best-connected nodes, as an "
        "operator would; inverse puts them on the worst, which is what happens when someone flashes "
        "ROUTER onto the node they already own; random separates the role from its usual siting",
    )
    ap.add_argument(
        "--amplifier-mix",
        default="none",
        choices=sorted(set(M.AMPLIFIERS) | set(M.AMPLIFIER_MIXES)),
        help="power amplifiers, as separate transmit and receive gain: a PA gives 8-15 dB out and "
        "leaves the receive path unchanged or worse. Not from the firmware and not measured",
    )
    ap.add_argument(
        "--amplify-worst",
        type=float,
        default=0.0,
        help="fit a high amplifier to this share of the worst-connected nodes, after the links are "
        "built. The field pathology: the node nobody can hear gets a PA, and is then heard by "
        "everyone while still hearing almost nobody",
    )
    ap.add_argument(
        "--admin-probes-per-hour",
        type=float,
        default=0.0,
        help="attempt this many admin sessions per hour, mesh-wide, spread over 1..N hops of "
        "separation. A session is a PKI DM out and a reply back, and both legs must land",
    )
    ap.add_argument(
        "--admin-max-hops",
        type=int,
        default=5,
        help="the largest separation admin sessions are attempted at",
    )
    ap.add_argument(
        "--client-requests-per-hour",
        type=float,
        default=0.0,
        help="ordinary clients that ask an archive for missed texts (R1); 0 disables the path",
    )
    ap.add_argument(
        "--manual-catchup-0hop",
        action="store_true",
        help="N ordinary clients, off the air until the request, each ask one direct archive "
        "with hop limit 0; neighbours overhear and file the reply item frames",
    )
    ap.add_argument(
        "--manual-catchup-control",
        action="store_true",
        help="take the same clients off the air and return them, but send no request: the "
        "paired control for --manual-catchup-0hop",
    )
    ap.add_argument(
        "--manual-catchup-clients",
        type=int,
        default=2,
        help="how many direct clients send the 0-hop request",
    )
    ap.add_argument(
        "--manual-catchup-at-s",
        type=float,
        default=3600.0,
        help="simulated second at which the clients return and send their 0-hop request",
    )
    ap.add_argument(
        "--client-fraction",
        type=float,
        default=0.1,
        help="share of non-archive nodes that are clients when requests are enabled",
    )
    ap.add_argument(
        "--client-request-selection",
        default="nearest",
        choices=("nearest", "broadcast", "claim"),
        help="R1 addressed to the nearest archive, broadcast without a claim, or broadcast with the "
        "deterministic claim rule",
    )
    ap.add_argument(
        "--client-outage-hours",
        type=float,
        default=0.0,
        help="mean length of a client outage, drawn 0..2x; an assumption, not a measured "
        "distribution",
    )
    ap.add_argument(
        "--client-outages",
        type=int,
        default=1,
        help="outages per selected client, spaced through the run (P3/S6)",
    )
    ap.add_argument(
        "--client-page-cap",
        type=int,
        default=50,
        choices=(20, 50),
        help="archive-side page cap for a client request; the app's ask is clamped to it",
    )
    ap.add_argument(
        "--client-lane",
        default="none",
        choices=("none", "10", "20"),
        help="client replies' share of the 30-frame serve window; none is today's shared budget",
    )
    ap.add_argument(
        "--stretch",
        type=float,
        default=1.0,
        help="scale every distance in the mesh by this factor, about the centroid, after placement. "
        "Unlike --area it keeps the same nodes in the same arrangement, so an arm is paired with its "
        "own control; read report['stretch'], which is quoted against the unstretched link set",
    )
    ap.add_argument(
        "--noise-profile",
        default="none",
        choices=("none", "temporal", "transient", "periodic", "both", "all"),
        help="a noise floor that moves, on top of --noise-model's static one. temporal is a smooth "
        "field with a coherence time, and a packet is judged on the worst excursion its own airtime "
        "spans - so a long frame is disproportionately exposed. transient is episodic and spatial: "
        "an interferer switching on over part of the map. periodic is a regular emitter that wipes "
        "out whatever is in flight when it fires, which is the hardest length penalty of the three. "
        "both is temporal+transient; all adds periodic",
    )
    ap.add_argument(
        "--noise-pulse-interval-ms",
        type=float,
        default=10000.0,
        help="period of the periodic emitter. The chance a frame is caught is (airtime + pulse) / "
        "interval, so this and the preset's airtime together decide whether a preset is usable at "
        "all near one: at 10 s, LONG_MODERATE at a full payload is hit every single time",
    )
    ap.add_argument(
        "--noise-pulse-ms",
        type=float,
        default=200.0,
        help="how long the periodic emitter holds the channel each time it fires",
    )
    ap.add_argument(
        "--topology-file",
        default=None,
        help="an anonymised topology file from sfpp.topology_real: node indices, local metres, "
        "roles, archive flags and a directed SNR for every link. Its geometry decides the node "
        "count and its archive flags decide the archives",
    )
    ap.add_argument(
        "--topology-inclusion",
        choices=("all", "central"),
        default="central",
        help="central (default) keeps only the largest two-way live component at the run preset, before jitter, and reports included/excluded counts; archives outside it are refused. all keeps every topology-file node (legacy; add this to reproduce an old result)",
    )
    ap.add_argument(
        "--observer-uptime-mask",
        default=None,
        help="replay JSON with the held-out per-observer uptime mask; on a generator run, "
             "count a hearing only when that observer was up at the packet's send time",
    )
    ap.add_argument(
        "--replay",
        default=None,
        help="replay a captured packet schedule from this JSON instead of the traffic generator: "
        "times, classes and proxy entry hop limits, with the observer uptime mask; off by default",
    )
    ap.add_argument(
        "--scenario",
        default=None,
        help="ground under the mesh, and for a real snapshot its geometry too. A landform "
        "(flat, rolling, ridge, valleys, coastal, alpine) puts terrain under a generated mesh; "
        "a preset name (batumi) is a real mesh over real ground and decides its own node count; "
        "`map` cuts --bbox out of the public map. Omit for the flat world",
    )
    ap.add_argument(
        "--unlock-scenario",
        action="append",
        choices=("roles", "hop-limits", "all"),
        default=[],
        help="stop a real snapshot's recorded attributes outranking the command line, so an arm "
        "over them moves instead of reproducing the baseline. `roles` releases the recorded roles "
        "and mute flags to --role-mix and the role fractions; `hop-limits` releases the per-node "
        "limits to --hop-spread, --hop-limit and --hop-assign; `all` releases both. Repeatable. "
        "Recorded in report['ground']['unlocked'] because an unlocked run is a counterfactual on "
        "that geometry and not the mesh the snapshot describes",
    )
    ap.add_argument(
        "--mirror",
        type=int,
        default=1,
        help="tile a real scenario into this many mirrored copies, ground and all, to ask what a "
        "bigger mesh of the same kind of place does. Reflected rather than repeated, because a "
        "translated copy lands on terrain the grid never surveyed. Pairs across a seam are outside "
        "the range a fitted scenario's coefficients were trained on",
    )
    ap.add_argument(
        "--bbox",
        default=None,
        help="min_lat,min_lon,max_lat,max_lon, required by --scenario map",
    )
    ap.add_argument(
        "--scenario-limit",
        type=int,
        default=None,
        help="keep at most this many nodes from a --scenario map fetch",
    )
    ap.add_argument(
        "--no-terrain",
        action="store_true",
        help="keep a scenario's geometry but flatten its ground - the paired run that prices "
        "terrain on its own",
    )
    ap.add_argument(
        "--no-clutter",
        action="store_true",
        help="ignore the scenario's land-cover raster, keeping terrain",
    )
    ap.add_argument(
        "--no-link-calibration",
        action="store_true",
        help="drop the fitted RSSI correction. It is a ridge fit over one city's observed links, "
        "so a run asking what the ground alone does should say so",
    )
    ap.add_argument(
        "--offline",
        action="store_true",
        help="refuse network fetches for SRTM tiles and OSM land cover; use only what is cached",
    )
    ap.add_argument(
        "--duct-per-hour",
        type=float,
        default=0.0,
        help="tropospheric ducting episodes per hour. A duct is not a gift: it brings distant nodes "
        "into range, and the extra audience contends, collides and is written into NodeDBs and "
        "next_hops that outlive it. Read ducted_receptions beside lost_to_collision",
    )
    ap.add_argument(
        "--duct-gain-db",
        type=float,
        default=20.0,
        help="how much signal a duct adds at its peak; each episode draws half to full of this",
    )
    ap.add_argument(
        "--duct-ms",
        type=float,
        default=1800000.0,
        help="how long one ducting episode lasts",
    )
    ap.add_argument(
        "--noise-sigma-db",
        type=float,
        default=3.0,
        help="standard deviation of the temporal field, in dB",
    )
    ap.add_argument(
        "--noise-tau-ms",
        type=float,
        default=500.0,
        help="coherence time of the temporal field. This is the knob that decides how much longer "
        "packets suffer: a frame spanning many tau sees the worst of many excursions, one inside a "
        "single tau sees a flat offset. Set it near a short packet's airtime and the length effect "
        "disappears",
    )
    ap.add_argument(
        "--noise-transient-per-hour",
        type=float,
        default=6.0,
        help="transient excursions per hour, mesh-wide. Inert unless --noise-profile includes it",
    )
    ap.add_argument(
        "--noise-transient-db",
        type=float,
        default=8.0,
        help="depth of a transient excursion in dB, before its own 0.5-1.5x spread",
    )
    ap.add_argument(
        "--noise-transient-ms",
        type=float,
        default=30000.0,
        help="how long one transient excursion lasts",
    )
    ap.add_argument(
        "--noise-transient-radius",
        type=float,
        default=0.35,
        help="radius of a transient excursion as a fraction of the area's side, before its spread",
    )
    ap.add_argument(
        "--path-loss-model",
        default="3gpp-suburban",
        choices=sorted(PATH_LOSS_MODELS),
        help="path loss model. This was pinned to 3gpp-suburban with no way to change it; at 1.5 m "
        "antennas its exponent is 4.49 and the raw budget gives no link past about a kilometre, "
        "which is why a fitted scenario calibration replaces it rather than correcting it",
    )
    ap.add_argument(
        "--noise-model",
        default="thermal",
        choices=["thermal", "fixed"],
        help="thermal derives the noise floor from kTB + 6 dB NF for the preset's bandwidth, which "
        "is what the vendored sensitivity table was calculated with; fixed keeps the vendored "
        "single constant and reproduces runs made before this existed",
    )
    ap.add_argument(
        "--tx-power",
        type=float,
        default=None,
        help="transmit power in dBm, overriding the region's limit. The limit is a ceiling an "
        "operator may use, not one they must; turning it down with the geometry unchanged asks what "
        "a polite mesh costs",
    )
    ap.add_argument("--position-throttle", type=int, default=1)
    ap.add_argument("--telemetry-throttle", type=int, default=1)
    ap.add_argument(
        "--scale-area",
        action="store_true",
        help="grow the area with the node count so density is held constant, not conflated with size",
    )
    ap.add_argument(
        "--topology",
        default=None,
        choices=("uniform", "clustered", "corridor", "hub", "chain", "line", "mixed"),
        help="mesh shape; `mixed` draws the generator from the seed so a sweep samples shapes. "
        "Omit to get the reference world from the campaign command (pass --topology uniform for "
        "the old generated mesh); a direct Campaign() caller that names no shape gets uniform",
    )
    ap.add_argument(
        "--hop-assign",
        default="observed",
        choices=("observed", "centrality", "random"),
        help="observed is the measured per-role configured hop base; centrality is the "
        "operator-style spread (confounded with position); random isolates "
        "it; observed assigns the hearing-hop experiment's deterministic configured base",
    )
    ap.add_argument(
        "--no-hop-spread",
        dest="hop_spread",
        action="store_false",
        help="one hop limit for everyone; the control against --hop-spread",
    )
    ap.add_argument(
        "--hop-spread",
        dest="hop_spread",
        default=True,
        action="store_true",
        help="per-node hop limits 3-7 by centrality, instead of one value for everyone",
    )
    ap.add_argument(
        "--replay-ordering",
        default="tip",
        choices=("tip", "heard"),
        help="number a replayed object at the receiving tip, or file it by its heard_ago",
    )
    ap.add_argument(
        "--observers",
        type=int,
        default=6,
        help="ordinary nodes instrumented to report the bystander view",
    )
    ap.add_argument(
        "--provide-transport",
        default="dm",
        choices=("dm", "broadcast", "addressed"),
        help="item frames to the requester only (dm), to everyone (broadcast), or addressed and "
        "routed but readable and filed by overhearers on the channel (addressed)",
    )
    ap.add_argument(
        "--overhear-fraction",
        type=float,
        default=1.0,
        help="share of ordinary nodes that file an overheard SF++ frame; archives always do",
    )
    ap.add_argument(
        "--reply-hop-limit",
        default="fixed",
        choices=("fixed", "request-plus-1", "request-plus-2"),
        help="broadcast item-frame replies at the operator's fixed hop limit, or at the request's "
        "hops taken plus one or two",
    )
    ap.add_argument(
        "--advert-cadence",
        default="fixed",
        choices=("fixed", "scaled"),
        help="fixed keeps the base advert interval; scaled doubles after each matching, hole-free "
        "interval up to 8x and returns to base on a mismatch, an open hole or a new peer",
    )
    ap.add_argument(
        "--track-detection",
        action="store_true",
        help="record time from an object appearing at one archive to another archive first asking",
    )
    ap.add_argument(
        "--advert-hop-limit",
        default="fixed",
        choices=("fixed", "peer-table"),
        help="broadcast adverts at the operator's fixed hop limit, or at the farthest known peer "
        "archive's hops plus one, from the peer-archive table",
    )
    ap.add_argument(
        "--peer-expiry-s",
        type=float,
        default=PEER_EXPIRY_S,
        help="forget a peer archive not heard for this long (advert hop limit arm)",
    )
    ap.add_argument(
        "--serve-once",
        default=None,
        choices=("off", "skip", "broadcast-once"),
        help="skip an object already served to another requester inside the cooldown, or answer "
        "the second requester with one broadcast serve and then the cooldown",
    )
    ap.add_argument(
        "--serve-cooldown-s",
        type=float,
        default=900.0,
        help="serve-once cooldown; 0 is off, the firmware's ServeCooldownS default is 900 s",
    )
    ap.add_argument(
        "--listing-cooldown-s",
        type=float,
        default=900.0,
        help="with --hole-ledger, one whole-window listing per this cooldown",
    )
    ap.add_argument(
        "--hole-ledger",
        action="store_true",
        help="schedule repair from the hole ledger: adverts only add holes, one request in "
        "flight, doubling backoff, quarantine; off reproduces today's pull scheduling",
    )
    ap.add_argument(
        "--retry-jitter",
        action="store_true",
        help="jitter the hole ledger's retry backoff inside [base, max], as firmware S3 does",
    )
    ap.add_argument(
        "--advert-transport",
        default="broadcast",
        choices=("broadcast", "dm"),
        help="broadcast adverts and let anyone hear them, or DM each known peer",
    )
    ap.add_argument("--preset", default="LONG_FAST")
    ap.add_argument(
        "--region",
        default="US",
        help="regulatory region; sets the frequency plan, power ceiling and default duty cycle",
    )
    ap.add_argument(
        "--extra-loss",
        type=float,
        default=0.0,
        help="flat loss floor on every reception, on top of the modelled physics",
    )
    ap.add_argument(
        "--background-busy-percent",
        type=float,
        default=0.0,
        help="sensitivity arm: percent channel time with no packet, added to every node's utilisation",
    )
    ap.add_argument(
        "--background-collision",
        action="store_true",
        help="the background busy time also collides with mesh receptions: an external frame "
        "at the world's median link RSSI, lost by links below the capture threshold",
    )
    ap.add_argument(
        "--archive-selection",
        choices=("recorded", "greedy-bottom-fifth", "fringe-bottom-fifth", "fringe-routers"),
        default="recorded",
        help="recorded archives by uplink volume, greedy placement for the bottom fifth, or "
        "one archive per fringe cluster",
    )
    ap.add_argument(
        "--archive-order",
        default=None,
        help="comma-separated world indices in uplink-volume order; --servers takes a prefix",
    )
    ap.add_argument(
        "--second-channel-preset",
        default=None,
        help="channel B: a separate slot for SF++ catch-up at this preset (SHORT_FAST)",
    )
    ap.add_argument(
        "--second-channel-adverts",
        action="store_true",
        help="move SF++ adverts to channel B as well as the catch-up frames",
    )
    ap.add_argument(
        "--dual-radio-share",
        type=float,
        default=0.0,
        help="share of non-archive nodes with a second radio, so they hear channel A while on B",
    )
    ap.add_argument(
        "--back-channel",
        choices=("none", "evidence", "designed"),
        default="none",
        help="archive-to-archive links on channel B: evidence-only or designed within range",
    )
    ap.add_argument(
        "--second-channel-client-sessions",
        action="store_true",
        help="single-radio clients leave channel A for a catch-up session on channel B",
    )
    ap.add_argument(
        "--second-channel-gap-pull",
        action="store_true",
        help="a session asks only for the short IDs the last advert shows it lacks",
    )
    ap.add_argument(
        "--second-channel-session-interval-min",
        type=float,
        default=30.0,
        help="periodic client catch-up session interval on channel B, minutes",
    )
    ap.add_argument(
        "--second-channel-session-cap-s",
        type=float,
        default=20.0,
        help="longest a single-radio client stays on channel B for one session, seconds",
    )
    ap.add_argument(
        "--availability-k-router", type=float, default=None,
        help="v4 worlds: availability exponent for ROUTER/ROUTER_LATE/CLIENT_BASE receivers")
    ap.add_argument(
        "--availability-k-client", type=float, default=None,
        help="v4 worlds: availability exponent for client receivers")
    ap.add_argument(
        "--receiver-noise-db", type=float, default=0.0,
        help="raise the receiver noise floor by this many dB (physical-noise dial); 0 is the base")
    ap.add_argument(
        "--receiver-noise-roles", choices=("routers", "all"), default="routers",
        help="which receivers the --receiver-noise-db offset applies to")
    ap.add_argument(
        "--availability-k-client-base", type=float, default=None,
        help="v4 worlds: availability exponent for CLIENT_BASE receivers only; default follows "
             "the router exponent")
    ap.add_argument(
        "--availability-k",
        type=float,
        default=None,
        help="v4 worlds only: decode only when the link's presence draw passes, p = avail**k; "
        "off by default and for v3 worlds",
    )
    ap.add_argument(
        "--availability-model",
        choices=("exponent", "snr-penalty"),
        default="exponent",
        help="how an inferred link's presence is applied: the per-packet exponent draw, or a "
        "quiet-channel SNR penalty that the jitter and the moving noise floor then judge",
    )
    ap.add_argument(
        "--availability-penalty-offset",
        type=float,
        default=0.0,
        help="snr-penalty model only: additive dB on every inferred-link penalty (negative is "
        "stronger), the global knob replacing k",
    )
    ap.add_argument(
        "--availability-first-hop-only",
        action="store_true",
        help="v4 worlds only: apply the presence draw to the origin's own transmission only, "
        "letting a relayed copy propagate on the physical PER alone",
    )
    ap.add_argument(
        "--availability-after-first-hop",
        action="store_true",
        help="v4 worlds only: skip the presence draw on the origin's own transmission and apply "
        "it to later hops only (the complement of --availability-first-hop-only)",
    )
    ap.add_argument(
        "--availability-k-first-hop", type=float, default=None,
        help="v4 worlds only: presence exponent for the origin's own transmission; setting it "
        "or --availability-k-after-first-hop scopes the gate to the exponent's own hops",
    )
    ap.add_argument(
        "--availability-k-after-first-hop", type=float, default=None,
        help="v4 worlds only: presence exponent for every hop after the first; unset leaves "
        "later hops ungated when a first-hop exponent is given",
    )
    ap.add_argument(
        "--availability-h-first-hop", type=float, default=None,
        help="v4 worlds only: raw-availability exponent at the origin. Table/table-imputed links "
             "use it instead of K; with --availability-uniform-sources it multiplies every "
             "source's K instead. 1 is raw, 0 takes no draw, unset follows that hop's K",
    )
    ap.add_argument(
        "--availability-j-after-first-hop", type=float, default=None,
        help="v4 worlds only: raw-availability exponent after the first hop. Table/table-imputed "
             "links use it instead of K; with --availability-uniform-sources it multiplies every "
             "source's K instead. 1 is raw, 0 takes no draw, unset follows that hop's K",
    )
    ap.add_argument(
        "--availability-key",
        dest="availability_key",
        default="fixed",
        choices=M.AVAILABILITY_KEY_MODES,
        help="presence draw key. `seed` adds the run seed to tx|rx|packet_id so draws are "
        "reproducible per seed but differ across seeds; `fixed` keeps the legacy seed-free key. "
        "Default fixed",
    )
    ap.add_argument(
        "--availability-field", choices=("avail", "avail_base"), default="avail",
        help="v4 worlds only: which per-link availability field the presence gate uses. "
             "avail_base is the three-step value where the world carries one; the source "
             "labels stay the presence avail_source either way",
    )
    ap.add_argument(
        "--snr-stretch", dest="snr_stretch_s", type=float, default=None,
        help="topology worlds only: scale every directed link's stored SNR about "
             "--snr-stretch-pivot at load time: snr' = round(pivot + S*(snr-pivot), 3); "
             "S must be greater than 0. Unset leaves topology links untouched and draws nothing",
    )
    ap.add_argument(
        "--snr-stretch-pivot", dest="snr_stretch_pivot", type=float, default=-12.0,
        action=_SnrStretchPivotAction,
        help="topology worlds only: pivot in dB for --snr-stretch, default -12.0; refused "
             "without --snr-stretch",
    )
    ap.add_argument(
        "--hidden-population-scale", type=float, default=None,
        help="290_westcoast-v4-3-relays only: activate the frozen hidden-node overlay and "
             "the nested active hidden sender subset at this scale (0 = off identity, "
             "0.5/1.0/2.0 = 234/467/758 active); unset leaves the world byte-identical",
    )
    ap.add_argument(
        "--forward-avail-factor", type=float, default=None,
        help="v4 worlds only: direction dial for synthesised-forward links; each such row "
             "takes this factor (0-1) times its reverse pair's value in the selected "
             "--availability-field (avail_base rows use the reverse avail_base). Factor 1.0 "
             "is the reverse pair's value (cap to reverse), not the legacy identity; unset "
             "keeps the topology's legacy values byte-identical",
    )
    ap.add_argument(
        "--availability-uniform-sources", action="store_true",
        help="v4 worlds only: gate every link source at its hop's K, with H and J multiplying "
             "it; drops the table/table-imputed exemption so their raw value is scaled by K too",
    )
    ap.add_argument(
        "--availability-scale", type=float, default=1.0,
        help="v4 worlds only: multiply every gated link's probability by this, capped at 1; "
             "needs an exponent (K, per-hop K or H/J) to multiply",
    )
    ap.add_argument(
        "--availability-constant", type=float, default=None,
        help="v4 worlds only: the null model; every link with an availability uses this "
             "probability instead of its own value. Use alone, with no exponent or scale",
    )
    ap.add_argument(
        "--availability-class-scale", action="append", default=None, metavar="SOURCE=M",
        help="v4 worlds only: multiply one availability source label's value before the "
             "exponent; repeat for more labels",
    )
    ap.add_argument(
        "--relay-presence-base", type=float, default=None,
        help="v4 worlds only: multiply the selected availability on links touching a "
             "ROUTER/ROUTER_LATE endpoint by this factor, clamped to 0.02-0.98; "
             "1.0 is explicit identity, unset leaves the maps untouched",
    )
    ap.add_argument(
        "--availability-evidence-scale", action="append", default=None,
        metavar="EVIDENCE=M",
        help="v4 worlds only: multiply the selected availability on links whose topology "
             "evidence_class is EVIDENCE by M before the exponent, clamped to 0.02-0.98; "
             "repeat for more classes",
    )
    ap.add_argument(
        "--extra-loss-sensitivity",
        action="store_true",
        help="allow --extra-loss alongside v4 availability as a sensitivity arm",
    )
    ap.add_argument(
        "--warmup-hours",
        type=float,
        default=0.0,
        help="leave packets originated in the first N hours out of every metric; they still use air",
    )
    ap.add_argument(
        "--snr-jitter",
        action="store_true",
        help="add one Gaussian SNR offset per packet per directed link, from a seeded link stream; "
        "off by default and never drawn from the shared RNG",
    )
    ap.add_argument(
        "--snr-jitter-default-sd",
        type=float,
        default=M.SNR_JITTER_DEFAULT_SD_DB,
        help="jitter sd in dB for a link with no observed spread of its own",
    )
    ap.add_argument(
        "--reorder-ms",
        type=float,
        default=0.0,
        help="D18 divergent arrival: delay an archive's text filing by up to this many ms, so "
        "arrival-order counters see a different order at each archive",
    )
    ap.add_argument(
        "--burst-loss",
        type=float,
        default=0.0,
        help="chance a node is deaf for a whole burst window, instead of losing packets evenly",
    )
    ap.add_argument(
        "--burst-ms",
        type=float,
        default=60000.0,
        help="length of one deafness window; only bites a bucket when it approaches the fill time",
    )

    ap.add_argument(
        "--protocol",
        default=None,
        choices=("none", "chain", "sr", "sketch", "enum", "coded", "detector"),
        help="D1's arms: sketch (A, `sr` is the old name), enum (C), chain (D); none is the paired "
        "baseline and the campaign command's default. A direct Campaign() caller that names no "
        "protocol keeps the old `sr` default",
    )
    ap.add_argument(
        "--chain-walk-cap",
        type=float,
        default=4.0,
        help="abandon a walk after this many round trips per object, so a runaway is visible",
    )
    ap.add_argument(
        "--coded-interval-s",
        type=float,
        default=60.0,
        help="arm E's bucket-combination cadence",
    )
    ap.add_argument(
        "--backlog-limit",
        type=int,
        default=100,
        help="a follower more links behind than this dumps its chain and restarts from the tip",
    )
    ap.add_argument(
        "--rebroadcast-timeout-s",
        type=float,
        default=3600.0,
        help="re-inject a recovered original only if it is younger than this",
    )
    ap.add_argument("--baseline", action="store_true", help="no SF++ servers at all")
    ap.add_argument(
        "--role-archives",
        help="comma-separated archive positions to replay with --baseline",
    )
    ap.add_argument(
        "--role-authority",
        type=int,
        help="authority position to replay with --baseline",
    )
    ap.add_argument(
        "--servers",
        type=float,
        default=3,
        help="how many archives to place. A value below 1 is a share of the mesh instead of a "
        "count, so --servers 0.05 holds the archive density fixed as --mirror changes the node "
        "count. Strategies bounded by role (routers, beside-router, alternate-routers) cannot "
        "exceed the mesh's router count and say so when they fall short; random-any is bounded "
        "only by the number of nodes",
    )
    ap.add_argument("--place", default="spread", choices=sorted(Placement.BY_NAME))
    ap.add_argument("--hops-apart", type=int, default=3)
    ap.add_argument(
        "--place-stride",
        type=int,
        default=3,
        help="the step --place every-nth takes along the mesh's principal axis",
    )

    ap.add_argument(
        "--bucket-mode",
        default="local",
        choices=("global", "local", "content", "time", "window"),
        help="how a server numbers objects into buckets; `local` is the only real one",
    )
    ap.add_argument(
        "--window-size",
        type=int,
        default=32,
        help="objects in the sliding window for --bucket-mode window",
    )
    ap.add_argument(
        "--time-bucket-s",
        type=float,
        default=1800.0,
        help="window width for --bucket-mode time",
    )
    ap.add_argument("--capacity", type=int, default=4)
    ap.add_argument(
        "--sketch-capacity",
        type=int,
        default=0,
        help="Q2b: enum-advert sketch capacity 4/8/16; 0 keeps --capacity",
    )
    ap.add_argument(
        "--object-time",
        default="rx",
        choices=("rx", "stamped"),
        help="Q2b: rx = obj.rx_time + server clock; stamped = first archive sets a carried stamp",
    )
    ap.add_argument(
        "--retention-hours",
        default="",
        help="Q2b: per-archive time retention, e.g. 24 or 24,48,72; empty keeps the row cap only",
    )
    ap.add_argument(
        "--window-hours",
        type=float,
        default=0.0,
        help="Q2b: service window W in hours; 0 disables the W metrics",
    )
    ap.add_argument(
        "--window-margin-s",
        type=float,
        default=300.0,
        help="Q2b: newest in-flight margin excluded from W",
    )
    ap.add_argument(
        "--row-age-uncertainty-s",
        type=float,
        default=0.0,
        help="under --mvp, the largest extra per-row clock margin in seconds; the same object has "
        "the same margin at every archive, so both compute the same window set",
    )
    ap.add_argument(
        "--no-time-reference-fraction",
        type=float,
        default=0.0,
        help="under --mvp, the share of rows no clock can date; they take part in no window "
        "comparison and are evicted first",
    )
    ap.add_argument("--resend-missing-only", action="store_true")
    ap.add_argument("--overheard-recheck", action="store_true")
    ap.add_argument("--queue-busy-advert", action="store_true")
    ap.add_argument(
        "--pull-retry",
        action="store_true",
        help="Q6: retry a failed ENUM pull with 30 s doubling to 5 min, 8 attempts, giving up past W",
    )
    ap.add_argument(
        "--sfpp-relay-dedupe",
        action="store_true",
        help="a relay drops an SF++ item frame it already relayed (same message hash and frame) in 10 s",
    )
    ap.add_argument(
        "--sfpp-hop-by-reach",
        action="store_true",
        help="item frames use the requester's hops + 1 instead of the configured hop limit",
    )
    ap.add_argument(
        "--window-summary",
        default="off",
        choices=("off", "directed", "broadcast"),
        help="Q2d: add a W summary to adverts and request per-bucket digests on mismatch",
    )
    ap.add_argument(
        "--listen-only-archives",
        type=int,
        default=0,
        help="Q2d passive: mark the last N archives listen-only (no sends, only overheard)",
    )
    ap.add_argument(
        "--range-arm",
        default="off",
        choices=("off", "A", "B"),
        help="Q2e: on-demand stamped-time range sketch catch-up",
    )
    ap.add_argument(
        "--fallback",
        default="listing",
        choices=("listing", "range-split", "staged", "extension", "interval"),
        help="whole-window mismatch fallback: today's listing; hash-prefix range split "
        "(analysis §2.6); staged range listing with remainder decode (§2.5); sketch extension "
        "(§2.4); interval sketch request (§2.3)",
    )
    ap.add_argument(
        "--fallback-capacity",
        type=int,
        default=0,
        help="force the fallback sketch capacity instead of the advert's own; 0 keeps the advert's",
    )
    ap.add_argument(
        "--request-advert",
        action="store_true",
        help="replace the listing pull with a request advert: send the requester's interval "
        "sketch and let the archive decode and serve the gap directly; fall back to the listing",
    )
    ap.add_argument(
        "--reply-seq",
        action="store_true",
        help="carry request_id and reply x of y on item frames, so a lost reply is re-asked "
        "without waiting out the pull deadline",
    )
    ap.add_argument(
        "--range-capacity",
        default="32",
        choices=("32", "adaptive"),
        help="Q2e: fixed c=32 or adaptive from the reply count",
    )
    ap.add_argument(
        "--passive-bystander",
        type=int,
        default=0,
        help="Q2e: last N down/returning targets never send range, enum or item requests",
    )
    ap.add_argument(
        "--window-exchange",
        default="per-node",
        choices=("per-node", "per-node-suppress", "global"),
        help="whole-window exchange state: per-node follows the firmware (15 min idle timeout, then the "
        "next mismatching advert pulls again); per-node-suppress is sim 1.53.0 (a failed summary is "
        "refused until it changes); global is the model before 1.53.0",
    )
    ap.add_argument(
        "--advert-arm",
        default="B",
        choices=("B", "W"),
        help="Q2f: B content-bucket adverts, W one whole-window sketch advert",
    )
    ap.add_argument(
        "--passive-share",
        default="0",
        choices=("0", "50", "most"),
        help="Q2c: share of archives that never send range/enum/item requests",
    )
    ap.add_argument(
        "--holdoff-adverts",
        type=int,
        default=0,
        choices=(0, 1, 4),
        help="Q2c: hybrid passive archives become active after H advert intervals",
    )
    ap.add_argument(
        "--advert-window-max",
        type=int,
        default=48,
        help="lever: the largest advert window the exchange may size itself to",
    )
    ap.add_argument(
        "--advert-window-capacity",
        default=None,
        help="Q2f/Q2g: fixed capacity (default 48), adaptive from writes since the previous "
        "advert, or per-peer from the last decoded difference",
    )
    ap.add_argument(
        "--window-aware-capacity",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="size the whole-window sketch as max(writes, min(window count, 48)), the firmware's "
        "sfpp_window_capacity; --no-window-aware-capacity is the write-driven control. On by "
        "default under --mvp",
    )
    ap.add_argument(
        "--mvp",
        action="store_true",
        help="turn on the mechanics the shipped firmware runs: hole ledger, serve-once, listing "
        "and serve cooldowns, window-aware capacity, the over-capacity skip and addressed items",
    )
    ap.add_argument(
        "--item-dedupe",
        action="store_true",
        help="Q2h: at most one in-flight item request per hash, and splits/fallbacks skip requested/held items",
    )
    ap.add_argument(
        "--shrink-on-loss",
        action="store_true",
        help="Q2i Wsf: lower the advert cap and item-frame body while an archive's recent failure rate is high",
    )
    ap.add_argument(
        "--frame-body-max",
        type=int,
        default=FRAME_BODY_MAX,
        choices=(168, 128, 96, 64),
        help="fixed item-frame body cap; the shipped size is 168 B",
    )
    ap.add_argument(
        "--frame-body-max-node",
        type=_index_bytes,
        action="append",
        default=None,
        metavar="INDEX:BYTES",
        help="per-node item-frame body cap, as PortduinoGlue's sfpp_item_body_max is per process",
    )
    ap.add_argument(
        "--frame-ids-per-listing",
        type=int,
        default=None,
        choices=(40, 20, 10),
        help="short IDs per ENUM_PROVIDE listing frame; unset keeps the firmware's 40",
    )
    ap.add_argument(
        "--frame-ids-per-request",
        type=int,
        default=None,
        choices=(40, 20, 10),
        help="short IDs per ITEM_REQUEST frame; unset keeps one unsplit request",
    )
    ap.add_argument(
        "--length-loss-model",
        default="sim",
        choices=("sim", "none", "steep"),
        help="sim keeps _lost_to_phy's length term, none removes it, steep adds a crystal "
        "drift loss that grows with airtime",
    )
    ap.add_argument(
        "--steep-loss-tau-s",
        type=float,
        default=2.0,
        help="steep: drift coherence time in seconds, survival exp(-(airtime/tau)^gamma)",
    )
    ap.add_argument(
        "--steep-loss-exponent",
        type=float,
        default=1.0,
        help="steep: exponent on the airtime ratio; 1 is exponential in airtime",
    )
    ap.add_argument(
        "--text-lengths-csv",
        default=None,
        help="draw injected text lengths from this CSV's payload_len column, deterministically",
    )
    ap.add_argument(
        "--elapsed-windows",
        action="store_true",
        help="price whole-set advert and item-frame bytes by declared elapsed windows",
    )
    ap.add_argument(
        "--wage",
        action="store_true",
        help="per-archive declared retention and window, with scope-limited reconciliation",
    )
    ap.add_argument(
        "--wage-tomb",
        action="store_true",
        help="remember evicted hashes for a tombstone margin so an age edge causes no chase",
    )
    ap.add_argument(
        "--wage-standard-tiers",
        default="",
        help="map each retention to the largest standard window tier at or below it, e.g. 24,48",
    )
    ap.add_argument(
        "--wage-window-hours",
        default="from-retention",
        help="declared window: from-retention, or a fixed number of hours",
    )
    ap.add_argument(
        "--tomb-margin-s",
        type=float,
        default=None,
        help="how long an evicted hash stays a tombstone; defaults to --window-margin-s",
    )
    ap.add_argument(
        "--stamp-noise-s",
        type=float,
        default=0.0,
        help="fixed per-object, per-archive age error, drawn in +/- this many seconds",
    )
    ap.add_argument("--joiner-after-h", type=float, default=None)
    ap.add_argument("--joiner-old-h", type=float, default=24.0)
    ap.add_argument("--joiner-past-w-h", type=float, default=6.0)
    ap.add_argument("--joiner-objects", type=int, default=64)
    ap.add_argument("--joiner-window-h", type=float, default=24.0)
    ap.add_argument(
        "--joiner-retention-h",
        type=float,
        default=None,
        help="joiner retention when it differs from its window; defaults to --joiner-window-h",
    )
    ap.add_argument(
        "--scratch-promotion",
        default="on",
        choices=("on", "off"),
        help="promote live-heard scratch text into the reconciled bucket, so a follower does not "
        "fetch it back; off reproduces the pre-fix scratch-only behaviour",
    )
    ap.add_argument(
        "--coordination",
        default="leaderless",
        choices=("leaderless", "authority"),
        help="leaderless: every archive numbers, advertises and pulls (primary); authority: the "
        "G2 oracle cell with one stratum-0 writer",
    )
    ap.add_argument(
        "--absent-busiest",
        action="store_true",
        help="take the highest-degree archive off-air at placement; the T2/T7 bench scenarios exclude it from writer, targets and followers (D18)",
    )
    ap.add_argument("--short-id-bits", type=int, default=32)
    ap.add_argument(
        "--short-id-salt",
        default="none",
        choices=("none", "per-advert"),
        help="firmware short IDs, or a fresh 16-bit salt per advert (charged in the advert)",
    )
    ap.add_argument(
        "--ground-collision",
        action="store_true",
        help="force the first two objects onto one unsalted short ID, for the collision arm",
    )
    ap.add_argument(
        "--signed",
        action="store_true",
        help="run the archives under BALANCED instead of the default COMPATIBLE signing policy, "
        "so their broadcasts carry the 66-byte field; the rest of the mesh still follows "
        "--signature-policy and COMPATIBLE sends none since #12191",
    )
    ap.add_argument(
        "--trigger",
        default="bucket",
        choices=("bucket", "interval", "aimd", "bucket+interval"),
    )
    ap.add_argument("--resolve", default="hybrid", choices=("sketch", "enum", "hybrid"))
    ap.add_argument(
        "--busy-adverts",
        default="firmware",
        choices=("firmware", "8g"),
        help="firmware drops an advert that arrives mid-exchange; 8g remembers the behind bucket "
        "and pulls it next under the pacer",
    )
    ap.add_argument(
        "--advert-rotation",
        default="round-robin",
        choices=("round-robin", "newest", "8f"),
        help="round-robin is the firmware's one bucket per EnumInterval; 8f is newest-changed "
        "first plus an on-demand pull of the newest missing bucket",
    )
    ap.add_argument(
        "--bucket-slots",
        type=int,
        default=0,
        help="fixed advert rotation array for calibration; 0 walks the buckets held",
    )
    ap.add_argument(
        "--preload-drop",
        type=float,
        default=0.0,
        help="bench warm start: share of the shared preload each archive drops, seeded per "
        "archive; 0 is off",
    )
    ap.add_argument(
        "--chain-scratch",
        default="on",
        choices=("on", "off"),
        help="chain follower scratch/re-injection path; off forces the link walk",
    )
    ap.add_argument(
        "--chain-link-bytes",
        type=int,
        default=0,
        help="override the chain link frame size for calibration; 0 uses the object wire size",
    )
    ap.add_argument("--advert-interval-s", type=float, default=3600.0)
    ap.add_argument("--advert-max-interval-s", type=float, default=3600.0)
    ap.add_argument("--advert-jitter-s", type=float, default=30.0)
    ap.add_argument(
        "--change-adverts",
        action="store_true",
        help="D18: advertise a changed bucket, floored at half an EnumInterval between sends",
    )
    ap.add_argument(
        "--pacer-interval-s",
        type=float,
        default=20.0,
        help="one served frame per this many seconds, shared by every serving path (D11)",
    )
    ap.add_argument(
        "--pacer-window-s",
        type=float,
        default=600.0,
        help="the sliding window for --pacer-max-frames",
    )
    ap.add_argument(
        "--retention-rows",
        type=int,
        default=RETENTION_ROWS_DEFAULT,
        help="archive row cap; the oldest inserted rows are trimmed first (firmware 1,000)",
    )
    ap.add_argument(
        "--archive-frame-slots",
        type=int,
        default=FRAME_SLOTS_ARCHIVE,
        help="reassembly slots on an archive; the firmware's default is 2, the plan's 16 is a flag",
    )
    ap.add_argument(
        "--liar-archives",
        type=int,
        default=0,
        help="make this many archives lie about heard_ago_s by --liar-offset-s (D3/M9)",
    )
    ap.add_argument(
        "--liar-offset-s",
        type=float,
        default=3600.0,
        help="how far a lying archive moves its heard_ago_s claim",
    )
    ap.add_argument(
        "--clock-skew-ms",
        type=float,
        default=0.0,
        help="standard deviation of a deliberate per-archive clock offset, for D3/M9",
    )
    ap.add_argument(
        "--clock-rise-h",
        type=float,
        default=None,
        help="hour the host clock first reaches NTP, so a heal sweep starts then; unset is good from the start",
    )
    ap.add_argument(
        "--enum-advert-sketch",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="charge arm C's advert the firmware's 16-byte capacity-4 sketch (default on); "
        "--no-enum-advert-sketch is the plan's sketch-less detector",
    )
    ap.add_argument(
        "--pacer-budget",
        default="firmware",
        choices=("firmware", "d11"),
        help="firmware = one frame per 20 s with no window counter; d11 = 10 s and 30 per 10 min",
    )
    ap.add_argument(
        "--pacer-max-frames",
        type=int,
        default=0,
        help="served frames per archive per --pacer-window-s; 0 removes the count cap",
    )

    ap.add_argument("--seed", type=int, help="omit to draw one at random and record it")
    ap.add_argument("--repeats", type=int, default=1)
    ap.add_argument("--out", help="write the report JSON here")
    ap.add_argument(
        "--frame-trace",
        default=None,
        help="write one ndjson line per transmission from the delivery model, with each "
        "audience node's outcome; off by default",
    )
    ap.add_argument("--label", default="")
    ap.add_argument(
        "--no-d19-baseline",
        action="store_true",
        help="do not run the paired SF++-off campaign for D19 collateral",
    )
    ap.add_argument(
        "--no-charts",
        action="store_true",
        help="skip the charts a run renders beside its JSON",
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
        help="which PinSketch decoder to use. native is the default (the firmware's C++ over a "
        "pipe); python forces the transcription, the same decoder by test, for a comparison arm",
    )
    ap.add_argument(
        "--allow-dirty",
        action="store_true",
        help="run from a dirty tree; the result records dirty=true so it is never quoted as frozen",
    )
    ap.add_argument(
        "--reception-bin-s",
        type=int,
        default=0,
        help="bin reception and load into windows of this many simulated seconds and keep the "
        "series, so a diurnal cycle is readable rather than averaged away. 3600 is the natural bin "
        "for a multi-day run; 0 disables it and leaves the run identical to one made before this "
        "existed",
    )
    ap.add_argument(
        "--mesh-map",
        action="store_true",
        help="draw an SVG map of this run's mesh beside the JSON: positions, roles, archives, and "
        "the links a little fading would remove. Off by default because it is one file per run and "
        "a swept round is hundreds; needs --out",
    )
    SETUP.add_arguments(ap)
    SETUP.group_sfpp_arguments(ap)
    return ap


def run_once(opts, seed):
    from . import native_sketch
    from . import stamp as ST

    commit, dirty = ST.git_state()
    if dirty and not getattr(opts, "allow_dirty", False):
        raise SystemExit(
            "campaign refuses a dirty tree: commit or use a frozen worktree, or pass "
            "--allow-dirty"
        )
    # Build/ensure the decoder before the start stamp: the stamp covers the oracle, and a build
    # after it would make the run's two stamps differ.
    wants = getattr(opts, "decoder", None)
    decoder = native_sketch.activate(
        allow_fallback=getattr(opts, "allow_python_decoder", False) and wants != "native",
        force_python=wants == "python",
    )
    start_stamp = ST.compute()
    manifest = os.environ.get("SFPP_CAMPAIGN_MANIFEST")
    if manifest:
        mismatch = ST.manifest_mismatch(manifest, start_stamp)
        if mismatch:
            raise SystemExit(
                f"the campaign manifest stamp does not match this tree: {mismatch}"
            )
    campaign = Campaign(opts, seed)
    try:
        report = campaign.run()
        report["decoder"] = decoder
        report["dirty"] = dirty
        end_stamp = ST.compute()
        report["stamp"] = start_stamp
        report["stamp_start"] = start_stamp
        report["stamp_end"] = end_stamp
        report["stamp_ok"] = start_stamp["stamp"] == end_stamp["stamp"]
        report["invalid"] = not report["stamp_ok"]
        if not report["stamp_ok"]:
            report["invalid_reason"] = (
                "the code stamp changed between the start and the end of the run"
            )
        # Here rather than in main(): sweep.py calls run_once directly and writes its own JSON, so
        # stamping the commit further out left every swept result - which is all of them - unstamped.
        report["transport"] = AC.transport_pin()
        # Taken here because it needs the live mesh - positions, roles, the rssi matrix - none of
        # which the rest of the report carries. The points and links go in regardless of --out, so a
        # digest can hold a map the page draws itself; the SVG is written only when there is a
        # directory to write it beside.
        if getattr(opts, "mesh_map", False):
            from .meshmap import mesh_data, mesh_svg

            claim = {}
            if opts.out:
                path = os.path.join(
                    os.path.dirname(os.path.abspath(opts.out)),
                    "figures",
                    os.path.basename(opts.out).replace(".json", "") + f"-mesh-{seed}.svg",
                )
                os.makedirs(os.path.dirname(path), exist_ok=True)
                claim = mesh_svg(campaign, path)
                claim["path"] = os.path.basename(path)
                print(f"wrote {path}")
            claim.update(mesh_data(campaign))
            report["mesh_map"] = claim
        return report
    finally:
        campaign.close()


def resolve_defaults(opts):
    """The campaign command's defaults: the reference world, and SF++ off.

    Both are opt-out. An explicit --topology, --topology-file or --scenario keeps that world; any
    --protocol, --arm or --mvp keeps SF++. A direct Campaign() caller is not routed here, so its
    historical uniform-world and sketch defaults stay put.
    """
    if not opts.topology_file and not opts.scenario and opts.topology is None:
        opts.topology_file = str(RW.TOPOLOGY_PATH)
    if opts.protocol is None:
        opts.protocol = "sketch" if opts.mvp else "none"
    return opts


def main(argv=None):
    parser = build_parser()
    opts = resolve_defaults(parser.parse_args(argv))
    try:
        validate_availability_options(opts)
        validate_snr_stretch_options(opts)
        validate_outside_entry_options(opts)
        validate_source_fit_options(opts)
        validate_rx_busy_options(opts)
        M.validate_capture_lock(getattr(opts, "capture_lock", "consistent"))
        M.validate_position_dedup_order(getattr(opts, "position_dedup_order", "firmware"))
        M.validate_prune_overlap(getattr(opts, "prune_overlap", "firmware"))
        M.validate_retry_defer_queued(getattr(opts, "retry_defer_queued", "firmware"))
        M.validate_dupe_reack(getattr(opts, "dupe_reack", "firmware"))
        M.validate_availability_key(getattr(opts, "availability_key", "fixed"))
        T.validate_interval_units(getattr(opts, "interval_units", "firmware"))
        validate_unseen_traffic_options(opts)
        validate_unmeasured_options(opts)
        validate_hidden_population_options(opts)
    except ValueError as exc:
        parser.error(str(exc))
    # Native decoding where this tree can build it, the transcription where it cannot. Which one ran
    # is printed and recorded rather than inferred: the two produce identical numbers, so the only
    # symptom of a lost compiler would be runs that quietly got slower.
    reports = []
    for repeat in range(opts.repeats):
        seed = (
            opts.seed
            if opts.seed is not None
            else random.SystemRandom().randrange(1 << 31)
        )
        if opts.seed is not None and opts.repeats > 1:
            seed = opts.seed + repeat
        report = run_once(opts, seed)
        if report.get("decoder"):
            print(f"sketch decoding: {report['decoder']}")
        report["label"] = opts.label
        reports.append(report)
        summarise(report)
    if opts.out:
        os.makedirs(os.path.dirname(os.path.abspath(opts.out)), exist_ok=True)
        with open(opts.out, "w") as f:
            json.dump(reports if len(reports) > 1 else reports[0], f, indent=2)
        print(f"wrote {opts.out}")
        # The statistics report is written by the run that produced the numbers, not left as a
        # post-processing step: an unattended run has to leave a readable result behind on its own.
        text = "\n\n".join(R.report_one(r) for r in reports)
        text_path = os.path.join(
            os.path.dirname(os.path.abspath(opts.out)),
            "reports",
            os.path.basename(opts.out).replace(".json", "") + ".txt",
        )
        os.makedirs(os.path.dirname(text_path), exist_ok=True)
        with open(text_path, "w") as f:
            f.write(text + "\n")
        print(f"wrote {text_path}")
        if not opts.no_charts:
            # Rendered by the same call that produced the JSON, so a figure cannot lag a withdrawn
            # number.
            path = AC.auto(reports, opts.out, kind="run")
            if path:
                print(f"wrote {path}")
    if any(report.get("invalid") for report in reports):
        print("invalid run: the code stamp changed during the run", file=sys.stderr)
        return 75
    return 0


def summarise(report):
    base, traffic = report["baseline"], report["traffic"]
    # Named first, because a proposal read as firmware is the misreading this exists to prevent.
    if report.get("proposals"):
        print(f"PROPOSED FEATURES ENGAGED: {', '.join(report['proposals'])}")
        print("  no release ships these; this run is not a statement about firmware")
    print(
        f"seed {report['seed']}  {report['mesh']['nodes']} nodes  deg "
        f"{report['mesh']['mean_degree']:.1f}  util {traffic['channel_utilisation']:.0%}  "
        f"{traffic['text_objects']} texts  {report['wall_seconds']}s"
    )
    print(
        f"  baseline reception  mean {base['text_reception_mean']:.3f}  "
        f"median {base['text_reception_median']:.3f}  "
        f"ceiling {base['reach_ceiling_mean']:.3f}  "
        f"(beyond hops {base['missed_beyond_hop_limit']:.3f}, "
        f"lost within reach {base['missed_within_reach']:.3f})"
    )
    if "sfpp" in report:
        s = report["sfpp"]
        print(
            f"  servers {s['servers']}  separation {s['separation_hops']}  "
            f"held {s['held_fraction_mean']:.3f} (min {s['held_fraction_min']:.3f})  "
            f"union {s['union_fraction']:.3f}"
        )
        print(
            f"  adverts {s['adverts']} ({s['advert_bytes']} B)  moved {s['objects_moved']}  "
            f"decode fail {s['decode_failures']}  misdecode {s['misdecodes']}  "
            f"escalations {s['escalations']}  SR airtime {s['sr_airtime_share']:.1%}"
        )
        print(
            f"  SILENT LOSSES {s['silent_losses']}  "
            f"final audit {s['audit_checksum_agrees_sets_differ']}"
        )


if __name__ == "__main__":
    raise SystemExit(main())
