"""Back-fill excluded gateway counts only where a public gateway uploaded the packet."""

import collections


def backfill(hearings, public_uploads):
    """Per gateway: heard packets and packets also uploaded by a public gateway."""
    out = collections.defaultdict(lambda: {"heard": 0, "backfilled": 0})
    for packet, gateways in hearings.items():
        uploaded = bool(public_uploads.get(packet))
        for gateway in gateways:
            out[gateway]["heard"] += 1
            if uploaded:
                out[gateway]["backfilled"] += 1
    return dict(out)
