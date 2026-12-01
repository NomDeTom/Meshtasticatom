"""Read a switch-sensitivity campaign and say which switches moved which metrics.

The runner writes one result per arm, cell and seed. This reads the completed on results, pools
each arm per cell, and compares it with the baseline arm in the same cell. A switch with no metric
outside its rounding is reported ``inert``: that is the list the named switches are held to.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from . import campaign_runner as CR

# The headline set a switch is expected to move. Every value comes from CR.metrics_of.
HEADLINE = (
    "delivery_ratio",
    "reach_per_text",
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
    "m18_airtime_share",
    "advert_airtime_s",
    "detection_p50_s",
    "detection_p90_s",
    "m13_tau90_s",
    "m16_p90_s",
    "m22_p50_nodes_per_text",
    "m14_texts_reached",
)
# Rounding in metrics_of is a few decimals, and a mean over seeds can move in the last place.
EPSILON = 1e-6


def _load(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def results(out):
    """cell -> arm -> [result, ...] from the on-result files under `out`."""
    out = Path(out)
    grouped = {}
    for path in sorted(out.glob("*/[!_]*.json")):
        row = _load(path)
        if not isinstance(row, dict):
            continue
        if row.get("baseline") is True or path.name.endswith("-noabs.json"):
            continue
        # A campaign result has no `cell` key; the runner writes the cell into the file name,
        # `out/<arm>/<cell>__sNN.json`. Falling back to the arm directory made every arm its own
        # cell, so only the arm literally named baseline had a baseline to compare with.
        cell = row.get("cell") or path.stem.split("__", 1)[0]
        grouped.setdefault((cell, path.parent.name), []).append(row)
    tables = {}
    for (cell, arm), rows in grouped.items():
        tables.setdefault(cell, {})[arm] = rows
    return tables


def _mean(values):
    values = [value for value in values if isinstance(value, (int, float))]
    return sum(values) / len(values) if values else None


def compare(tables, baseline="baseline", metrics=HEADLINE):
    """Per cell and arm: the metrics that moved and by how much, or INERT."""
    report = {}
    for cell, arms in sorted(tables.items()):
        if baseline not in arms:
            continue
        base = {
            key: _mean([CR.metrics_of(row).get(key) for row in arms[baseline]])
            for key in metrics
        }
        for arm, rows in sorted(arms.items()):
            if arm == baseline:
                continue
            now = {
                key: _mean([CR.metrics_of(row).get(key) for row in rows])
                for key in metrics
            }
            moved = {}
            for key in metrics:
                before, after = base.get(key), now.get(key)
                if before is None or after is None:
                    continue
                if abs(after - before) > EPSILON:
                    moved[key] = {
                        "from": round(before, 6),
                        "to": round(after, 6),
                        "change": round(after - before, 6),
                        "fraction": round((after - before) / before, 6) if before else None,
                    }
            report.setdefault(arm, {})[cell] = {
                "baseline": baseline,
                "moved": moved,
                "inert": not moved,
            }
    return report


def write(out, report):
    out = Path(out)
    (out / "sensitivity.json").write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
    lines = ["# Switch sensitivity", ""]
    for arm, cells in sorted(report.items()):
        lines.append(f"## {arm}")
        for cell, row in sorted(cells.items()):
            if row["inert"]:
                lines.append(f"- {cell}: **INERT**")
                continue
            names = ", ".join(sorted(row["moved"]))
            lines.append(f"- {cell}: moved {names}")
        lines.append("")
    (out / "sensitivity.md").write_text("\n".join(lines) + "\n")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("out", help="a switch-sensitivity campaign output directory")
    parser.add_argument("--baseline", default="baseline")
    args = parser.parse_args(argv)
    report = compare(results(args.out), baseline=args.baseline)
    write(args.out, report)
    inert = sorted(
        arm for arm, cells in report.items() if all(row["inert"] for row in cells.values())
    )
    print(json.dumps({"arms": len(report), "inert": inert}, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
