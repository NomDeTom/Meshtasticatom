"""Mechanical application of the pre-registered D18 thresholds."""

from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
from pathlib import Path

MODES = ("global", "local", "content", "time")
SEEDS = (1, 2, 3, 4, 5)
CAP_S = 43200.0
MIN_SHARE = 0.95
T2_CONDS = ("clean", "loss5", "line", "absent")


def expected_cells():
    cells = []
    for mode in MODES:
        for cond in T2_CONDS:
            cells.append(("T2", f"d18-{mode}-{cond}"))
        if mode == "time":
            cells.append(("T2", "d18-time-clean60"))
            cells.append(("T2", "d18-time-skew60"))
        for cond in ("clean", "loss5", "absent"):
            cells.append(("T7", f"d18-t7-{mode}-{cond}"))
        cells.append(
            ("T7", f"d18-t7-{mode}-{'skew' if mode == 'time' else 'reorder'}")
        )
        cells.append(("T7", f"d18-fill-24h-{mode}"))
    cells.extend(
        [
            ("T2", "d18-content-broadcast"),
            ("T2", "d18-local-sketch-off"),
            ("T2", "d18-content-sketch-off"),
            ("T7", "d18-t7-local-sketch-off"),
            ("T7", "d18-t7-content-sketch-off"),
        ]
    )
    return cells


def load_rows(directory):
    rows = {}
    for path in sorted(Path(directory).glob("*.json")):
        try:
            row = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(row, dict):
            continue
        cell = row.get("cell") or path.stem
        parts = cell.split("__")
        if len(parts) < 5:
            continue
        scenario, tag, seed = parts[0], parts[-1], int(parts[3][1:])
        rows[(scenario, tag, seed)] = row
    return rows


def _mode(tag):
    for mode in MODES:
        if f"-{mode}-" in tag or tag.startswith(f"d18-{mode}-"):
            return mode
    return "global"


def _median(values):
    values = [value for value in values if value is not None]
    return statistics.median(values) if values else None


def _number(value):
    return isinstance(value, (int, float)) and math.isfinite(value)


def _t2_ok(row):
    targets = len((row.get("roles") or {}).get("targets") or [])
    return (
        row.get("coordination") == "leaderless"
        and _number(row.get("catchup_s"))
        and row["catchup_s"] <= CAP_S
        and len(row.get("m13_by_node") or {}) == targets
        and targets > 0
    )


def _t7_ok(row):
    return (
        row.get("coordination") == "leaderless"
        and row.get("audit_mismatches") == 0
    )


def _cell_rows(rows, scenario, tag):
    return [rows.get((scenario, tag, seed)) for seed in SEEDS]


def _cell_ok(rows, scenario, tag):
    values = _cell_rows(rows, scenario, tag)
    if any(row is None for row in values):
        return False, "missing"
    if scenario == "T2":
        scores = []
        for row in values:
            targets = len((row.get("roles") or {}).get("targets") or [])
            if _t2_ok(row):
                scores.append(float(row["catchup_s"]))
            else:
                scores.append(CAP_S)
        return (_median(scores) or CAP_S) < CAP_S, "pooled median"
    scores = [0 if _t7_ok(row) else 1 for row in values]
    return (_median(scores) or 0) == 0, "pooled median"


def _share(rows, tag):
    values = [
        (row.get("bucket_convergence") or {}).get("bucket_summary_agree_share")
        for row in _cell_rows(rows, "T7", tag)
        if row is not None
    ]
    return _median(values)


def _airtime(rows, mode):
    tags = [
        ("T2", f"d18-{mode}-{cond}")
        for cond in ("clean", "loss5", "line", "absent")
    ]
    if mode == "time":
        tags += [("T2", "d18-time-clean60"), ("T2", "d18-time-skew60")]
    tags += [
        ("T7", f"d18-t7-{mode}-{cond}")
        for cond in ("clean", "loss5", "absent")
    ] + [("T7", f"d18-t7-{mode}-{'skew' if mode == 'time' else 'reorder'}")]
    values = []
    for scenario, tag in tags:
        for row in _cell_rows(rows, scenario, tag):
            if row is not None and _number(row.get("sr_bytes")):
                values.append(row["sr_bytes"])
    return _median(values)


