"""Back-fill excluded gateway counts only where a public gateway uploaded the packet."""

import collections


def backfill(hearings, public_uploads, excluded=None, calibration=None):
    """Per excluded gateway: heard packets and packets also uploaded publicly.

    `calibration` maps an excluded gateway to the private-broker observer that hears it; when
    supplied, its rows are reported under the excluded gateway's id.
    """
    excluded = None if excluded is None else {int(g) for g in excluded}
    out = collections.defaultdict(lambda: {"heard": 0, "backfilled": 0})
    for packet, gateways in hearings.items():
        uploaded = bool(public_uploads.get(packet))
        for gateway in gateways:
            gateway = int(gateway)
            if excluded is not None and gateway not in excluded:
                continue
            key = int((calibration or {}).get(gateway, gateway))
            out[key]["heard"] += 1
            if uploaded:
                out[key]["backfilled"] += 1
    return dict(out)
