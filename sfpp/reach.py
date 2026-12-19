"""Three-state reach at the gateways: heard, missed, unknown.

A packet is heard at a gateway if that gateway decoded it and was up in the capture
mask. A gateway that was up but did not decode it missed it; one that was not up is
unknown whatever the sim did, and is left out of both numerator and denominator.
"""


def states(heard, up, observers):
    """Per-packet counts over the gateway set (observers outside the set are ignored)."""
    obs = set(observers)
    u = set(up) & obs
    h = set(heard) & u  # a gateway the capture mask says was down cannot hear
    return {
        "heard": len(h),
        "missed": len(u - h),
        "unknown": len(obs - u),
    }


def aggregate(rows):
    """Sum the per-packet states and derive the heard and unknown shares."""
    heard = sum(row["heard"] for row in rows)
    missed = sum(row["missed"] for row in rows)
    unknown = sum(row["unknown"] for row in rows)
    return {
        "heard": heard,
        "missed": missed,
        "unknown": unknown,
        "heard_share": heard / (heard + missed) if heard + missed else None,
        "unknown_share": (unknown / (heard + missed + unknown)
                          if heard + missed + unknown else None),
    }


def parts(direct, heard, up, observers):
    """Split a packet's heard set into the direct (hop 0) and relayed parts, same up mask."""
    return states(direct, up, observers), states(heard - direct, up, observers)


def hop_states(at_hop, up, observers):
    """Per-packet heard sets split by the observer's hop count: 1, 2, and 3+."""
    groups = {"1": set(at_hop.get(1, ())), "2": set(at_hop.get(2, ())), "3+": set()}
    for hop, heard in at_hop.items():
        if int(hop) >= 3:
            groups["3+"].update(heard)
    return {label: states(heard, up, observers) for label, heard in groups.items()}


def up_at(mask, window, observer, sim_ms, half_open=False):
    """Whether an observer was up at a packet's sim time, mapped onto the capture window.

    `sim_ms` is the mesh clock; sim t=0 maps to `window[0]`, exactly as replay lays packets out.
    No mask means every observer counts. A tiled mask is explicit (`half_open`): spans are
    [a, b), and an observer with no span is down.
    """
    if not window or (not mask and not half_open):
        return True
    epoch = float(window[0]) + float(sim_ms) / 1000.0
    if half_open:
        return any(float(a) <= epoch < float(b) for a, b in mask.get(str(observer), ()))
    return any(float(a) <= epoch <= float(b) for a, b in mask.get(str(observer), ()))
