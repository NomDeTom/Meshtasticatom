"""One self-contained page for a finished campaign: what changed, by how much, and is it real.

A campaign leaves result JSONs in one directory, and the questions a reader asks are always the
same three. What did the campaign decide? For each metric, how far is each arm from the baseline,
per seed, and does the interval cross zero? For a load sweep, what does each preset do as the load
rises? This module answers those in that order on one page, with a drill-down to the per-seed table
and the manifests at the bottom. It is generated from the results directory alone - no server, no
network, no second document - so a results branch can rebuild it after the raw runs are pruned.

The page is deliberately one document. The archive explorer (`sfpp.explorer`) answers a different
question - how a sweep changed across nights - and stays for that; this page is the per-campaign
view that replaces the ad-hoc `analysis.txt` / `paired.txt` / `decision.md` trio.

Usage:
    python3 -m sfpp.results_view RESULTS_DIR
    python3 -m sfpp.results_view RESULTS_DIR --out SOMEWHERE --title "my campaign"
"""

from __future__ import annotations

import argparse
import html
import json
import math
import re
import statistics
from dataclasses import dataclass
from pathlib import Path

from . import scorecard as SC
from .campaign_runner import metrics_of

PAGE = "view.html"
FIGURES = "figures"

# Okabe-Ito, safe for the common colour-vision deficiencies on light and dark backgrounds.
PALETTE = ("#0072B2", "#D55E00", "#009E73", "#CC79A7", "#E69F00", "#56B4E9", "#4B4B4B")
FAMILIES = ("delivery", "latency", "airtime", "collisions", "protocol")
FAMILY_TITLES = {
    "delivery": "Delivery",
    "latency": "Latency and repair",
    "airtime": "Airtime and utilisation",
    "collisions": "Collisions and relays",
    "protocol": "Protocol cost",
}
LOAD_ORDER = ("quiet", "light", "steady", "busy", "heavy", "saturated")


@dataclass(frozen=True)
class Metric:
    key: str
    label: str
    unit: str
    family: str
    higher_better: bool


METRICS = (
    Metric("delivery_ratio", "Text delivery ratio", "share", "delivery", True),
    Metric("reach_per_text", "Reach per text", "share", "delivery", True),
    Metric("latency_p50_s", "Delivery latency p50", "s", "latency", False),
    Metric("latency_p90_s", "Delivery latency p90", "s", "latency", False),
    Metric("m13_tau90_s", "M13 catch-up tau90", "s", "latency", False),
    Metric("m16_p90_s", "M16 repair p90", "s", "latency", False),
    Metric("m22_p50_nodes_per_text", "M22 nodes per text p50", "nodes", "delivery", True),
    Metric("m14_texts_reached", "M14 texts reached", "texts", "delivery", True),
    Metric("sfpp_airtime_s", "SF++ relay airtime", "s", "airtime", False),
    Metric("m18_airtime_share", "M18 relay airtime share", "share", "airtime", False),
    Metric("channel_utilisation", "Channel utilisation", "x", "airtime", False),
    Metric("busiest_node_util_p90", "Busiest node utilisation p90", "%", "airtime", False),
    Metric("airtime_text_s", "Text airtime", "s", "airtime", False),
    Metric("airtime_position_s", "Position airtime", "s", "airtime", False),
    Metric("airtime_telemetry_s", "Telemetry airtime", "s", "airtime", False),
    Metric("collisions", "Packets lost to collision", "pkts", "collisions", False),
    Metric("relays", "Relayed packets", "pkts", "collisions", False),
    Metric("serve_once_refusals", "Serve-once refusals", "refusals", "protocol", False),
    Metric("item_retries", "Item retries", "retries", "protocol", False),
)
METRIC = {metric.key: metric for metric in METRICS}

# The metrics the sweep small multiples draw, in the order a reader should meet them.
SWEEP_METRICS = (
    "delivery_ratio",
    "latency_p50_s",
    "latency_p90_s",
    "channel_utilisation",
    "busiest_node_util_p90",
    "collisions",
    "relays",
    "airtime_text_s",
    "airtime_position_s",
    "airtime_telemetry_s",
    "sfpp_airtime_s",
)


