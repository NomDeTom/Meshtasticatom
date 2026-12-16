"""Replay captured packets through the mesh instead of the traffic generator.

The packet time is the capture time (the window start maps to sim t=0), the class
comes from the port number, and a proxy packet keeps the hop limit it had left when
it entered the world. The schedule is installed on the generator by the campaign.
"""

import json

BROADCAST = 0xFFFFFFFF

REPLAY_KIND = {1: "text", 3: "position", 4: "nodeinfo", 67: "telemetry",
               71: "neighbourinfo"}


def mask_observers(mask):
    """The world indices the capture mask scores; the pass line's observer set."""
    return {int(key) for key in (mask or {})}


def load(path):
    with open(path) as handle:
        return json.load(handle)


def _schedule(generator, duration_ms, keep):
    data = generator.replay
    start = data["window"][0]
    for row, packet in enumerate(data["packets"]):
        if not keep(packet):
            continue
        when = round((packet["t"] - start) * 1000.0, 6)
        if when < 0.0 or when >= duration_ms:
            continue
        generator.mesh.at(
            when,
            lambda packet=packet, row=row: emit(generator, packet, replay_row=row),
        )


def schedule(generator, duration_ms):
    """Lay every captured packet onto the mesh at its capture time."""
    _schedule(generator, duration_ms, lambda packet: True)


def schedule_proxy_tail(generator, duration_ms):
    """Inject the replay's outside rows and synthetic emitters on top of the generator."""
    _schedule(
        generator,
        duration_ms,
        lambda packet: bool(
            packet.get("proxy") or packet.get("tail") or packet.get("synthetic")
        ),
    )


def row_origin_class(mesh, packet):
    """The origin class of a replay row: outside flags first, else the sender's world class."""
    if packet.get("proxy"):
        return "proxy"
    if packet.get("tail"):
        return "tail"
    if packet.get("synthetic"):
        return "synthetic"
    return mesh.node_origin_class(packet["src"])


def emit(generator, packet, replay_row=None):
    kind = packet.get("kind") or REPLAY_KIND.get(packet["portnum"], "other")
    origin_class = row_origin_class(generator.mesh, packet)
    source_ref = packet.get("source_id")
    refusal = {}
    position_fields = {}
    if packet.get("position_key") is not None:
        position_fields["position_key"] = packet.get("position_key")
    if packet.get("position_change_share") is not None:
        position_fields["position_change_share"] = packet.get("position_change_share")
    out = generator.mesh.originate(
        packet["src"], packet["portnum"], packet["length"], kind=kind,
        hop_limit=packet.get("hop_limit"),
        destination=packet.get("dst", BROADCAST),
        want_ack=packet.get("want_ack", False),
        want_response=packet.get("want_response", False),
        no_lora=packet.get("nolora", False),
        reply_id=packet.get("reply_id", 0),
        skip_hop_policy=True,
        proxy=bool(packet.get("proxy", False)),
        tail=bool(packet.get("tail", False)),
        synthetic=bool(packet.get("synthetic", False)),
        origin_class=origin_class,
        source_ref=source_ref,
        replay_row=replay_row,
        **position_fields,
        refusal=refusal,
    )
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
