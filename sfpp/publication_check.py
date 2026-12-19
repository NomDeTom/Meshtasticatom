"""Checks on a published replay or mask, driven by the manifest's declared durations.

A published window must last what the manifest says (`duration_s`, or its own entry in
`durations_s`) and hold its mask spans and packets to the window plus the 300 s half-window.
The check against real capture dates stays in the private preflight, not here.
"""
import math

HALF_WINDOW_S = 300
DEFAULT_DURATION_S = 21600


def expected_duration(name, manifest):
    """Declared duration of one published file; manifests without one are 6 h."""
    return (manifest.get("durations_s") or {}).get(name, manifest.get("duration_s", DEFAULT_DURATION_S))


def problems(name, doc, manifest):
    """What is wrong with one published replay or mask document; empty when it is fine."""
    window = doc.get("window")
    if (not isinstance(window, (list, tuple)) or len(window) != 2
            or not all(isinstance(t, (int, float)) and math.isfinite(t) for t in window)):
        return ["window is missing or malformed"]
    lo, hi = window
    found = []
    if hi - lo != expected_duration(name, manifest):
        found.append(f"window lasts {hi - lo:g} s, manifest declares {expected_duration(name, manifest):g} s")
    for spans in (doc.get("mask") or {}).values():
        if not all(lo - HALF_WINDOW_S <= a <= b <= hi + HALF_WINDOW_S for a, b in spans):
            found.append("mask span outside the window and its half-window")
            break
    for row in doc.get("packets") or ():
        if not lo <= row["t"] < hi:
            found.append("packet time outside the window")
            break
    return found