def analyse(directory):
    rows = load_rows(directory)
    expected = expected_cells()
    report = {"cells": {}, "thresholds": {}}

    for scenario, tag in expected:
        ok, why = _cell_ok(rows, scenario, tag)
        report["cells"][f"{scenario}:{tag}"] = {"pass": ok, "why": why}

    t1_cells = [key for key, value in report["cells"].items()]
    t1_pass = all(report["cells"][key]["pass"] for key in t1_cells)
    mode_pass = {mode: True for mode in MODES}
    for key, value in report["cells"].items():
        tag = key.split(":", 1)[1]
        mode = _mode(tag)
        if not value["pass"]:
            mode_pass[mode] = False
    report["thresholds"]["1"] = {
        "pass": t1_pass,
        "failed": [key for key in t1_cells if not report["cells"][key]["pass"]],
        "modes": mode_pass,
    }

    t2 = {}
    for mode in MODES:
        conds = ("clean", "loss5", "absent")
        shares = [_share(rows, f"d18-t7-{mode}-{cond}") for cond in conds]
        shares.append(
            _share(rows, f"d18-t7-{mode}-{'skew' if mode == 'time' else 'reorder'}")
        )
        shares = [share for share in shares if share is not None]
        t2[mode] = {
            "shares": shares,
            "median": _median(shares),
            "pass": bool(shares) and _median(shares) >= MIN_SHARE,
        }
    report["thresholds"]["2"] = {
        "pass": t2["local"]["pass"],
        "modes": t2,
    }

    t3 = {}
    for mode in ("content", "time"):
        modes = t2[mode]
        closed = []
        for scenario, tag in expected:
            if scenario != "T7" or f"fill-24h-{mode}" in tag or f"-{mode}-" not in tag:
                continue
            for row in _cell_rows(rows, scenario, tag):
                if row is None:
                    continue
                for archive in (row.get("bucket_fill") or {}).get("archives") or []:
                    closed.append(archive.get("closed"))
        closed_ok = all(value == 0 for value in closed) if mode == "content" else True
        t3[mode] = {
            "share": modes["median"],
            "closed_ok": closed_ok,
            "pass": modes["pass"] and closed_ok,
        }
    report["thresholds"]["3"] = {
        "pass": all(t3[mode]["pass"] for mode in t3),
        "modes": t3,
    }

    passing = [
        mode
        for mode in MODES
        if report["thresholds"]["1"]["modes"][mode]
        and report["thresholds"]["2"]["modes"][mode]["pass"]
        and report["thresholds"]["3"].get("modes", {}).get(mode, {"pass": True})[
            "pass"
        ]
    ]
    airtimes = {mode: _airtime(rows, mode) for mode in MODES}
    oracle = airtimes.get("global")
    report["thresholds"]["4"] = {
        "passing": passing,
        "airtime": airtimes,
        "ratio_to_global": {
            mode: (value / oracle if value and oracle else None)
            for mode, value in airtimes.items()
        },
    }

    t5 = {}
    for mode in MODES:
        t2_ok, _ = _cell_ok(rows, "T2", f"d18-{mode}-absent")
        t7_ok, _ = _cell_ok(rows, "T7", f"d18-t7-{mode}-absent")
        t2_air = _median(
            [
                row.get("sr_bytes")
                for row in _cell_rows(rows, "T2", f"d18-{mode}-absent")
                if row is not None
            ]
        )
        t7_air = _median(
            [
                row.get("sr_bytes")
                for row in _cell_rows(rows, "T7", f"d18-t7-{mode}-absent")
                if row is not None
            ]
        )
        t5[mode] = {
            "t2": t2_ok,
            "t7": t7_ok,
            "pass": t2_ok and t7_ok,
            "share": _share(rows, f"d18-t7-{mode}-absent"),
            "t2_airtime": t2_air,
            "t7_airtime": t7_air,
        }
    report["thresholds"]["5"] = {
        "pass": all(value["pass"] for value in t5.values()),
        "modes": t5,
    }

    content_share = report["thresholds"]["3"]["modes"]["content"]["share"]
    directed = _airtime(rows, "content")
    t6 = {}
    for tag in ("d18-content-broadcast",):
        ok, _ = _cell_ok(rows, "T2", tag)
        rows_air = [
            row.get("sr_bytes")
            for row in _cell_rows(rows, "T2", tag)
            if row is not None and _number(row.get("sr_bytes"))
        ]
        air = _median(rows_air)
        t6[tag] = {
            "pass": ok and content_share is not None and content_share >= MIN_SHARE,
            "airtime": air,
            "ratio": (air / directed if air and directed else None),
        }
    report["thresholds"]["6"] = {
        "pass": all(value["pass"] for value in t6.values()),
        "cells": t6,
    }

    sketch = {}
    for mode in ("local", "content"):
        for scenario in ("T2", "T7"):
            on_tag = (
                f"d18-{mode}-clean"
                if scenario == "T2"
                else f"d18-t7-{mode}-clean"
            )
            off_tag = (
                f"d18-{mode}-sketch-off"
                if scenario == "T2"
                else f"d18-t7-{mode}-sketch-off"
            )
            on = [row for row in _cell_rows(rows, scenario, on_tag) if row]
            off = [row for row in _cell_rows(rows, scenario, off_tag) if row]
            sketch[f"{scenario}:{mode}"] = {
                "on_sr_bytes": _median([row.get("sr_bytes") for row in on]),
                "off_sr_bytes": _median([row.get("sr_bytes") for row in off]),
                "on_enum_requests": _median(
                    [(row.get("sfpp") or {}).get("enum_requests") for row in on]
                ),
                "off_enum_requests": _median(
                    [(row.get("sfpp") or {}).get("enum_requests") for row in off]
                ),
                "on_item_requests": _median(
                    [(row.get("sfpp") or {}).get("item_requests") for row in on]
                ),
                "off_item_requests": _median(
                    [(row.get("sfpp") or {}).get("item_requests") for row in off]
                ),
            }
    report["sketch"] = sketch
    return report