def _json(path):
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return None


def _interval(values):
    """Mean and a two-sided 95% t-interval, or the min/max when there are too few seeds."""
    clean = [value for value in values if isinstance(value, (int, float))]
    if not clean:
        return None
    mean = statistics.mean(clean)
    if len(clean) == 1:
        return {"n": 1, "mean": mean, "lo": None, "hi": None, "sd": None}
    sd = statistics.stdev(clean)
    t95 = SC._t95(len(clean) - 1) if hasattr(SC, "_t95") else 1.96
    half = t95 * sd / math.sqrt(len(clean))
    return {"n": len(clean), "mean": mean, "lo": mean - half, "hi": mean + half, "sd": sd}


def _cell_from_stem(stem):
    match = re.search(r"__s(\d+)", stem)
    if not match:
        return None, None
    prefix = stem[: match.start()]
    cell = prefix.split("__")[-1]
    return cell, int(match.group(1))


def _arm_from_name(path, fallback):
    stem = path.stem
    match = re.search(r"__s\d+(?:-noabs)?__(.+)$", stem)
    if match and match.group(1) not in ("off",):
        return match.group(1)
    return fallback


def load_campaign(directory):
    """Everything the page needs from a results directory: manifest, spec, results, decisions."""
    directory = Path(directory)
    manifest = _json(directory / "manifest.json") or {}
    summary = _json(directory / "summary.json") or {}
    spec = _json(directory / "spec.json") or {}
    metrics_file = _json(directory / "hop-limits-metrics.json") or {}
    decisions = summary.get("decision") or metrics_file.get("decisions") or []

    entries = []
    for path in sorted(directory.glob("*/*.json")):
        if path.name in ("paired.json", "manifest.json", "summary.json", "spec.json"):
            continue
        result = _json(path)
        if not isinstance(result, dict) or not SC.looks_like_result(result):
            continue
        cell, seed = _cell_from_stem(path.stem)
        if cell is None or seed is None:
            continue
        parent = path.parent.name
        baseline = result.get("baseline") is True
        noabs = bool(result.get("no_absence")) or path.stem.endswith("-noabs")
        kind = "off" if baseline else ("noabs" if noabs else "on")
        arm = "off" if kind == "off" and parent == "off" else parent
        if parent == "off":
            arm = _arm_from_name(path, "off")
        entries.append(
            {
                "path": str(path),
                "result": result,
                "cell": cell,
                "seed": seed,
                "arm": arm,
                "kind": kind,
                "metrics": metrics_of(result),
            }
        )

    arms = list(spec.get("arms") or manifest.get("arms") or [])
    if not arms:
        arms = sorted({entry["arm"] for entry in entries if entry["kind"] == "on" and entry["arm"] != "off"})
    cells = list(spec.get("cells") or manifest.get("cells") or [])
    if not cells:
        seen = {entry["cell"] for entry in entries}
        if seen and all(cell in LOAD_ORDER for cell in seen):
            cells = [cell for cell in LOAD_ORDER if cell in seen]
        else:
            cells = sorted(seen)
    rule = spec.get("rule") or manifest.get("rule") or summary.get("rule") or {}
    baseline = rule.get("baseline") or manifest.get("baseline")
    if not baseline or baseline not in arms:
        baseline = "fixed" if "fixed" in arms else (arms[0] if arms else None)
    return {
        "directory": directory,
        "manifest": manifest,
        "summary": summary,
        "spec": spec,
        "decisions": decisions,
        "entries": entries,
        "arms": arms,
        "cells": cells,
        "rule": rule,
        "baseline": baseline,
    }


