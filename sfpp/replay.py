"""Replay captured packets through the mesh instead of the traffic generator.

The packet time is the capture time (the window start maps to sim t=0), the class
comes from the port number, and a proxy packet keeps the hop limit it had left when
it entered the world. The schedule is installed on the generator by the campaign.
"""

import hashlib
import json
import math
import random
from pathlib import Path

BROADCAST = 0xFFFFFFFF
OUTSIDE_ENTRY_MODES = ("replay", "hop0", "direct")
HOP0_HOSTS_PATH = (Path(__file__).resolve().parent / "fixtures" /
                   "outside-entry-hop0-v43.json")

REPLAY_KIND = {1: "text", 3: "position", 4: "nodeinfo", 67: "telemetry",
               71: "neighbourinfo"}


def mask_observers(mask):
    """The world indices the capture mask scores; the pass line's observer set."""
    return {int(key) for key in (mask or {})}


def load(path):
    path = Path(path)
    with path.open() as handle:
        doc = json.load(handle)
    if doc.get("schema") != "sfpp-replay-length-overlay-v1":
        return doc
    base = doc["base"]
    if Path(base).name != base or not base.endswith("-legacy.json"):
        raise ValueError("length overlay base must be a published legacy replay name")
    data = (path.parent.parent / "fidelity" / base).read_bytes()
    if hashlib.sha256(data).hexdigest() != doc["base_sha256"]:
        raise ValueError("length overlay legacy replay digest differs")
    replay = json.loads(data)
    for packet, values in zip(replay["packets"], doc["lengths"], strict=True):
        length, source, bitfield = values
        if not isinstance(length, int) or isinstance(length, bool) or not 1 <= length <= 239:
            raise ValueError("invalid overlay Data length")
        if source not in ("decoded_reconstructed", "calculated", "empirical_node",
                          "empirical_class", "fallback", "wire_observed"):
            raise ValueError("invalid overlay length provenance")
        packet.update(length=length, length_source=source)
        if bitfield is None:
            packet.pop("bitfield_source", None)
        else:
            packet["bitfield_source"] = bitfield
    replay["length_note"] = doc["length_note"]
    return replay


def _finite_window(window, what):
    if (not isinstance(window, (list, tuple)) or len(window) != 2
            or not all(isinstance(t, (int, float)) and not isinstance(t, bool)
                       and math.isfinite(t) for t in window)
            or window[1] <= window[0]):
        raise ValueError(f"{what} needs a finite coverage window with an end after its start")
    return float(window[0]), float(window[1])


def _window_ns(window, what):
    start, end = _finite_window(window, what)
    return start, round((end - start) * 1_000_000_000)


def tile_count(spec, span_s, hours):
    """The tile count for --replay-tile: a positive integer, or `auto` to cover the run."""
    if spec == "auto":
        return max(1, math.ceil(hours * 3600.0 / span_s - 1e-9))
    if not isinstance(spec, int) or isinstance(spec, bool) or spec < 1:
        raise ValueError(f"--replay-tile needs a positive integer or auto, not {spec!r}")
    return spec


def tile_mask(data, count):
    """Repeat an observer mask `count` times; spans clipped to the window, half-open, merged.

    `data` is {"window": [start, end], "mask": {observer: [[a, b], ...]}}. Times are held as
    integer nanoseconds from the window start, so a span running over a seam merges exactly.
    """
    start, span = _window_ns(data.get("window"), "observer mask")
    mask = data.get("mask")
    if not isinstance(mask, dict):
        raise ValueError("observer mask must declare a mapping of observer to spans")
    out = {}
    for observer, spans in mask.items():
        if not isinstance(spans, (list, tuple)):
            raise ValueError("observer spans must be a list")
        clipped = []
        for interval in spans:
            if (not isinstance(interval, (list, tuple)) or len(interval) != 2
                    or not all(isinstance(t, (int, float)) and math.isfinite(t) for t in interval)
                    or interval[1] < interval[0]):
                raise ValueError("observer span needs a finite start and an end not before it")
            a = max(0, round((interval[0] - start) * 1_000_000_000))
            b = min(span, round((interval[1] - start) * 1_000_000_000))
            if a < b:
                clipped.append((a, b))
        clipped.sort()
        merged = []
        for tile in range(count):
            for a, b in clipped:
                a, b = a + tile * span, b + tile * span
                if merged and a <= merged[-1][1]:
                    merged[-1][1] = max(merged[-1][1], b)
                else:
                    merged.append([a, b])
        out[observer] = [[start + a / 1e9, start + b / 1e9] for a, b in merged]
    return dict(data, window=[start, start + count * span / 1e9], mask=out)


