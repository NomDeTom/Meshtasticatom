"""One results file for a finished campaign: what changed, by how much, and is it real.

A campaign leaves result JSONs in one directory, and the questions a reader asks are always the
same three. What did the campaign decide? For each metric, how far is each arm from the baseline,
per seed, and does the interval cross zero? For a load sweep, what does each preset do as the load
rises? This module answers those in that order on one page, with a drill-down to the per-seed table
and the manifests at the bottom. It is generated from the results directory alone - no server, no
network, no second document - so a results branch can rebuild it after the raw runs are pruned.

The results file is the per-campaign product that replaces the ad-hoc `analysis.txt` /
`paired.txt` / `decision.md` trio and the retired archive explorer.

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
from .campaign_runner import HIGHER_IS_BETTER, metrics_of
from . import results_format as RF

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
DIFF_WIDTH, DIFF_LEFT, DIFF_RIGHT = 940, 300, 92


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
    Metric("node_util_p50", "Node mean utilisation p50", "%", "airtime", False),
    Metric("node_util_p90", "Node mean utilisation p90", "%", "airtime", False),
    Metric("node_util_max", "Node mean utilisation max", "%", "airtime", False),
    Metric("node_util_over_25_share", "All-node samples > 25%", "share", "airtime", False),
    Metric("router_util_p50", "Router mean utilisation p50", "%", "airtime", False),
    Metric("router_util_p90", "Router mean utilisation p90", "%", "airtime", False),
    Metric("router_util_over_25_share", "Router samples > 25%", "share", "airtime", False),
    Metric("router_node_util_over_25_p90", "Router node > 25% share p90", "share", "airtime", False),
    Metric("router_node_util_over_25_max", "Router node > 25% share max", "share", "airtime", False),
    Metric("airtime_text_s", "Text airtime", "s", "airtime", False),
    Metric("airtime_position_s", "Position airtime", "s", "airtime", False),
    Metric("airtime_telemetry_s", "Telemetry airtime", "s", "airtime", False),
    Metric("delayed_sends", "Gate-delayed sends", "sends", "airtime", False),
    Metric("retry_attempts", "Gate retry attempts", "retries", "airtime", False),
    Metric("delayed_then_close_sends", "Delayed-then-close sends", "sends", "airtime", False),
    Metric("delayed_then_close_bytes", "Delayed-then-close bytes", "B", "airtime", False),
    Metric("delayed_then_close_airtime_ms", "Delayed-then-close airtime", "ms", "airtime", False),
    Metric("retry_pending_at_end", "Retries pending at end", "retries", "airtime", False),
    Metric("max_retry_wait_s", "Longest gate retry wait", "s", "airtime", False),
    Metric("gate_retry_known_error_bound", "Gate-retry known-error bound", "share", "airtime", False),
    Metric("hearing_heard_share", "Archive heard share (position)", "share", "hearing", False),
    Metric("observer_heard_share_training", "Observer heard share (training)",
           "share", "hearing", False),
    Metric("observer_heard_share_holdout", "Observer heard share (held out)",
           "share", "hearing", False),
    Metric("observer_receivers_mean", "Observer receivers/packet mean",
           "receivers", "hearing", False),
    Metric("observer_telemetry_heard_share_training",
           "Observer telemetry heard share (training)", "share", "hearing", False),
    Metric("observer_nodeinfo_heard_share_training",
           "Observer NodeInfo heard share (training)", "share", "hearing", False),
    Metric("observer_telemetry_receivers_mean",
           "Observer telemetry receivers/packet mean", "receivers", "hearing", False),
    Metric("hearing_receivers_mean", "Archive receivers/packet mean", "receivers", "hearing", False),
    Metric("hearing_receivers_p50", "Archive receivers/packet p50", "receivers", "hearing", False),
    Metric("hearing_receivers_p90", "Archive receivers/packet p90", "receivers", "hearing", False),
    Metric("hearing_position_sends", "Position sends (floor-corrected)", "sends", "hearing", False),
    Metric("hearing_heard_share_on_air", "Archive heard share (position, on air)", "share", "hearing", False),
    Metric("hearing_receivers_mean_on_air", "Archive receivers/packet on air", "receivers", "hearing", False),
    Metric("hearing_snr_p10_db", "Archive direct SNR p10", "dB", "hearing", False),
    Metric("hearing_snr_p50_db", "Archive direct SNR p50", "dB", "hearing", False),
    Metric("hearing_snr_p90_db", "Archive direct SNR p90", "dB", "hearing", False),
    Metric("hearing_hops_0_pct", "Archive hops 0 share", "%", "hearing", False),
    Metric("hearing_hops_1_pct", "Archive hops 1 share", "%", "hearing", False),
    Metric("hearing_hops_2_pct", "Archive hops 2 share", "%", "hearing", False),
    Metric("hearing_hops_3_pct", "Archive hops 3 share", "%", "hearing", False),
    Metric("hearing_hops_4_pct", "Archive hops 4 share", "%", "hearing", False),
    Metric("hearing_hops_5_pct", "Archive hops 5 share", "%", "hearing", False),
    Metric("hearing_hops_6_pct", "Archive hops 6 share", "%", "hearing", False),
    Metric("hearing_hops_7_pct", "Archive hops 7 share", "%", "hearing", False),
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
    # A per-job out dir is `<out>/<job>/<arm>/<cell>__sNN.json`; a whole-run out dir
    # is `<out>/<job>/<cell>__sNN.json` for a cell-first layout. Read both depths.
    for path in sorted(list(directory.glob("*/*.json")) + list(directory.glob("*/*/*.json"))):
        if path.name in ("paired.json", "manifest.json", "summary.json", "spec.json"):
            continue
        result = _json(path)
        if not isinstance(result, dict) or not SC.looks_like_result(result):
            continue
        cell, seed = _cell_from_stem(path.stem)
        if cell is None or seed is None:
            continue
        parent = path.parent.name
        # A paired off control is named `<cell>__sNN__off.json`; the no-SF++ arm's own run is a
        # `--baseline` result too, so its boolean `baseline` flag cannot decide this. Treating it
        # as a control dropped the no_sfpp role from the results and failed validation.
        off_control = "__off" in path.stem
        noabs = bool(result.get("no_absence")) or path.stem.endswith("-noabs")
        kind = "off" if off_control else ("noabs" if noabs else "on")
        arm = parent
        if off_control and parent == "off":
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


RESULTS_SCHEMA = "sfpp-campaign-results-v1"
STANDING_METRICS = (
    "delivery_ratio",
    "m13_tau90_s",
    "m16_p90_s",
    "m18_airtime_share",
    "sfpp_airtime_s",
)

# Always shown under the rule's rows: the cost a verdict did not check. A reader should not need
# the rule to see that delivery, latency or collisions moved.
ALWAYS_METRICS = (
    "reach_per_text",
    "latency_p50_s",
    "latency_p90_s",
    "collisions",
    "channel_utilisation",
    "node_util_p50",
    "node_util_p90",
    "node_util_max",
    "node_util_over_25_share",
    "router_util_p50",
    "router_util_p90",
    "router_util_over_25_share",
    "router_node_util_over_25_p90",
    "router_node_util_over_25_max",
    "busiest_node_util_p90",
    # The per-bin direct-success tables are dicts, so they have no mean; the per-seed block still
    # carries them, which is where the availability fit reads them.
    "observer_direct_success_by_snr",
    "observer_direct_success_by_snr_table",
    "observer_position_direct_success_by_snr",
    "observer_position_direct_success_by_snr_table",
    "text_history_bottom_fifth",
    "text_history_far_fifth",
    "channel_b_util_p50",
    "channel_b_util_p90",
    "channel_b_tau90_s",
    "channel_b_frames",
    "channel_b_away_seconds",
    "channel_b_client_sessions",
    "channel_b_client_sessions_per_client_hour",
    "channel_b_away_missed_packets",
    "channel_b_client_session_tau90_s",
    "channel_b_gap_pull_sessions",
    "delayed_sends",
    "retry_attempts",
    "delayed_then_close_sends",
    "delayed_then_close_bytes",
    "delayed_then_close_airtime_ms",
    "retry_pending_at_end",
    "max_retry_wait_s",
    "gate_retry_known_error_bound",
    "hearing_heard_share",
    "observer_heard_share_training",
    "observer_share_p50",
    "observer_share_min",
    "hearing_receivers_mean",
    "hearing_receivers_p50",
    "hearing_receivers_p90",
    "hearing_position_sends",
    "hearing_heard_share_on_air",
    "hearing_receivers_mean_on_air",
    "hearing_snr_p10_db",
    "hearing_snr_p50_db",
    "hearing_snr_p90_db",
    "hearing_hops_0_pct",
    "hearing_hops_1_pct",
    "hearing_hops_2_pct",
    "hearing_hops_3_pct",
    "hearing_hops_4_pct",
    "hearing_hops_5_pct",
    "hearing_hops_6_pct",
    "hearing_hops_7_pct",
)


def _roles(campaign):
    """The named no-SF++ control, SF++ baseline and test arms; fall back to the rule baseline."""
    spec_roles = campaign["spec"].get("roles") or {}
    arms = campaign["arms"]

    def names(value):
        if isinstance(value, str):
            return [value] if value in arms else []
        return [str(item) for item in (value or []) if str(item) in arms]

    no_sfpp = names(spec_roles.get("no_sfpp"))
    sfpp = names(spec_roles.get("sfpp")) or ([campaign["baseline"]] if campaign["baseline"] in arms else [])
    test = names(spec_roles.get("test"))
    if not test:
        test = [arm for arm in arms if arm not in no_sfpp + sfpp]
    return {"no_sfpp": no_sfpp, "sfpp": sfpp, "test": test}


def _rule_metrics(campaign):
    keys = list(STANDING_METRICS)
    for step in (campaign["rule"] or {}).get("decisions") or []:
        for key in (step.get("when") or {}):
            if key not in keys:
                keys.append(key)
    for key in ALWAYS_METRICS:
        if key not in keys:
            keys.append(key)
    return keys


def _condition_for(campaign, arm, key):
    for step in (campaign["rule"] or {}).get("decisions") or []:
        if step.get("choose") == arm:
            condition = (step.get("when") or {}).get(key)
            if isinstance(condition, dict):
                return condition
    return None


def _better(key):
    return "higher" if key in HIGHER_IS_BETTER else "lower"


def _paired_delta(rows, cell, left, right, key, seeds):
    diffs = []
    for seed in seeds:
        a = (rows.get((cell, left, seed)) or {}).get(key)
        b = (rows.get((cell, right, seed)) or {}).get(key)
        if isinstance(a, (int, float)) and isinstance(b, (int, float)):
            diffs.append(a - b)
    return _interval(diffs)


def functional_limits(campaign):
    """The highest load still functional, per preset and arm, when the rule names the criteria.

    The cells are named `<preset><separator><load>` (e.g. SF12-L0.5). A level is functional when
    the arm's mean delivery is at least `delivery_share_min` of the reach ceiling, its latency p90
    is at most `latency_p90_s_max`, and the 90th-percentile node mean channel utilisation is at
    most `node_util_p90_max`. The busiest node's own time p90 is reported beside it as the hotspot:
    one hub must not void a mesh whose nodes sit below the bound. Missing metrics are not
    evidence, so they fail the level.
    """
    cfg = (campaign.get("rule") or {}).get("functional")
    if not isinstance(cfg, dict):
        return None
    separator = str(cfg.get("cell_load_separator") or "-L")
    share_min = float(cfg.get("delivery_share_min", 0.5))
    latency_max = float(cfg.get("latency_p90_s_max", 60.0))
    util_max = float(cfg.get("node_util_p90_max", 25.0))
    within_points = cfg.get("delivery_within_points")
    grouped = {}
    for entry in campaign["entries"]:
        if entry["kind"] != "on":
            continue
        preset, found, load_text = entry["cell"].rpartition(separator)
        if not found:
            continue
        profile = None
        if within_points is not None:
            # Capacity cells are <preset>-D<density>-<profile>; the tail is density-profile.
            density_text, dash, profile = load_text.partition("-")
            try:
                load = float(density_text)
            except ValueError:
                continue
            if not dash:
                profile = ""
        else:
            try:
                load = float(load_text)
            except ValueError:
                continue
        grouped.setdefault((preset, entry["arm"], profile), {}).setdefault(load, []).append(entry["metrics"])
    limits = {}
    for (preset, arm, profile), by_load in sorted(grouped.items()):
        levels = {}
        reference = None
        if within_points is not None and 1.0 in by_load:
            rows = by_load[1.0]
            values = [row.get("delivery_ratio") for row in rows if isinstance(row.get("delivery_ratio"), (int, float))]
            reference = statistics.mean(values) if values else None
        for load, rows in sorted(by_load.items()):
            def mean(key):
                values = [row.get(key) for row in rows if isinstance(row.get(key), (int, float))]
                return statistics.mean(values) if values else None

            delivery = mean("reach_per_text")
            ceiling = mean("reach_ceiling")
            latency = mean("latency_p90_s")
            util = mean("node_util_p90")
            busiest_util = mean("busiest_node_util_p90")
            flood = mean("delivery_ratio")
            ratio = delivery / ceiling if delivery is not None and ceiling not in (None, 0) else None
            if within_points is not None:
                ok = (
                    util is not None
                    and util <= util_max
                    and flood is not None
                    and reference is not None
                    and (flood * 100.0) >= (reference * 100.0) - float(within_points)
                )
            else:
                ok = (
                    ratio is not None
                    and ratio >= share_min
                    and latency is not None
                    and latency <= latency_max
                    and util is not None
                    and util <= util_max
                )
            levels[load] = {
                "functional": bool(ok),
                "delivery_share": None if ratio is None else round(ratio, 4),
                "flood_delivery": None if flood is None else round(flood, 4),
                "latency_p90_s": None if latency is None else round(latency, 3),
                "node_util_p90": None if util is None else round(util, 3),
                "busiest_node_util_p90": None if busiest_util is None else round(busiest_util, 3),
                "m13_tau90_s": mean("m13_tau90_s"),
                "m16_p90_s": mean("m16_p90_s"),
                "reach_per_text": delivery,
                "router_util_p90": mean("router_util_p90"),
                "router_util_over_25_share": mean("router_util_over_25_share"),
            }
        passing = [load for load, row in levels.items() if row["functional"]]
        entry = {
            "highest_load": max(passing) if passing else None,
            "levels": {str(load): row for load, row in sorted(levels.items())},
        }
        if within_points is not None:
            entry["density_1_flood_delivery"] = None if reference is None else round(reference, 4)
            limits.setdefault(preset, {}).setdefault(arm, {})[profile] = entry
        else:
            limits.setdefault(preset, {})[arm] = entry
    return limits


def build_results(campaign):
    """The campaign-results.json payload: roles, means with CIs, the two deltas and the decision."""
    roles = _roles(campaign)
    metrics = _rule_metrics(campaign)
    rows = {}
    for entry in campaign["entries"]:
        if entry["kind"] == "on":
            rows[(entry["cell"], entry["arm"], entry["seed"])] = entry["metrics"]
    decisions = {row.get("cell"): row for row in campaign.get("decisions") or []}
    cells = {}
    per_seed = {}
    for cell in campaign["cells"]:
        seeds = sorted({seed for (c, _arm, seed) in rows if c == cell})
        metric_rows = {}
        for key in metrics:
            arm_rows = {}
            for arm in campaign["arms"]:
                values = [
                    rows[(cell, arm, seed)].get(key)
                    for seed in seeds
                    if (cell, arm, seed) in rows
                ]
                interval = _interval(values)
                if interval is not None:
                    arm_rows[arm] = interval
            test_deltas = {}
            if roles["sfpp"]:
                sfpp = roles["sfpp"][0]
                for arm in roles["test"]:
                    delta = _paired_delta(rows, cell, arm, sfpp, key, seeds)
                    if delta is not None:
                        test_deltas[arm] = dict(
                            delta,
                            threshold=_condition_for(campaign, arm, key),
                            better=_better(key),
                        )
            sfpp_vs_no = None
            if roles["sfpp"] and roles["no_sfpp"]:
                sfpp_vs_no = _paired_delta(
                    rows, cell, roles["sfpp"][0], roles["no_sfpp"][0], key, seeds
                )
            unit = METRIC[key].unit if key in METRIC else "raw"
            metric_rows[key] = {
                "label": METRIC[key].label if key in METRIC else key,
                "unit": unit,
                "better": "higher" if key in HIGHER_IS_BETTER else "lower",
                "better_text": RF.better_text(key),
                "range": list(RF.metric_range(key, unit)),
                "display": {
                    arm: RF.format_value(
                        row, key, unit, clamp=key not in RF.NO_CLAMP_METRICS
                    )
                    for arm, row in arm_rows.items()
                },
                "test_display": {
                    arm: RF.format_value(row, key, unit, clamp=False)
                    for arm, row in test_deltas.items()
                },
                "sfpp_no_display": RF.format_value(sfpp_vs_no, key, unit, clamp=False)
                if sfpp_vs_no is not None
                else "-",
                "arms": arm_rows,
                "test_vs_sfpp": test_deltas,
                "sfpp_vs_no_sfpp": sfpp_vs_no,
            }
            per_seed.setdefault(cell, {}).setdefault(key, {})
            for arm in campaign["arms"]:
                per_seed[cell][key][arm] = {
                    str(seed): (rows.get((cell, arm, seed)) or {}).get(key) for seed in seeds
                }
        decision = decisions.get(cell) or {}
        cells[cell] = {
            "seeds": seeds,
            "metrics": metric_rows,
            "decision": {
                "arm": decision.get("decision"),
                "reason": decision.get("reason"),
                "display": RF.decision_text({"arm": decision.get("decision"), "reason": decision.get("reason")}),
            },
        }
    manifest = campaign["manifest"]
    world = manifest.get("world") or {}
    return {
        "schema": RESULTS_SCHEMA,
        "campaign": manifest.get("campaign") or campaign["directory"].name,
        "question": manifest.get("question") or campaign["summary"].get("question") or "",
        "commit": manifest.get("commit"),
        "world": {
            "name": world.get("name"),
            "sha256": world.get("sha256"),
        },
        "rule": campaign["rule"],
        "roles": roles,
        "cells": cells,
        "per_seed": per_seed,
        "functional": functional_limits(campaign),
    }


def validate_results(data):
    """Refuse a results object of the wrong schema or with a role that names no arm."""
    if not isinstance(data, dict):
        raise ValueError("campaign results must be a mapping")
    if data.get("schema") != RESULTS_SCHEMA:
        raise ValueError(f"unknown campaign-results schema {data.get('schema')!r}")
    roles = data.get("roles")
    cells = data.get("cells")
    if not isinstance(roles, dict) or not isinstance(cells, dict):
        raise ValueError("campaign results need roles and cells")
    arms = set()
    for cell in cells.values():
        for row in (cell.get("metrics") or {}).values():
            arms.update(row.get("arms") or {})
    for role in ("no_sfpp", "sfpp", "test"):
        names = roles.get(role) or []
        if isinstance(names, str):
            names = [names]
        for name in names:
            if name not in arms:
                raise ValueError(f"{role} names {name!r}, which has no arm")
    return data


def write_results(directory, out=None):
    """Write campaign-results.json beside the results (or to `out`) and return its path."""
    directory = Path(directory)
    out = Path(out) if out else directory
    data = validate_results(build_results(load_campaign(directory)))
    out.mkdir(parents=True, exist_ok=True)
    path = out / "campaign-results.json"
    path.write_text(json.dumps(data, indent=2, default=str, allow_nan=False) + "\n", encoding="utf-8")
    return path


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


def _svg_open(width, height, title, extra_class="", hidden=False):
    hidden_attr = " hidden" if hidden else ""
    return (
        f'<svg class="chart {extra_class}" xmlns="http://www.w3.org/2000/svg" '
        f'width="{width}" height="{height}" viewBox="0 0 {width} {height}" '
        f'role="img" aria-label="{html.escape(title)}"{hidden_attr}>'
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


def _truncate(text, limit):
    text = str(text)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _extent(values, margin=0.08):
    values = [value for value in values if value is not None]
    if not values:
        return 0.0, 1.0
    lo, hi = min(values), max(values)
    span = hi - lo
    pad = span * margin if span else max(abs(lo), abs(hi), 1.0) * margin
    lo, hi = lo - pad, hi + pad
    if hi <= lo:
        hi = lo + 1.0
    return lo, hi


def _symlog(value, threshold):
    if value == 0:
        return 0.0
    return math.copysign(math.log10(1.0 + abs(value) / threshold), value)


def _symlog_ticks(lo, hi):
    m = max(abs(lo), abs(hi), 1e-12)
    values = {0.0}
    for decade in (1.0, 0.1, 0.01, 0.001):
        for sign in (-1.0, 1.0):
            value = sign * m * decade
            if lo <= value <= hi:
                values.add(value)
    return sorted(values)


def _linear_ticks(lo, hi, count=5):
    return [lo + (hi - lo) * index / (count - 1) for index in range(count)]


def _log_ticks(lo, hi):
    if lo <= 0 or hi <= 0:
        return []
    values = set()
    low = math.floor(math.log10(lo))
    high = math.ceil(math.log10(hi))
    for exponent in range(low, high + 1):
        for factor in (1.0, 2.0, 5.0):
            value = factor * 10.0 ** exponent
            if lo <= value <= hi:
                values.add(value)
    return sorted(values)[:8]


def _spaced_ticks(values, x_func, min_px=26.0):
    """Drop tick labels whose projected positions are too close, always keeping zero."""
    ordered = sorted(set(values))
    if not ordered:
        return []
    kept = [ordered[0]]
    for value in ordered[1:]:
        if abs(x_func(value) - x_func(kept[-1])) >= min_px:
            kept.append(value)
    if ordered[-1] not in kept:
        if abs(x_func(ordered[-1]) - x_func(kept[-1])) < min_px and len(kept) > 1:
            kept[-1] = ordered[-1]
        else:
            kept.append(ordered[-1])
    if 0.0 in ordered and 0.0 not in kept:
        nearest = min(range(len(kept)), key=lambda i: abs(x_func(kept[i]) - x_func(0.0)))
        if abs(x_func(kept[nearest]) - x_func(0.0)) < min_px:
            kept.pop(nearest)
        kept.append(0.0)
        kept.sort()
    return kept


def _stagger(values, x_func, min_px=58.0, max_rows=4):
    """Assign close labels to alternating rows so their text does not overlap."""
    rows = {}
    last = [-1e18] * max_rows
    for value in sorted(values):
        xv = x_func(value)
        placed = False
        for row in range(max_rows):
            if xv - last[row] >= min_px:
                rows[value] = row
                last[row] = xv
                placed = True
                break
        if not placed:
            rows[value] = max_rows - 1
    return rows


def _signed_pct(mean, base, unit):
    text = _signed(mean, unit)
    if base:
        text += f" ({mean / base * 100:+.1f}%)"
    return text


def _difference_rows(cells, by_cell, percent=False):
    rows = []
    for cell in cells:
        for arm in sorted(by_cell.get(cell, {})):
            diffs = by_cell[cell][arm]
            if percent:
                values = [row["diff"] / row["base"] * 100 for row in diffs if row["base"]]
            else:
                values = [row["diff"] for row in diffs]
            interval = _interval(values)
            if not interval:
                continue
            base = statistics.mean([row["base"] for row in diffs])
            absolute = statistics.mean([row["diff"] for row in diffs])
            rows.append(
                {
                    "cell": cell,
                    "arm": arm,
                    "interval": interval,
                    "diffs": diffs,
                    "base": base,
                    "absolute": absolute,
                    "percent": percent,
                }
            )
    return rows


def _threshold_values(condition, rows, percent=False):
    values = set()
    for row in rows:
        for mark in _row_thresholds(None, condition, row["base"], percent=percent):
            values.add(round(mark, 10))
    return sorted(values)


def _difference_svg(metric, rows, arms, arm_colours, baseline, condition, scale="linear", hidden=False, percent=False):
    """One dot-and-interval row per (cell, arm), zero marked, thresholds and units named."""
    if not rows:
        return None
    data = []
    for row in rows:
        interval = row["interval"]
        data.extend([interval["mean"]])
        if percent:
            data.extend(
                item["diff"] / item["base"] * 100 for item in row["diffs"] if item["base"]
            )
        else:
            data.extend(item["diff"] for item in row["diffs"])
        if interval["lo"] is not None:
            data.extend([interval["lo"], interval["hi"]])
    thresholds = _threshold_values(condition, rows, percent)
    data.extend(thresholds)
    lo, hi = _extent(data)
    lo, hi = min(lo, 0.0), max(hi, 0.0)
    if scale == "symlog":
        threshold = max(abs(lo), abs(hi), 1e-12) / 100.0
        mapped = lambda value: _symlog(value, threshold)
        ticks = _symlog_ticks(lo, hi)
    else:
        mapped = lambda value: value
        ticks = _linear_ticks(lo, hi)
    mlo, mhi = mapped(lo), mapped(hi)
    if mhi <= mlo:
        mhi = mlo + 1.0
    width = DIFF_WIDTH
    left, right = DIFF_LEFT, DIFF_RIGHT
    row_h, bottom = 24, 46

    def x(value):
        return left + (mapped(value) - mlo) / (mhi - mlo) * (width - left - right)

    ticks = _spaced_ticks(ticks, x)
    visible_thresholds = [mark for mark in thresholds if lo <= mark <= hi]
    threshold_rows = _stagger(visible_thresholds, x)
    max_rows = max(threshold_rows.values(), default=-1) + 1
    title_y = 14 + max_rows * 11
    subtitle_y = title_y + 14
    legend_y = subtitle_y + 4
    top = legend_y + 16
    height = top + row_h * len(rows) + bottom

    parts = [_svg_open(width, height, f"{metric.label}: change from {baseline}", hidden=hidden)]
    parts.append(f'<text class="label" x="{left}" y="{title_y}" font-size="11" font-weight="600">'
                 f'{html.escape(_truncate(metric.label, 64))}</text>')
    direction = "higher is better" if metric.higher_better else "lower is better"
    scale_note = " · symmetric log" if scale == "symlog" else ""
    threshold_note = " · rule threshold dashed" if thresholds else ""
    unit_text = "percent change from the baseline" if percent else _unit_label(metric.unit)
    parts.append(
        f'<text class="small" x="{left}" y="{subtitle_y}" font-size="8.5">'
        f'{direction} · per-seed mean and 95% CI · '
        f'{html.escape(unit_text)}{scale_note}{threshold_note}</text>'
    )
    # A colour key, because the same arm must read the same in every panel and every cell.
    legend_x = left
    for arm in arms:
        colour = arm_colours.get(arm, PALETTE[0])
        parts.append(f'<rect x="{legend_x}" y="{legend_y}" width="8" height="8" fill="{colour}" />')
        parts.append(f'<text class="small" x="{legend_x + 12}" y="{legend_y + 8}" font-size="8.5">'
                     f'{html.escape(arm)}</text>')
        legend_x += 16 + max(30, len(arm) * 5)
    parts.append(f'<line class="axis" x1="{left}" y1="{top - 2}" x2="{left}" y2="{height - bottom + 4}" />')
    parts.append(f'<line class="zero" x1="{x(0):.1f}" y1="{top - 2}" x2="{x(0):.1f}" y2="{height - bottom + 4}" />')
    for mark in visible_thresholds:
        parts.append(f'<line class="threshold" x1="{x(mark):.1f}" y1="{top - 2}" '
                     f'x2="{x(mark):.1f}" y2="{height - bottom + 4}" />')
        label = f"{mark:+.1f}%" if percent else _signed(mark, metric.unit, 2)
        parts.append(f'<text class="tick" x="{x(mark):.1f}" '
                     f'y="{10 + threshold_rows[mark] * 11}" text-anchor="middle">'
                     f'{html.escape(label)}</text>')
    for index, row in enumerate(rows):
        y = top + index * row_h + row_h / 2
        colour = arm_colours.get(row["arm"], PALETTE[0])
        interval = row["interval"]
        parts.append(f'<text class="label" x="{left - 8}" y="{y + 3:.1f}" text-anchor="end">'
                     f'{html.escape(row["cell"])} · {html.escape(row["arm"])}</text>')
        parts.append(f'<line class="axis" x1="{left}" y1="{y:.1f}" x2="{width - right}" y2="{y:.1f}" />')
        if interval["lo"] is not None:
            parts.append(f'<line class="bar" x1="{x(interval["lo"]):.1f}" y1="{y:.1f}" '
                         f'x2="{x(interval["hi"]):.1f}" y2="{y:.1f}" style="stroke:{colour}" />')
        parts.append(f'<circle class="dot" cx="{x(interval["mean"]):.1f}" cy="{y:.1f}" r="3.4" '
                     f'style="fill:{colour}" />')
        if percent:
            shown = f"{interval['mean']:+.1f}%"
            if interval["lo"] is None:
                spread = "one seed"
            else:
                spread = f"95% CI {interval['lo']:+.1f}% to {interval['hi']:+.1f}%"
            tooltip = (f"{shown} of {row['base']:.3g} {metric.unit} "
                       f"({_signed(row['absolute'], metric.unit)}); {spread}")
        else:
            shown = _signed(interval["mean"], metric.unit)
            tooltip = (f"{shown}; 95% CI {_signed(interval['lo'], metric.unit)} to "
                       f"{_signed(interval['hi'], metric.unit)}")
        parts.append(f'<title>{html.escape(row["cell"])} {html.escape(row["arm"])}: '
                     f'{html.escape(tooltip)}, {interval["n"]} seed(s)</title>')
        parts.append(f'<text class="tick" x="{width - right + 4}" y="{y + 3:.1f}" text-anchor="start">'
                     f'{html.escape(shown)}</text>')
    for value in ticks:
        if not (lo - 1e-12 <= value <= hi + 1e-12):
            continue
        label = f"{value:+.1f}%" if percent else _signed(value, metric.unit, 2)
        parts.append(f'<text class="tick" x="{x(value):.1f}" y="{height - bottom + 18}" '
                     f'text-anchor="middle">{html.escape(label)}</text>')
    worse_left = metric.higher_better
    left_note, right_note = ("worse ←", "better →") if worse_left else ("better ←", "worse →")
    parts.append(f'<text class="small" x="{left}" y="{height - 4}" text-anchor="start">{left_note}</text>')
    parts.append(f'<text class="small" x="{width - right}" y="{height - 4}" text-anchor="end">{right_note}</text>')
    parts.append("</svg>")
    return "".join(parts)


def _row_thresholds(metric, condition, baseline_value, percent=False):
    """The rule's marks for one row, in the metric's own difference units."""
    if not condition or baseline_value is None:
        return []
    factor = 100.0 if percent else baseline_value
    marks = []
    for name in ("within", "drop_at_least"):
        value = condition.get(name)
        if isinstance(value, (int, float)):
            marks.append(-float(value) * factor)
            if name == "within":
                marks.append(float(value) * factor)
    return marks


def _raw_unit_label(unit):
    return {
        "share": "share (0 to 1)",
        "s": "seconds",
        "%": "percent",
        "x": "multiple of real time",
        "pkts": "packets",
        "texts": "texts",
        "nodes": "nodes",
        "refusals": "refusals",
        "retries": "retries",
    }.get(unit, unit)


def _band_line_svg(campaign, metric, values, scale="linear", hidden=False):
    """One panel: cells on x, a line per arm, the per-seed min/max shaded."""
    cells = campaign["cells"]
    arms = [arm for arm in campaign["arms"] if any(arm in values.get(cell, {}) for cell in cells)]
    if not cells or not arms:
        return None
    all_values = [value for cell in cells for arm in values.get(cell, {}) for value in values[cell][arm]]
    if not all_values:
        return None
    if scale == "log":
        if any(value <= 0 for value in all_values):
            return None
        lo = min(all_values) * 0.9
        hi = max(all_values) * 1.1
        mapped = lambda value: math.log10(value)
        ticks = _log_ticks(lo, hi)
    else:
        if metric.unit in ("share", "%"):
            lo = 0.0
            hi = max(all_values) * 1.06
        else:
            lo = min(0.0, min(all_values))
            hi = max(all_values)
            pad = (hi - lo) * 0.06
            lo, hi = lo - pad, hi + pad
        if hi <= lo:
            hi = lo + 1.0
        mapped = lambda value: value
        ticks = _linear_ticks(lo, hi, 4)
    mlo, mhi = mapped(lo), mapped(hi)
    width, height = 420, 280
    left, right, top, bottom = 58, 16, 52, 52
    plot_w = width - left - right
    plot_h = height - top - bottom

    def x(index):
        return left + plot_w * (index + 0.5) / max(1, len(cells))

    def y(value):
        return top + plot_h * (1 - (mapped(value) - mlo) / (mhi - mlo))

    title = campaign["manifest"].get("campaign") or "campaign"
    parts = [_svg_open(width, height, f"{metric.label}: {title}", hidden=hidden)]
    parts.append(f'<text class="label" x="10" y="18" font-size="10.5" font-weight="600">'
                 f'{html.escape(_truncate(metric.label, 44))}</text>')
    direction = "higher is better" if metric.higher_better else "lower is better"
    scale_note = " · log" if scale == "log" else ""
    parts.append(f'<text class="small" x="10" y="32" font-size="8.5">'
                 f'{direction} · {html.escape(_raw_unit_label(metric.unit))}{scale_note}</text>')
    for value in ticks:
        if not (lo - 1e-12 <= value <= hi + 1e-12):
            continue
        yy = y(value)
        parts.append(f'<line class="axis" x1="{left}" y1="{yy:.1f}" x2="{width - right}" y2="{yy:.1f}" />')
        parts.append(f'<text class="tick" x="{left - 6}" y="{yy + 3:.1f}" text-anchor="end">'
                     f'{html.escape(_fmt(value, 2))}</text>')
    if lo < 0 < hi:
        parts.append(f'<line class="zero" x1="{left}" y1="{y(0):.1f}" x2="{width - right}" y2="{y(0):.1f}" />')
    for index, cell in enumerate(cells):
        parts.append(f'<text class="tick" x="{x(index):.1f}" y="{height - 28}" text-anchor="middle">'
                     f'{html.escape(cell)}</text>')
    for arm_index, arm in enumerate(arms):
        colour = PALETTE[arm_index % len(PALETTE)]
        points = []
        for index, cell in enumerate(cells):
            seeds = values.get(cell, {}).get(arm) or []
            if scale == "log":
                seeds = [value for value in seeds if value > 0]
            if not seeds:
                continue
            points.append((index, statistics.mean(seeds), min(seeds), max(seeds)))
        if not points:
            continue
        band = [f'{x(index):.1f},{y(_high):.1f}' for index, _mean, _low, _high in points]
        band += [f'{x(index):.1f},{y(_low):.1f}' for index, _mean, _low, _high in reversed(points)]
        parts.append(f'<polygon class="band" style="fill:{colour}" points="{" ".join(band)}" />')
        path = " ".join(
            f'{"M" if i == 0 else "L"}{x(index):.1f},{y(mean):.1f}'
            for i, (index, mean, _low, _high) in enumerate(points)
        )
        parts.append(f'<path class="line" style="stroke:{colour}" d="{path}" />')
        for index, mean, _low, _high in points:
            parts.append(f'<circle cx="{x(index):.1f}" cy="{y(mean):.1f}" r="2.8" fill="{colour}" />')
        parts.append(f'<text class="tick" x="{width - right}" y="{top + 8 + arm_index * 11}" '
                     f'text-anchor="end" fill="{colour}">{html.escape(arm)}</text>')
    parts.append("</svg>")
    return "".join(parts)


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


def _figure(linear, log, caption, log_available=True):
    """A figure with the two scales, and the checkbox that swaps them without a network."""
    if log:
        body = (f'<div class="scale-lin">{linear}</div>'
                f'<div class="scale-log" hidden>{log}</div>')
        control = ('<label class="scale-toggle"><input type="checkbox" class="log-toggle"> '
                   'log scale</label>')
    else:
        body = f'<div class="scale-lin">{linear}</div>'
        control = ('<label class="scale-toggle" title="log needs strictly positive values">'
                   '<input type="checkbox" class="log-toggle" disabled> log scale</label>')
    return f'<figure>{body}<figcaption>{caption} {control}</figcaption></figure>'


def render(campaign):
    """The page as one string, and the figures as name -> SVG."""
    diffs = differences(campaign)
    figures = {}
    headline = _headline(campaign, diffs)
    arm_colours = {
        arm: PALETTE[index % len(PALETTE)] for index, arm in enumerate(campaign["arms"])
    }
    rule = campaign.get("rule") or {}

    # Changes against the baseline.
    change_sections = []
    for family in FAMILIES:
        metrics = [metric for metric in METRICS if metric.family == family and metric.key in diffs]
        if not metrics:
            continue
        blocks = []
        for metric in metrics:
            condition = None
            for step in rule.get("decisions") or []:
                candidate = (step.get("when") or {}).get(metric.key)
                if isinstance(candidate, dict):
                    condition = candidate
                    break
            raw_rows = _difference_rows(campaign["cells"], diffs[metric.key])
            percent = bool(raw_rows) and all(row["base"] for row in raw_rows)
            rows = _difference_rows(campaign["cells"], diffs[metric.key], percent)
            linear = _difference_svg(
                metric, rows, campaign["arms"], arm_colours, campaign["baseline"], condition,
                "linear", percent=percent,
            )
            if not linear:
                continue
            log = _difference_svg(
                metric, rows, campaign["arms"], arm_colours, campaign["baseline"], condition,
                "symlog", percent=percent,
            )
            figures[f"changes-{metric.key}.svg"] = linear
            if log:
                figures[f"changes-{metric.key}-log.svg"] = log
            basis = ("percent of the baseline" if percent else
                     "the metric's own units, because a baseline is zero")
            caption = (f"{html.escape(metric.label)} · per-seed change from "
                       f"{html.escape(str(campaign['baseline']))} as {basis}; the bar is the 95% CI, "
                       f"the dot the mean, and the absolute value is in the tooltip and the table. "
                       f"Rule thresholds are dashed. n is in the tooltip.")
            blocks.append(_figure(linear, log, caption))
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
        all_values = [value for cell in values.values() for seeds in cell.values() for value in seeds]
        linear = _band_line_svg(campaign, metric, values, "linear")
        if not linear:
            continue
        log = _band_line_svg(campaign, metric, values, "log") if all(
            value > 0 for value in all_values
        ) else None
        figures[f"sweep-{key}.svg"] = linear
        if log:
            figures[f"sweep-{key}-log.svg"] = log
        caption = (f"{html.escape(metric.label)} by load; the line is the mean and the band the "
                   f"per-seed min and max. Log is offered for strictly positive quantities.")
        sweep_sections.append(_figure(linear, log, caption))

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
.chart[hidden], .scale-lin[hidden], .scale-log[hidden] {{ display: none; }}
.scale-toggle {{ margin-left: 8px; color: var(--muted); font-size: 11px; white-space: nowrap; }}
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
<script>
(() => {{
  for (const box of document.querySelectorAll("input.log-toggle")) {{
    box.addEventListener("change", () => {{
      const figure = box.closest("figure");
      if (!figure) return;
      const lin = figure.querySelector(".scale-lin");
      const log = figure.querySelector(".scale-log");
      if (!lin || !log) return;
      lin.hidden = box.checked;
      log.hidden = !box.checked;
    }});
  }}
}})();
</script>
</body>
</html>
"""
    return page, figures