def differences(campaign):
    """metric -> cell -> arm -> the per-seed differences from the baseline arm."""
    runs = {}
    for entry in campaign["entries"]:
        if entry["kind"] != "on":
            continue
        runs[(entry["cell"], entry["arm"], entry["seed"])] = entry["metrics"]
    baseline = campaign["baseline"]
    baseline_arm = campaign.get("baseline") or ""
    out = {}
    for metric in METRICS:
        for cell in campaign["cells"]:
            seeds = sorted(seed for (c, arm, seed) in runs if c == cell and arm == baseline)
            if not seeds:
                continue
            for arm in campaign["arms"]:
                if arm == baseline_arm:
                    continue
                diffs = []
                for seed in seeds:
                    other = runs.get((cell, arm, seed))
                    base = runs.get((cell, baseline_arm, seed))
                    if not other or not base:
                        continue
                    left, right = other.get(metric.key), base.get(metric.key)
                    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
                        diffs.append({"seed": seed, "diff": left - right, "base": right})
                if diffs:
                    out.setdefault(metric.key, {}).setdefault(cell, {})[arm] = diffs
    return out


def _fmt(value, places=3):
    if value is None:
        return "-"
    if abs(value) >= 1000:
        return f"{value:,.0f}"
    if abs(value) >= 10:
        return f"{value:.1f}"
    return f"{value:.{places}f}".rstrip("0").rstrip(".")


def _signed(value, unit, places=3):
    if value is None:
        return "-"
    text = _fmt(abs(value), places)
    sign = "+" if value > 0 else ("-" if value < 0 else "")
    if unit == "share":
        return f"{sign}{_fmt(abs(value) * 100, 1)} pp"
    return f"{sign}{text} {unit}".strip()


def _svg_open(width, height, title, extra_class=""):
    return (
        f'<svg class="chart {extra_class}" xmlns="http://www.w3.org/2000/svg" '
        f'width="{width}" height="{height}" viewBox="0 0 {width} {height}" '
        f'role="img" aria-label="{html.escape(title)}">'
        f"<title>{html.escape(title)}</title>"
        f"<style>{SVG_STYLE}</style>"
    )


SVG_STYLE = """
svg { --ink: #1b1b1b; --muted: #666; --grid: #d9d9d6; --accent: #0072B2; --warn: #B8860B; }
text { font-family: ui-sans-serif, -apple-system, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; }
.axis { stroke: var(--grid); stroke-width: 1; }
.zero { stroke: var(--ink); stroke-width: 1.2; stroke-dasharray: 3 2; }
.threshold { stroke: var(--warn); stroke-width: 1; stroke-dasharray: 2 3; }
.dot { fill: var(--accent); }
.bar { stroke: var(--accent); stroke-width: 1.6; stroke-linecap: round; }
.band { fill: var(--accent); opacity: 0.16; }
.tick { fill: var(--muted); font-size: 9px; }
.label { fill: var(--ink); font-size: 9.5px; }
.small { fill: var(--muted); font-size: 8.5px; }
.line { fill: none; stroke-width: 1.8; stroke-linecap: round; stroke-linejoin: round; }
@media (prefers-color-scheme: dark) {
  svg { --ink: #e8e8e4; --muted: #9a9a94; --grid: #3a3a38; --accent: #56B4E9; --warn: #E69F00; }
}
"""