def occurrence_ref(packet):
    """The reference for a row's own draws: its tile occurrence, else its capture sampling ref."""
    return packet.get("occurrence_ref") or packet["sampling_ref"]


def tile_replay(data, count):
    """Repeat a replay `count` times back to back; tile 0 is the replay unchanged.

    Later tiles copy the rows inside the window with their capture identity (sampling ref, source,
    host, position key) intact, plus a `when_ms` and an `occurrence_ref` derived from the base ref,
    tile and copy ordinal for the row's own demand, text and clone draws.
    """
    start, span = _window_ns(data.get("window"), "replay")
    span_ms = span / 1e6
    base, ordinals = [], {}
    for row, packet in enumerate(data["packets"]):
        when = round((packet["t"] - start) * 1000.0, 6)
        if not 0.0 <= when < span_ms:
            continue
        key = _capture_identity_key(packet)
        ordinals[key] = ordinals.get(key, -1) + 1
        base.append((when, packet, key, ordinals[key]))
    packets = list(data["packets"])
    for tile in range(1, count):
        for when, packet, key, ordinal in base:
            copy = dict(packet, when_ms=when + tile * span / 1e6)
            copy["occurrence_ref"] = hashlib.sha256(
                f"replay-occurrence-v1|{key}|{tile}|{ordinal}".encode()).hexdigest()
            packets.append(copy)
    mask = tile_mask({"window": data["window"], "mask": data.get("mask") or {}}, count)
    out = dict(data, window=mask["window"], mask=mask["mask"], packets=packets)
    out["replay_tile"] = {"count": count, "span_ms": span_ms, "base_rows": len(base)}
    return out


def occurrences(data, duration_ms):
    """(when_ms, row, packet) for every replay row inside [0, duration_ms), in row order."""
    start = data["window"][0]
    span_ms = (data.get("replay_tile") or {}).get("span_ms")
    for row, packet in enumerate(data["packets"]):
        when = packet.get("when_ms")
        if when is None:
            when = round((packet["t"] - start) * 1000.0, 6)
            if span_ms is not None and when >= span_ms:
                continue
        if 0.0 <= when < duration_ms:
            yield when, row, packet


def _schedule(generator, duration_ms, keep):
    for when, row, packet in occurrences(generator.replay, duration_ms):
        if not keep(packet):
            continue
        if getattr(generator, "demand", None) is not None:
            token = (when, packet["src"], packet["portnum"], packet.get("dst"), occurrence_ref(packet))
            generator.demand.update((repr(token) + "\n").encode())
        generator.mesh.at(
            when,
            lambda packet=packet, row=row: emit(generator, packet, replay_row=row),
        )


def schedule(generator, duration_ms):
    """Lay every captured packet onto the mesh at its capture time."""
    _schedule(generator, duration_ms, lambda packet: True)


def _outside_row(packet):
    return bool(packet.get("proxy") or packet.get("tail") or packet.get("synthetic"))


def _capture_identity(packet):
    return (packet.get("source_id"), packet.get("capture_packet_id"), packet.get("t"))


def _capture_identity_key(packet):
    return packet.get("sampling_ref") or "|".join(str(part) for part in _capture_identity(packet))


def _hop0_digest(packet, host):
    key = "outside-entry-hop0|%s|%d" % (_capture_identity_key(packet), int(host))
    return hashlib.sha256(key.encode("utf-8")).digest()


def choose_hop0_host(packet, hosts):
    """Lowest SHA-256 digest over the row identity and host; tie by host index."""
    candidates = sorted({int(host) for host in (hosts or ())})
    if not candidates:
        return None
    return min(candidates, key=lambda host: (_hop0_digest(packet, host), host))


def load_outside_entry_map(path=None):
    """Load the frozen outside-entry host map and return (doc, file sha256)."""
    map_path = Path(path) if path is not None else HOP0_HOSTS_PATH
    data = map_path.read_bytes()
    doc = json.loads(data)
    if doc.get("schema") != "sfpp-outside-entry-hosts-v2":
        raise ValueError("not an outside-entry host map: %s" % map_path)
    return doc, hashlib.sha256(data).hexdigest()


