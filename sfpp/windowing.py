"""The arithmetic of the sketch-windowing fallbacks, kept out of the event loop.

The analysis's fallbacks are range arithmetic: how many hash-prefix ranges a difference needs,
how many stages of a range listing leave the remainder decodable, how far a sketch must be
extended, and where the shared interval starts. These are pure functions so the hand-computed
tests state the analysis's examples directly; `campaign.py` charges and schedules the frames.
"""

import math

HASH_BITS = 16


def hash_prefix(sid, depth):
    """The top `depth` bits of a 16-bit short ID, the analysis's content-derived range."""
    depth = max(0, min(HASH_BITS, int(depth)))
    if depth == 0:
        return 0
    return int(sid) >> (HASH_BITS - depth)


def range_depth(d_hat, capacity):
    """D = ceil(log2(d_hat / c)), so each range's expected difference fits the sketch."""
    d_hat = max(0, int(d_hat))
    capacity = max(1, int(capacity))
    if d_hat <= capacity:
        return 0
    return max(1, int(math.ceil(math.log2(d_hat / capacity))))


def range_buckets(sids, depth):
    """Group short IDs into their hash-prefix ranges, preserving the range order."""
    buckets = {}
    for sid in sids:
        buckets.setdefault(hash_prefix(sid, depth), []).append(sid)
    return [buckets[key] for key in sorted(buckets)]


def staged_stages(group_sizes, capacity):
    """How many complete ranges a staged listing sends before the remainder fits, and that size.

    The analysis's 179-object/d=108 example with four 27-object ranges and c=48 takes three
    ranges: 108 -> 81 -> 54 -> 27, and 27 decodes.
    """
    capacity = max(1, int(capacity))
    remaining = sum(max(0, int(size)) for size in group_sizes)
    stages = 0
    for size in group_sizes:
        if remaining <= capacity:
            break
        remaining -= max(0, int(size))
        stages += 1
    if remaining > capacity:
        stages += 1
    return stages, remaining


def extension_target(capacity, d_hat, cap=48):
    """Double the sketch capacity from `capacity` until it can hold `d_hat`, capped at `cap`.

    Returns the target capacity and the number of doubling round trips.
    """
    capacity = max(1, int(capacity))
    d_hat = max(0, int(d_hat))
    cap = max(capacity, int(cap))
    target = capacity
    rounds = 0
    while target < d_hat and target < cap:
        target = min(cap, target * 2)
        rounds += 1
    return target, rounds


def extension_bytes(capacity, target):
    """The reply carries only the new sums: 4 B per syndrome."""
    return max(0, int(target) - int(capacity)) * 4


def interval_bounds(now_ms, own_window_ms, peer_window_ms, margin_ms):
    """The shared interval: the shorter of the two declared windows, with the edge margin."""
    own = max(0.0, float(own_window_ms or 0.0))
    peer = max(0.0, float(peer_window_ms or 0.0))
    spans = [span for span in (own, peer) if span > 0]
    span = min(spans) if spans else own
    return float(now_ms) - span, float(now_ms) - float(margin_ms or 0.0)