def _difference_svg(metric, cells, by_cell, baseline, condition):
    """One dot-and-interval row per (cell, arm), zero marked, thresholds and units named."""
    rows = []
    for cell in cells:
        for arm in sorted(by_cell.get(cell, {})):
            diffs = by_cell[cell][arm]
            interval = _interval([row["diff"] for row in diffs])
            if interval:
                rows.append((cell, arm, interval, diffs))
    if not rows:
        return None
    lo = min(min(row["diff"] for row in diffs) for _, _, _, diffs in rows)
    hi = max(max(row["diff"] for row in diffs) for _, _, _, diffs in rows)
    threshold_marks = _threshold_marks(metric, condition, rows)
    if threshold_marks:
        lo = min(lo, min(threshold_marks))
        hi = max(hi, max(threshold_marks))
    span = hi - lo
    pad = span * 0.08 if span else max(abs(lo), abs(hi), 1.0) * 0.1
    lo, hi = min(lo, 0) - pad, max(hi, 0) + pad
    if hi <= lo:
        hi = lo + 1.0
    width = 940
    left, right = 300, 24
    top, row_h = 34, 24
    height = top + row_h * len(rows) + 34
    scale = (width - left - right) / (hi - lo)

    def x(value):
        return left + (value - lo) * scale

    parts = [_svg_open(width, height, f"{metric.label}: change from {baseline}")]
    parts.append(f'<text class="label" x="{left}" y="18" font-size="11" font-weight="600">'
                 f'{html.escape(metric.label)}</text>')
    direction = "higher is better" if metric.higher_better else "lower is better"
    threshold_note = " · rule threshold dashed" if threshold_marks else ""
    parts.append(
        f'<text class="small" x="{width - right}" y="18" text-anchor="end">'
        f'{direction} · change from {html.escape(str(baseline))}, per-seed mean and 95% CI · '
        f'{html.escape(_unit_label(metric.unit))}{threshold_note}</text>'
    )
    parts.append(f'<line class="axis" x1="{left}" y1="{top - 4}" x2="{left}" y2="{height - 26}" />')
    parts.append(f'<line class="zero" x1="{x(0):.1f}" y1="{top - 4}" x2="{x(0):.1f}" y2="{height - 26}" />')
    for index, (cell, arm, interval, diffs) in enumerate(rows):
        y = top + index * row_h + row_h / 2
        parts.append(f'<text class="label" x="{left - 8}" y="{y + 3:.1f}" text-anchor="end">'
                     f'{html.escape(cell)} · {html.escape(arm)}</text>')
        parts.append(f'<line class="axis" x1="{left}" y1="{y:.1f}" x2="{width - right}" y2="{y:.1f}" />')
        if interval["lo"] is not None:
            parts.append(f'<line class="bar" x1="{x(interval["lo"]):.1f}" y1="{y:.1f}" '
                         f'x2="{x(interval["hi"]):.1f}" y2="{y:.1f}" />')
        parts.append(f'<circle class="dot" cx="{x(interval["mean"]):.1f}" cy="{y:.1f}" r="3.4" />')
        base = statistics.mean([row["base"] for row in diffs])
        for mark in _row_thresholds(metric, condition, base):
            parts.append(f'<line class="threshold" x1="{x(mark):.1f}" y1="{y - 7:.1f}" '
                         f'x2="{x(mark):.1f}" y2="{y + 7:.1f}" />')
        parts.append(f'<title>{html.escape(cell)} {html.escape(arm)}: '
                     f'{html.escape(_signed(interval["mean"], metric.unit))}, '
                     f'{interval["n"]} seed(s)</title>')
        parts.append(f'<text class="tick" x="{width - right}" y="{y + 3:.1f}" text-anchor="end">'
                     f'{html.escape(_signed(interval["mean"], metric.unit))}</text>')
    for index in range(5):
        value = lo + (hi - lo) * index / 4
        parts.append(f'<text class="tick" x="{x(value):.1f}" y="{height - 12}" text-anchor="middle">'
                     f'{html.escape(_signed(value, metric.unit, 2))}</text>')
    parts.append("</svg>")
    return "".join(parts)


def _row_thresholds(metric, condition, baseline_value):
    """The rule's marks for one row, in the metric's own difference units."""
    if not condition or baseline_value is None:
        return []
    marks = []
    for name in ("within", "drop_at_least"):
        value = condition.get(name)
        if isinstance(value, (int, float)):
            marks.append(-float(value) * baseline_value)
            if name == "within":
                marks.append(float(value) * baseline_value)
    return marks


def _threshold_marks(metric, condition, rows):
    marks = []
    for _cell, _arm, _interval, diffs in rows:
        base = statistics.mean([row["base"] for row in diffs])
        marks.extend(_row_thresholds(metric, condition, base))
    return marks


def _unit_label(unit):
    return {
        "share": "share difference, percentage points",
        "s": "seconds",
        "%": "percent",
        "x": "multiple",
        "pkts": "packets",
        "texts": "texts",
        "nodes": "nodes",
        "refusals": "refusals",
        "retries": "retries",
    }.get(unit, unit)