def _outside_identity(packet):
    source_id, capture_id, when = _capture_identity(packet)
    return {"source_id": source_id, "capture_packet_id": capture_id, "t": when}


def apply_outside_entry(replay_doc, mode, entry_map):
    """Apply hop0 (first in-world hearer) or direct (strict hop-0) entry placement."""
    if mode not in ("hop0", "direct"):
        raise ValueError("unknown outside entry mode %r" % (mode,))
    table = entry_map[mode]
    hosts_by_identity = table["hosts"]
    entry_hop = table.get("entry_hop_limit") or {}
    packets, dropped, replay_rows, host_rows = [], [], [], {}
    placed = 0
    for packet in replay_doc["packets"]:
        if not _outside_row(packet):
            packets.append(packet)
            continue
        key = _capture_identity_key(packet)
        hosts = hosts_by_identity.get(key) or ()
        host = choose_hop0_host(packet, hosts)
        if host is None:
            if mode == "hop0":
                packets.append(packet)
                replay_rows.append(_outside_identity(packet))
            else:
                dropped.append(_outside_identity(packet))
            continue
        row = dict(packet)
        row["src"] = host
        if mode == "hop0":
            row["hop_limit"] = int(entry_hop[key])
        else:
            stored = packet.get("hop_limit")
            row["hop_limit"] = max(0, (0 if stored is None else int(stored)) - 1)
        packets.append(row)
        placed += 1
        host_rows[str(host)] = host_rows.get(str(host), 0) + 1
    out = dict(replay_doc)
    out["packets"] = packets
    report = {
        "mode": mode,
        "rows_placed": placed,
        "hop0_rows_replay_entry": len(replay_rows),
        "hop0_rows_dropped": len(dropped),
        "hop0_rows_replay_entry_identities": replay_rows,
        "hop0_rows_dropped_identities": dropped,
        "hop0_host_rows": {k: host_rows[k]
                           for k in sorted(host_rows, key=int)},
    }
    return out, report
def apply_orphan_tail_hop(replay_doc, hop_limit, entry_map):
    """Give tail rows with no in-world capture hearing one explicit hop_limit.

    The frozen entry map's hop0 hosts list is empty exactly when the packet had no
    in-world capture hearing; those rows keep a stored source-median budget that
    came only from non-world gateways.
    """
    table = ((entry_map or {}).get("hop0") or {}).get("hosts") or {}
    packets = []
    selected = changed = 0
    for packet in replay_doc["packets"]:
        if packet.get("tail") and _outside_row(packet):
            hosts = table.get(_capture_identity_key(packet))
            if hosts is not None and not hosts:
                selected += 1
                row = dict(packet)
                value = int(hop_limit)
                if row.get("hop_limit") != value:
                    changed += 1
                row["hop_limit"] = value
                packets.append(row)
                continue
        packets.append(packet)
    out = dict(replay_doc)
    out["packets"] = packets
    report = {
        "outside_orphan_tail_hop": int(hop_limit),
        "rows_selected": selected,
        "rows_changed": changed,
    }
    return out, report


def _invisible_clone_key(packet):
    """Stable capture identity for a replay row, independent of mutable row fields and order."""
    if packet.get("sampling_ref"):
        return "invisible-replay-v2|" + occurrence_ref(packet)
    return "invisible-replay-v1|%s|%s|%s" % (
        packet.get("source_id"), packet.get("capture_packet_id"), packet.get("t"))


def _invisible_clones(scale, packet):
    """How many invisible copies of one replay row this scale asks for.

    Deterministic per row on its own SHA-256 stream over the stable capture identity
    (source_id, capture_packet_id, t), no shared RNG: integer part always, fractional part by
    the row's identity draw. The copies keep the row's source and host.
    """
    if scale <= 0.0:
        return 0
    whole = int(math.floor(scale))
    frac = scale - whole
    count = whole
    if frac > 0.0:
        digest = hashlib.sha256(_invisible_clone_key(packet).encode("utf-8")).digest()
        draw = int.from_bytes(digest[:8], "little") / float(1 << 64)
        if draw < frac:
            count += 1
    return count


