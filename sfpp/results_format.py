"""Formatting rules shared by the campaign-results writer and the local browser."""

from __future__ import annotations

HIGHER_BETTER = {
    "delivery_ratio",
    "reach_per_text",
    "m22_p50_nodes_per_text",
    "m14_texts_reached",
    "m23_completeness",
}
SHARE_METRICS = {
    "delivery_ratio",
    "reach_per_text",
    "m18_airtime_share",
}
PERCENT_METRICS = {"busiest_node_util_p90", "m11_busiest_node_channel_util_p90"}


def better_text(key):
    return "higher is better" if key in HIGHER_BETTER else "lower is better"


def metric_range(key, unit="raw"):
    if key in SHARE_METRICS:
        return 0.0, 1.0
    if key in PERCENT_METRICS or unit == "%":
        return 0.0, 100.0
    return 0.0, None


def _fmt(value, unit):
    if value is None:
        return "-"
    if abs(value) >= 1000:
        return f"{value:,.0f}"
    places = 3 if unit in ("share", "x") else 2
    return f"{value:.{places}f}"


def clamp_interval(row, key, unit="raw"):
    """Return the row with its interval clamped to the metric's physical range."""
    if not row:
        return None
    lo, hi = metric_range(key, unit)
    low, high = row.get("lo"), row.get("hi")
    clamped = False
    if isinstance(low, (int, float)) and low < lo:
        low, clamped = lo, True
    if isinstance(high, (int, float)) and hi is not None and high > hi:
        high, clamped = hi, True
    return dict(row, lo=low, hi=high, clamped=clamped)


def format_interval(row, key, unit="raw"):
    """Mean and a 95% CI, or the mean alone with the reason the CI is not shown."""
    if not row:
        return "-"
    mean = _fmt(row.get("mean"), unit)
    n = row.get("n")
    if n is not None and n < 3:
        return f"{mean} (n={n}; CI needs n≥3)"
    if row.get("lo") is None or row.get("hi") is None:
        return f"{mean} (n={n if n is not None else '?'})"
    clamped = clamp_interval(row, key, unit)
    text = f"{mean} [{_fmt(clamped['lo'], unit)}, {_fmt(clamped['hi'], unit)}] (n={n})"
    return text + (" clamped" if clamped["clamped"] else "")


def decision_text(decision):
    """One sentence per cell, without printing the chosen arm twice."""
    decision = decision or {}
    arm = decision.get("arm")
    reason = (decision.get("reason") or "").strip()
    if arm is None:
        return f"no verdict (rule: {reason or 'none'})"
    if reason.startswith(str(arm) + " "):
        reason = reason[len(str(arm)) + 1 :]
    return f"decision: {arm}" + (f" - {reason}" if reason else "")