def _band_line_svg(campaign, metric, values):
    """One panel: cells on x, a line per arm, the per-seed min/max shaded."""
    cells = campaign["cells"]
    arms = [arm for arm in campaign["arms"] if any(arm in values.get(cell, {}) for cell in cells)]
    if not cells or not arms:
        return None
    all_values = [value for cell in cells for arm in values.get(cell, {}) for value in values[cell][arm]]
    if not all_values:
        return None
    hi = max(all_values)
    lo = min(0.0, min(all_values))
    if hi <= lo:
        hi = lo + 1.0
    width, height = 420, 250
    left, right, top, bottom = 52, 12, 28, 42
    plot_w = width - left - right
    plot_h = height - top - bottom

    def x(index):
        return left + plot_w * (index + 0.5) / max(1, len(cells))

    def y(value):
        return top + plot_h * (1 - (value - lo) / (hi - lo))

    parts = [_svg_open(width, height, f"{metric.label}: {campaign['manifest'].get('campaign') or 'campaign'}")]
    parts.append(f'<text class="label" x="10" y="16" font-size="10.5" font-weight="600">'
                 f'{html.escape(metric.label)}</text>')
    parts.append(f'<text class="small" x="{width - right}" y="16" text-anchor="end">'
                 f'{"higher is better" if metric.higher_better else "lower is better"} · '
                 f'{html.escape(_unit_label(metric.unit))}</text>')
    for tick in range(4):
        value = lo + (hi - lo) * tick / 3
        yy = y(value)
        parts.append(f'<line class="axis" x1="{left}" y1="{yy:.1f}" x2="{width - right}" y2="{yy:.1f}" />')
        parts.append(f'<text class="tick" x="{left - 6}" y="{yy + 3:.1f}" text-anchor="end">'
                     f'{html.escape(_fmt(value, 2))}</text>')
    for index, cell in enumerate(cells):
        parts.append(f'<text class="tick" x="{x(index):.1f}" y="{height - 22}" text-anchor="middle">'
                     f'{html.escape(cell)}</text>')
    for arm_index, arm in enumerate(arms):
        colour = PALETTE[arm_index % len(PALETTE)]
        points = []
        for index, cell in enumerate(cells):
            seeds = values.get(cell, {}).get(arm) or []
            if not seeds:
                continue
            points.append((index, statistics.mean(seeds), min(seeds), max(seeds)))
        if not points:
            continue
        band = []
        for index, _mean, _low, _high in points:
            band.append(f'{x(index):.1f},{y(_high):.1f}')
        for index, _mean, _low, _high in reversed(points):
            band.append(f'{x(index):.1f},{y(_low):.1f}')
        parts.append(f'<polygon class="band" style="fill:{colour}" points="{" ".join(band)}" />')
        path = " ".join(
            f'{"M" if i == 0 else "L"}{x(index):.1f},{y(mean):.1f}'
            for i, (index, mean, _low, _high) in enumerate(points)
        )
        parts.append(f'<path class="line" style="stroke:{colour}" d="{path}" />')
        for index, mean, _low, _high in points:
            parts.append(f'<circle cx="{x(index):.1f}" cy="{y(mean):.1f}" r="2.8" fill="{colour}" />')
        parts.append(f'<text class="tick" x="{width - right}" y="{top + 10 + arm_index * 11}" '
                     f'text-anchor="end" fill="{colour}">{html.escape(arm)}</text>')
    parts.append("</svg>")
    return "".join(parts)


def _arm_mean(campaign, key, cell, arm):
    values = [
        entry["metrics"].get(key)
        for entry in campaign["entries"]
        if entry["kind"] == "on" and entry["cell"] == cell and entry["arm"] == arm
    ]
    values = [value for value in values if isinstance(value, (int, float))]
    return statistics.mean(values) if values else None