def format_report(report):
    lines = []
    t1 = report["thresholds"]["1"]
    lines.append(
        f"threshold 1 convergence: {'PASS' if t1['pass'] else 'FAIL'}"
    )
    if not t1["pass"]:
        for key in t1["failed"]:
            lines.append(f"  fail {key}")
        for mode, ok in t1["modes"].items():
            if not ok:
                lines.append(f"  mode {mode} fails convergence")
    t2 = report["thresholds"]["2"]
    lines.append("threshold 2 local summary: " + ("PASS" if t2["pass"] else "FAIL"))
    for mode in MODES:
        entry = t2["modes"][mode]
        share = f"{entry['median']:.4f}" if entry["median"] is not None else "n/a"
        lines.append(f"  {mode:7s} share {share}")
    t3 = report["thresholds"]["3"]
    lines.append("threshold 3 content/time summary: " + ("PASS" if t3["pass"] else "FAIL"))
    for mode in ("content", "time"):
        entry = t3["modes"][mode]
        share = f"{entry['share']:.4f}" if entry["share"] is not None else "n/a"
        lines.append(
            f"  {mode:7s} share {share} closed_ok={entry['closed_ok']}"
        )
    t4 = report["thresholds"]["4"]
    lines.append("threshold 4 airtime ranking (report):")
    for mode in MODES:
        air = t4["airtime"][mode]
        ratio = t4["ratio_to_global"][mode]
        text = f"{air:.0f}" if air is not None else "n/a"
        rel = f"{ratio:.2f}x" if ratio is not None else "n/a"
        passed = "pass" if mode in t4["passing"] else "not-ranked"
        lines.append(f"  {mode:7s} {text} {rel} ({passed})")
    t5 = report["thresholds"]["5"]
    lines.append("threshold 5 absent: " + ("PASS" if t5["pass"] else "FAIL"))
    for mode in MODES:
        entry = t5["modes"][mode]
        lines.append(
            f"  {mode:7s} t2={entry['t2']} t7={entry['t7']} share={entry['share']} "
            f"airtime T2={entry['t2_airtime']} T7={entry['t7_airtime']}"
        )
    t6 = report["thresholds"]["6"]
    lines.append("threshold 6 passive content: " + ("PASS" if t6["pass"] else "FAIL"))
    for tag, entry in t6["cells"].items():
        air = f"{entry['airtime']:.0f}" if entry["airtime"] is not None else "n/a"
        lines.append(f"  {tag:24s} airtime={air} ratio={entry['ratio']}")
    lines.append("sketch on/off (report):")
    for key, entry in report["sketch"].items():
        lines.append(
            f"  {key:10s} sr_bytes {entry['on_sr_bytes']} -> {entry['off_sr_bytes']} "
            f"enum_req {entry['on_enum_requests']} -> {entry['off_enum_requests']} "
            f"item_req {entry['on_item_requests']} -> {entry['off_item_requests']}"
        )
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="sfpp.analyse_d18")
    ap.add_argument("--dir", required=True)
    ap.add_argument("--strict", action="store_true")
    args = ap.parse_args(argv)
    report = analyse(args.dir)
    print(format_report(report))
    hard = ("1", "2", "3", "5", "6")
    failed = [key for key in hard if not report["thresholds"][key]["pass"]]
    if args.strict and failed:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
