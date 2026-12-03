"""Check the switch campaign: every switch fires, and every run matches the previous merge.

One baseline run plus one run per switch. A switch's own counter must be non-zero; a switch
with no counter is listed UNPROVEN, never silently passed. Each run is compared with the
previous merge's switch-check by sim_compare; a merge that declares the switches it expects
to move passes for those, and any other move is a failure.

    python -m sfpp.switch_check RESULTS [--previous DIR] [--expect name,...] [--out DIR]
"""

import argparse
import json
from pathlib import Path

from . import campaign_runner as CR
from . import sim_compare as SC

# A few switches have a value rather than a counter, or a counter under another name.
SPECIAL = {
    "provide-transport": "provide_transport",
    "reply-hop-limit": "reply_hop_limited_frames",
}
# Campaign setup switches whose effect is counted under another name: DCR decisions that changed
# the CR, and sends held back by the channel-utilisation transmitter limit.
CAMPAIGN_COUNTERS = {
    "dcr": "dcr_changed",
    "channel-util-tx-limit-percent": "channel_util_blocked_sends",
}
DELIVERY = "delivery_ratio"
REACH = "reach_per_text"
AIRTIME = "sfpp_airtime_s"


def _result_files(directory):
    runs = {}
    for arm_dir in sorted(Path(directory).iterdir()):
        if not arm_dir.is_dir():
            continue
        files = [
            path
            for path in sorted(arm_dir.glob("*.json"))
            if path.name != "paired.json" and not path.name.endswith("-noabs.json")
        ]
        if not files:
            continue
        try:
            row = json.loads(files[0].read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(row, dict) and row.get("sim_version"):
            runs[arm_dir.name] = (files[0], row)
    return runs


def _value_for(name, row):
    for container in (
        row.get("sfpp") or {},
        row.get("counters") or {},
        row.get("traffic") or {},
        row.get("opts") or {},
    ):
        if name in container:
            return container[name]
    return None


def _counter(arm, row):
    """(counter name, value) for an arm, or (name, None) when the run has no such counter."""
    if arm == "provide-transport":
        return "broadcast_item_frames", _value_for("broadcast_item_frames", row)
    if arm == "retry-jitter":
        ledger = row.get("hole_ledger") or {}
        draws = sum(
            int(item.get("retry_jitter_draws") or 0)
            for item in ledger.values()
            if isinstance(item, dict)
        )
        return "retry_jitter_draws", draws
    if arm in ("capture-collision", "capture-threshold-db", "payload-overlap-loss"):
        capture = row.get("capture_collision") or {}
        name = {
            "capture-collision": "capture_lost_to_collision",
            "capture-threshold-db": "capture_lock_losses",
            "payload-overlap-loss": "capture_payload_losses",
        }[arm]
        return name, capture.get(name.replace("capture_", ""))
    name = CAMPAIGN_COUNTERS.get(arm)
    if name is not None:
        return name, _value_for(name, row)
    name = SPECIAL.get(arm, arm.replace("-", "_"))
    return name, _value_for(name, row)


def _delta(current, baseline, key):
    a = (current.get(key) if isinstance(current, dict) else None)
    b = (baseline.get(key) if isinstance(baseline, dict) else None)
    if not isinstance(a, (int, float)) or not isinstance(b, (int, float)):
        return "-"
    return f"{a - b:+.4g}"


def _fmt(value):
    if value is None:
        return "-"
    if isinstance(value, float):
        return f"{value:.4g}"
    return str(value)


def check(bench=None, campaign=None, previous_bench=None, previous_campaign=None,
          expect=(), out=None, refused=None, baseline_on=None, defects=None):
    """Return (failures, lines) for the bench and campaign switch groups."""
    groups = [
        ("bench", bench, previous_bench),
        ("campaign", campaign, previous_campaign),
    ]
    failures = []
    rows = []
    for tool, current, previous in groups:
        if not current:
            continue
        runs = _result_files(current)
        prev_runs = _result_files(previous) if previous else {}
        baseline_path, baseline = runs.get("baseline") or (None, {})
        base_metrics = CR.metrics_of(baseline) if baseline else {}
        if tool == "campaign" and refused:
            for arm, reason in refused.items():
                rows.append((arm, tool, "refused", "-", "-", "-", str(reason), "-", "-", "-"))
        if tool == "campaign" and defects:
            for arm, reason in defects.items():
                rows.append((arm, tool, "DEFECT", "-", "-", "-", str(reason), "-", "-", "-"))
        if tool == "bench" and baseline_on:
            for arm in baseline_on:
                rows.append(
                    (arm, tool, "untestable", "-", "-", "-", "on in baseline", "-", "-", "-")
                )
        for arm, (path, row) in runs.items():
            if arm == "baseline":
                continue
            name, value = _counter(arm, row)
            base_value = _value_for(name, baseline)
            if value is None:
                fired = "UNPROVEN"
            elif isinstance(value, (int, float)) and isinstance(base_value, (int, float)):
                fired = "y" if value != base_value else "n"
            elif isinstance(value, (int, float)):
                fired = "y" if value > 0 else "n"
            else:
                fired = "y" if value != base_value else "n"
            if fired == "n":
                failures.append(f"{tool} {arm}: {name} does not differ from baseline")
            expected = arm in expect
            identical = "y" if not SC.compare(baseline_path, path)[0] else "n"
            if identical == "y" and not expected:
                failures.append(f"{tool} {arm}: identical to baseline")
            equal = "-"
            changed = False
            if arm in prev_runs:
                differences, _notes = SC.compare(prev_runs[arm][0], path)
                changed = bool(differences)
                equal = "n" if changed else "y"
            if changed and not expected:
                failures.append(f"{tool} {arm}: run changed but the merge did not declare it")
            metrics = CR.metrics_of(row)
            note = "not a bench switch" if tool == "campaign" else ""
            if changed and expected:
                note = (note + "; " if note else "") + "declared move"
            rows.append(
                (
                    arm,
                    tool,
                    fired,
                    _fmt(value),
                    identical,
                    equal,
                    note,
                    _delta(metrics, base_metrics, DELIVERY),
                    _delta(metrics, base_metrics, REACH),
                    _delta(metrics, base_metrics, AIRTIME),
                )
            )
    header = (
        "| switch | tool | fired | counter | identical to baseline | equal to previous | note | "
        "d delivery | d reach | d SF++ airtime (s) |"
    )
    lines = [header, "| --- | --- | --- | ---: | --- | --- | --- | ---: | ---: | ---: |"]
    for row in rows:
        lines.append("| " + " | ".join(str(item) for item in row) + " |")
    target = Path(out) if out else Path(bench or campaign)
    target.mkdir(parents=True, exist_ok=True)
    (target / "switch-check.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    with (target / "switch-check.tsv").open("w", encoding="utf-8") as handle:
        handle.write(
            "switch\ttool\tfired\tcounter\tequal_to_previous\tnote\t"
            "d_delivery\td_reach\td_airtime_s\n"
        )
        for row in rows:
            handle.write("\t".join(str(item) for item in row) + "\n")
    return failures, lines


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--bench", default=None, help="bench switch-check results directory")
    parser.add_argument("--campaign", default=None, help="campaign-tool results directory")
    parser.add_argument("--previous-bench", default=None)
    parser.add_argument("--previous-campaign", default=None)
    parser.add_argument("--expect", default="")
    parser.add_argument("--refused-from", default=None,
                        help="a spec whose 'refused' mapping is listed, not failed")
    parser.add_argument("--baseline-on-from", default=None,
                        help="a spec whose 'baseline_on' switches are listed untestable")
    parser.add_argument("--defects-from", default=None,
                        help="a spec whose 'defects' switches are listed with their traceback")
    parser.add_argument("--out", default=None)
    args = parser.parse_args(argv)
    if not args.bench and not args.campaign:
        parser.error("give --bench and/or --campaign")
    expect = {name for name in args.expect.replace(",", " ").split() if name}
    refused = None
    if args.refused_from:
        try:
            refused = json.loads(Path(args.refused_from).read_text(encoding="utf-8")).get("refused")
        except (OSError, ValueError):
            refused = None
    defects = None
    if args.defects_from:
        try:
            defects = json.loads(Path(args.defects_from).read_text(encoding="utf-8")).get("defects")
        except (OSError, ValueError):
            defects = None
    baseline_on = None
    if args.baseline_on_from:
        try:
            baseline_on = json.loads(Path(args.baseline_on_from).read_text(encoding="utf-8")).get("baseline_on")
        except (OSError, ValueError):
            baseline_on = None
    failures, lines = check(
        bench=args.bench,
        campaign=args.campaign,
        previous_bench=args.previous_bench,
        previous_campaign=args.previous_campaign,
        expect=expect,
        out=args.out,
        refused=refused,
        baseline_on=baseline_on,
        defects=defects,
    )
    print("\n".join(lines))
    if failures:
        for failure in failures:
            print(f"FAIL: {failure}")
        return 1
    print(f"switch-check: {len(lines) - 2} runs, no failure")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