def _headline(campaign, diffs):
    """The decisions, or for a sweep the heaviest load's answer, with the numbers behind it."""
    lines = []
    if campaign["decisions"]:
        for row in campaign["decisions"]:
            cell = row.get("cell")
            chosen = row.get("decision")
            reason = row.get("reason")
            primary = None
            for key in ("sfpp_airtime_s", "delivery_ratio", "latency_p90_s", "collisions"):
                if cell in diffs.get(key, {}) and chosen in diffs[key][cell]:
                    primary = (METRIC[key], _interval([row["diff"] for row in diffs[key][cell][chosen]]), "diff")
                    break
                mean = _arm_mean(campaign, key, cell, chosen)
                if mean is not None:
                    primary = (METRIC[key], mean, "abs")
                    break
            text = f"<strong>{html.escape(str(cell))}</strong>: {html.escape(str(chosen))}"
            if primary and primary[2] == "diff":
                metric, interval, _ = primary
                text += (f" — {html.escape(metric.label)} changes by "
                         f"{html.escape(_signed(interval['mean'], metric.unit))} "
                         f"({interval['n']} paired seed{'s' if interval['n'] != 1 else ''})")
            elif primary:
                metric, mean, _ = primary
                text += (f" — {html.escape(metric.label)} {html.escape(_fmt(mean, 3))} "
                         f"{html.escape(metric.unit)}")
            elif reason:
                text += f" — {html.escape(str(reason))}"
            lines.append(text)
        return lines
    # A sweep has no rule. Answer at the heaviest load with the baseline and the best preset.
    heavy = campaign["cells"][-1] if campaign["cells"] else None
    if not heavy:
        return lines
    runs = {
        (entry["cell"], entry["arm"], entry["seed"]): entry["metrics"]
        for entry in campaign["entries"] if entry["kind"] == "on"
    }
    for key, better in (("delivery_ratio", True), ("latency_p90_s", False)):
        metric = METRIC[key]
        rows = []
        for arm in campaign["arms"]:
            values = [m.get(key) for (cell, a, seed), m in runs.items() if cell == heavy and a == arm]
            values = [v for v in values if isinstance(v, (int, float))]
            if values:
                rows.append((arm, statistics.mean(values)))
        if rows:
            rows.sort(key=lambda row: row[1], reverse=better)
            best, value = rows[0]
            baseline_value = next((v for arm, v in rows if arm == campaign["baseline"]), None)
            text = (f"<strong>{html.escape(str(heavy))}</strong>: {html.escape(metric.label)} is "
                    f"{html.escape(_fmt(value, 3))} {html.escape(metric.unit)} for "
                    f"{html.escape(str(best))}")
            if baseline_value is not None and best != campaign["baseline"]:
                text += (f" against {html.escape(_fmt(baseline_value, 3))} for "
                         f"{html.escape(str(campaign['baseline']))}")
            lines.append(text + ".")
    return lines


def _metadata_table(campaign):
    manifest = campaign["manifest"]
    rows = []
    for label, key in (
        ("Campaign", "campaign"), ("Question", "question"), ("Commit", "commit"),
        ("World", "world"), ("Spec sha256", "spec_sha256"), ("Content sha256", "content_sha256"),
        ("Host", "host"), ("Started", "started_utc"),
    ):
        value = manifest.get(key)
        if isinstance(value, dict):
            value = value.get("name") or json.dumps(value)
        if value:
            rows.append((label, str(value)))
    spec = campaign["spec"]
    if spec:
        rows.append(("Tool", str(spec.get("tool", ""))))
        rows.append(("Arms", ", ".join(campaign["arms"])))
        rows.append(("Cells", ", ".join(campaign["cells"])))
        if spec.get("rule"):
            rows.append(("Rule", json.dumps(spec["rule"], sort_keys=True)))
    return rows