PNG_STYLE = """<style>
text { font-family: DejaVu Sans, sans-serif; }
.axis { stroke: #d9d9d6; stroke-width: 1; }
.zero { stroke: #1b1b1b; stroke-width: 1.2; stroke-dasharray: 3 2; }
.threshold { stroke: #B8860B; stroke-width: 1; stroke-dasharray: 2 3; }
.dot { fill: #0072B2; }
.bar { stroke: #0072B2; stroke-width: 1.6; stroke-linecap: round; }
.band { fill: #0072B2; opacity: 0.16; }
.tick { fill: #666; font-size: 9px; }
.label { fill: #1b1b1b; font-size: 9.5px; }
.small { fill: #666; font-size: 8.5px; }
.line { fill: none; stroke-width: 1.8; stroke-linecap: round; stroke-linejoin: round; }
</style>"""


def _png_bytes(svg, width=1400):
    """Render the page's own SVG to PNG, with concrete light-mode colours and a bundled font."""
    try:
        import resvg_py
    except ImportError as exc:
        raise SystemExit(
            "PNG output needs resvg-py: python3 -m pip install resvg-py"
        ) from exc
    svg = re.sub(r"<style>.*?</style>", PNG_STYLE, svg, count=1, flags=re.S)
    options = {"svg_string": svg, "background": "#fcfcfa", "width": width}
    try:
        import matplotlib

        fonts = Path(matplotlib.get_data_path()) / "fonts" / "ttf"
        if fonts.is_dir():
            options["font_dirs"] = [str(fonts)]
            options["font_family"] = "DejaVu Sans"
    except ImportError:
        pass
    return bytes(resvg_py.svg_to_bytes(**options))


def write(directory, out=None, title=None, png=False):
    """Write campaign-results.json beside the results (or to `out`); no HTML page any more."""
    return write_results(directory, out), []


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("directory", help="a campaign results directory")
    parser.add_argument("--out", help="write the page here instead of beside the results")
    parser.add_argument("--title", help="override the campaign name")
    parser.add_argument("--png", action="store_true", help="also render each SVG to PNG (needs resvg-py)")
    args = parser.parse_args(argv)
    page, _figures = write(args.directory, args.out, args.title, png=args.png)
    print(f"wrote {page}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