def _schedule_invisible_outside(generator, duration_ms, scale):
    if scale <= 0.0:
        return
    for when, _row, packet in occurrences(generator.replay, duration_ms):
        if not _outside_row(packet):
            continue
        for _copy in range(_invisible_clones(scale, packet)):
            generator.mesh.at(
                when,
                lambda packet=packet: emit(
                    generator, packet, replay_row=None, invisible=True
                ),
            )


def schedule_outside_invisible(generator, duration_ms, scale):
    """Lay invisible copies of the replay's outside rows onto the mesh."""
    _schedule_invisible_outside(generator, duration_ms, scale)


def schedule_proxy_tail(generator, duration_ms, invisible_scale=0.0):
    """Inject the replay's outside rows and synthetic emitters on top of the generator."""
    def keep(packet):
        return _outside_row(packet)

    _schedule(generator, duration_ms, keep)
    if invisible_scale > 0.0:
        _schedule_invisible_outside(generator, duration_ms, invisible_scale)


def row_origin_class(mesh, packet):
    """The origin class of a replay row: explicit label, canonical proxy/tail, else world class.

    Tail-host variants move tail rows to a hidden host and set proxy so the row stays an
    outside emitter; `hidden_host` keeps its canonical origin class as tail.
    """
    explicit = packet.get("origin_class")
    if explicit:
        return explicit
    if packet.get("hidden_host"):
        return "tail"
    if packet.get("proxy"):
        return "proxy"
    if packet.get("tail"):
        return "tail"
    if packet.get("synthetic"):
        return "synthetic"
    return mesh.node_origin_class(packet["src"])


def emit(generator, packet, replay_row=None, invisible=False):
    kind = packet.get("kind") or REPLAY_KIND.get(packet["portnum"], "other")
    origin_class = "invisible" if invisible else row_origin_class(generator.mesh, packet)
    source_ref = packet.get("source_id")
    refusal = {}
    position_fields = {}
    if packet.get("length_source"):
        position_fields["length_source"] = packet["length_source"]
    if packet.get("position_key") is not None:
        position_fields["position_key"] = packet.get("position_key")
    if packet.get("position_change_share") is not None:
        position_fields["position_change_share"] = packet.get("position_change_share")
    if (kind == "text" and not invisible and origin_class != "hidden"
            and getattr(generator, "replay_text_identity", False)):
        ref = packet.get("occurrence_ref") or packet.get("sampling_ref") or packet.get("capture_ref")
        if not ref:
            raise ValueError("replay text identity requires a stable sampling_ref")
        stream = random.Random(f"replay-text-v1|{ref}")
        position_fields["prepare_object"] = lambda p: generator.register_text(
            p, packet["length"], stream, replayed=True)
    proxy_flag = bool(packet.get("proxy", False))
    tail_flag = bool(packet.get("tail", False))
    if origin_class == "proxy":
        proxy_flag, tail_flag = True, False
    elif origin_class == "tail":
        proxy_flag, tail_flag = False, True
    out = generator.mesh.originate(
        packet["src"], packet["portnum"], packet["length"], kind=kind,
        hop_limit=packet.get("hop_limit"),
        destination=packet.get("dst", BROADCAST),
        want_ack=packet.get("want_ack", False),
        want_response=packet.get("want_response", False),
        no_lora=packet.get("nolora", False),
        reply_id=packet.get("reply_id", 0),
        skip_hop_policy=True,
        proxy=proxy_flag,
        tail=tail_flag,
        synthetic=bool(packet.get("synthetic", False)),
        origin_class=origin_class,
        source_ref=source_ref,
        replay_row=replay_row,
        invisible=invisible,
        **position_fields,
        refusal=refusal,
    )
    if invisible:
        if out is None:
            return
        if generator.warmup_until_ms and generator.mesh.now < generator.warmup_until_ms:
            generator.warmup_ids.add(out.id)
        return
    callback = getattr(generator, "replay_attempt_callback", None)
    if callback is not None and replay_row is not None:
        callback(
            replay_row, kind, origin_class, source_ref,
            out is not None, None if out is not None else refusal.get("reason"),
        )
    if out is None:
        return
    if generator.warmup_until_ms and generator.mesh.now < generator.warmup_until_ms:
        generator.warmup_ids.add(out.id)
    generator._count(kind, packet["src"])