def _per_seed_table(campaign):
    columns = [metric for metric in METRICS if any(metric.key in entry["metrics"] for entry in campaign["entries"])]
    head = "".join(f"<th>{html.escape(metric.label)}</th>" for metric in columns[:8])
    rows = []
    for entry in sorted(campaign["entries"], key=lambda e: (campaign["cells"].index(e["cell"]) if e["cell"] in campaign["cells"] else 99, e["arm"], e["seed"])):
        if entry["kind"] != "on":
            continue
        cells = "".join(f"<td>{html.escape(_fmt(entry['metrics'].get(metric.key)))}</td>" for metric in columns[:8])
        rows.append(f"<tr><td>{html.escape(entry['cell'])}</td><td>{html.escape(entry['arm'])}</td>"
                    f"<td>{entry['seed']}</td>{cells}</tr>")
    return f"<table><thead><tr><th>cell</th><th>arm</th><th>seed</th>{head}</tr></thead><tbody>{''.join(rows)}</tbody></table>"


def render(campaign):
    """The page as one string, and the figures as name -> SVG."""
    diffs = differences(campaign)
    figures = {}
    headline = _headline(campaign, diffs)

    # Changes against the baseline.
    change_sections = []
    for family in FAMILIES:
        metrics = [metric for metric in METRICS if metric.family == family and metric.key in diffs]
        if not metrics:
            continue
        blocks = []
        rule = campaign.get("rule") or {}
        for metric in metrics:
            condition = None
            for step in rule.get("decisions") or []:
                candidate = (step.get("when") or {}).get(metric.key)
                if isinstance(candidate, dict):
                    condition = candidate
                    break
            svg = _difference_svg(
                metric, campaign["cells"], diffs[metric.key], campaign["baseline"], condition
            )
            if svg:
                name = f"changes-{metric.key}.svg"
                figures[name] = svg
                blocks.append(f'<figure>{svg}<figcaption>{html.escape(metric.label)} · per-seed '
                              f'difference from {html.escape(str(campaign["baseline"]))}; the bar is the '
                              f'95% CI, the dot the mean. n is in the tooltip.</figcaption></figure>')
        if blocks:
            change_sections.append(
                f'<section><h2>{html.escape(FAMILY_TITLES[family])}</h2>{"".join(blocks)}</section>'
            )

    # Sweep small multiples, raw levels. A campaign with a decision is a comparison, not a sweep.
    sweep_sections = []
    for key in (SWEEP_METRICS if not campaign["decisions"] else ()):
        metric = METRIC.get(key)
        if not metric:
            continue
        values = {}
        for entry in campaign["entries"]:
            if entry["kind"] != "on":
                continue
            value = entry["metrics"].get(key)
            if isinstance(value, (int, float)):
                values.setdefault(entry["cell"], {}).setdefault(entry["arm"], []).append(value)
        if not any(cell in values for cell in campaign["cells"]):
            continue
        svg = _band_line_svg(campaign, metric, values)
        if svg:
            name = f"sweep-{key}.svg"
            figures[name] = svg
            sweep_sections.append(
                f'<figure>{svg}<figcaption>{html.escape(metric.label)} by load; the line is the '
                f'mean and the band the per-seed min and max.</figcaption></figure>'
            )

    metadata = "".join(f"<tr><th>{html.escape(k)}</th><td>{html.escape(v)}</td></tr>"
                       for k, v in _metadata_table(campaign))
    headline_html = "".join(f"<li>{line}</li>" for line in headline) or "<li>No decision recorded.</li>"
    sweep_html = (f'<section><h2>By load</h2><div class="grid">{"".join(sweep_sections)}</div></section>'
                  if sweep_sections else "")
    changes_html = "".join(change_sections) or "<p>No paired differences: this campaign has one arm.</p>"
    title = campaign["manifest"].get("campaign") or campaign["directory"].name
    page = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(str(title))} · campaign results</title>
<style>
:root {{
  --bg: #fcfcfa; --panel: #ffffff; --ink: #1b1b1b; --muted: #666; --grid: #e3e3e0;
  --accent: #0072B2; --warn: #B8860B; --rule: #d9d9d6;
}}
@media (prefers-color-scheme: dark) {{
  :root {{ --bg: #141413; --panel: #1d1d1b; --ink: #e8e8e4; --muted: #9a9a94;
           --grid: #3a3a38; --accent: #56B4E9; --warn: #E69F00; --rule: #3a3a38; }}
}}
* {{ box-sizing: border-box; }}
body {{ margin: 0; background: var(--bg); color: var(--ink);
  font: 14px/1.5 ui-sans-serif, -apple-system, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; }}
main {{ max-width: 1080px; margin: 0 auto; padding: 28px 20px 60px; }}
h1 {{ font-size: 24px; margin: 0 0 4px; }}
h2 {{ font-size: 16px; margin: 30px 0 10px; border-bottom: 1px solid var(--rule); padding-bottom: 4px; }}
p, li {{ color: var(--ink); }}
.lede {{ color: var(--muted); margin: 0 0 16px; }}
.headline {{ background: var(--panel); border: 1px solid var(--rule); border-radius: 6px; padding: 12px 18px; }}
.headline ul {{ margin: 0; padding-left: 18px; }}
figure {{ margin: 0 0 16px; }}
figcaption {{ color: var(--muted); font-size: 12px; margin-top: 3px; }}
.chart {{ width: 100%; height: auto; display: block; }}
.grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(320px, 1fr)); gap: 14px; }}
details {{ margin: 10px 0; }}
summary {{ cursor: pointer; font-weight: 600; }}
table {{ border-collapse: collapse; font-size: 12px; margin-top: 8px; overflow-x: auto; display: block; }}
th, td {{ text-align: right; padding: 3px 8px; border-bottom: 1px solid var(--rule); white-space: nowrap; }}
th:first-child, td:first-child, th:nth-child(2), td:nth-child(2) {{ text-align: left; }}
.meta th {{ text-align: left; }}
footer {{ color: var(--muted); font-size: 11px; margin-top: 36px; }}
</style>
</head>
<body>
<main>
<h1>{html.escape(str(title))}</h1>
<p class="lede">{html.escape(str(campaign["manifest"].get("question") or campaign["summary"].get("question") or ""))}</p>
<section class="headline"><h2 style="margin-top:0;border:0;padding:0">What the campaign decided</h2>
<ul>{headline_html}</ul></section>
<section><h2>Changes against {html.escape(str(campaign["baseline"]))}</h2>
{changes_html}</section>
{sweep_html}
<details><summary>Per-seed table</summary>{_per_seed_table(campaign)}</details>
<details><summary>Manifest and spec</summary><table class="meta">{metadata}</table></details>
<footer>Generated by sfpp.results_view from {html.escape(str(campaign["directory"]))}. Regenerate with
<code>python3 -m sfpp.results_view {html.escape(str(campaign["directory"]))}</code>.</footer>
</main>
</body>
</html>
"""
    return page, figures


def write(directory, out=None, title=None):
    """Read a campaign directory and write PAGE plus FIGURES beside the results (or to `out`)."""
    directory = Path(directory)
    out = Path(out) if out else directory
    campaign = load_campaign(directory)
    if title:
        campaign["manifest"] = dict(campaign["manifest"])
        campaign["manifest"]["campaign"] = title
    page, figures = render(campaign)
    out.mkdir(parents=True, exist_ok=True)
    figure_dir = out / FIGURES
    figure_dir.mkdir(parents=True, exist_ok=True)
    # Remove only the page's own old charts; a run's other figures (autochart's per-run panels)
    # are not this module's to delete.
    for stale in list(figure_dir.glob("changes-*.svg")) + list(figure_dir.glob("sweep-*.svg")):
        if stale.name not in figures:
            stale.unlink()
    for name, svg in figures.items():
        (figure_dir / name).write_text(svg + "\n", encoding="utf-8")
    path = out / PAGE
    path.write_text(page, encoding="utf-8")
    return path, sorted(figure_dir.glob("*.svg"))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("directory", help="a campaign results directory")
    parser.add_argument("--out", help="write the page here instead of beside the results")
    parser.add_argument("--title", help="override the campaign name")
    args = parser.parse_args(argv)
    page, figures = write(args.directory, args.out, args.title)
    print(f"wrote {page}")
    for figure in figures:
        print(f"wrote {figure}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
