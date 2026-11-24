"""Summarise a D1 results directory: groups, D19 gates, and paired 95% intervals.

Usage:
    python -m sfpp.summarise_d1 --dir /home/user/Meshtasticatom-sim-results/d1-arms-xxxxxxx

Every file must carry sim_version and transport_commit and must not be dirty; the script refuses
otherwise, because a mixed or uncommitted set cannot be compared.
"""

import argparse
import glob
import json
import math
import os
import re
import statistics
import sys

# Two-sided 95% t critical values, enough for the campaign's 10 seeds and a little beyond.
_T95 = {
    1: 12.706, 2: 4.303, 3: 3.182, 4: 2.776, 5: 2.571, 6: 2.447,
    7: 2.365, 8: 2.306, 9: 2.262, 10: 2.228, 11: 2.201, 12: 2.179,
    13: 2.160, 14: 2.145, 15: 2.131, 16: 2.120, 17: 2.110, 18: 2.101,
    19: 2.093, 20: 2.086, 21: 2.080, 22: 2.074, 23: 2.069, 24: 2.064,
    25: 2.060, 26: 2.056, 27: 2.052, 28: 2.048, 29: 2.045, 30: 2.042,
}

METRICS = (
    "m13_p50",
    "m13_p90",
    "sync_airtime_ms",
    "sync_bytes",
    "m14_share",
    "m14_lag",
    "pickups",
    "never_held",
    "coverage_p10",
    "live_delta",
    "busy_delta",
)


def _t(df):
    return _T95.get(df, 1.96)


def _mean(values):
    values = [v for v in values if isinstance(v, (int, float))]
    return statistics.mean(values) if values else None


def _ci(diffs):
    diffs = [d for d in diffs if isinstance(d, (int, float))]
    if len(diffs) < 2:
        return (diffs[0] if diffs else None, None, None)
    m = statistics.mean(diffs)
    sd = statistics.stdev(diffs)
    half = _t(len(diffs) - 1) * sd / math.sqrt(len(diffs))
    return m, m - half, m + half


def _get(r, *path, default=None):
    cur = r
    for part in path:
        if not isinstance(cur, dict) or part not in cur:
            return default
        cur = cur[part]
    return cur


def _metrics(r):
    d19 = r.get("d19") or {}
    delta = r.get("d19_delta") or {}
    return {
        "m13_p50": r.get("m13_catchup_s_p50", r.get("catchup_s")),
        "m13_p90": r.get("m13_catchup_s_p90", r.get("catchup_s")),
        "sync_airtime_ms": r.get("sr_airtime_ms")
        or _get(r, "sfpp", "sr_airtime_ms"),
        "sync_bytes": r.get("sr_bytes") or _get(r, "sfpp", "sr_bytes"),
        "m14_share": r.get("m14_share"),
        "m14_lag": r.get("m14_when_p50_s"),
        "pickups": r.get("bystander_pickups"),
        "never_held": d19.get("never_held_share_mean"),
        "coverage_p10": d19.get("coverage_p10"),
        "live_delta": delta.get(
            "live_text_p10",
            (d19.get("live_text_p10") or 0.0)
            - ((r.get("d19_off") or {}).get("live_text_p10") or 0.0),
        )
        if d19
        else None,
        "busy_delta": delta.get(
            "busiest_node_channel_util_p90",
            (d19.get("busiest_node_channel_util_p90") or 0.0)
            - ((r.get("d19_off") or {}).get("busiest_node_channel_util_p90") or 0.0),
        )
        if d19
        else None,
    }


def _key(r):
    return (
        r.get("scenario"),
        r.get("preset"),
        r.get("arm"),
        r.get("provide_transport", "dm"),
        r.get("bucket_mode", "local"),
        r.get("coordination", "leaderless"),
        r.get("n"),
        r.get("behind", 0),
        r.get("advert_rotation", "round-robin"),
    )


def _group_key(r):
    return _key(r)[:6] + (
        r.get("n"),
        r.get("behind", 0),
        r.get("advert_rotation", "round-robin"),
    )


def _load(directory):
    files = sorted(glob.glob(os.path.join(directory, "*.json")))
    rows = []
    bad = []
    for path in files:
        try:
            with open(path, encoding="utf-8") as handle:
                row = json.load(handle)
        except Exception as exc:  # noqa: BLE001
            bad.append((path, f"unreadable: {exc}"))
            continue
        if not row.get("sim_version") or not row.get("transport_commit"):
            bad.append((path, "no sim_version/transport_commit"))
        elif row.get("dirty"):
            bad.append((path, "dirty"))
        else:
            if row.get("seed") is None:
                match = re.search(r"__s(\d+)__", os.path.basename(path))
                if match:
                    row["seed"] = int(match.group(1))
            rows.append(row)
    if bad:
        for path, why in bad:
            print(f"REFUSE {os.path.basename(path)}: {why}", file=sys.stderr)
        raise SystemExit(2)
    if not rows:
        raise SystemExit(f"no result JSON in {directory}")
    return rows


def _grouped(rows):
    groups = {}
    for row in rows:
        groups.setdefault(_group_key(row), []).append(row)
    return groups


def _pooled_m13(group):
    """p50/p90 over every target and seed, not a mean of per-run percentiles."""
    values = []
    for row in group:
        by_node = row.get("m13_by_node") or {}
        if by_node:
            values.extend(by_node.values())
        elif isinstance(row.get("catchup_s"), (int, float)):
            values.append(row["catchup_s"])
    if not values:
        return None, None
    values.sort()
    pick = lambda q: values[min(len(values) - 1, int(q * (len(values) - 1)))]  # noqa: E731
    return pick(0.50), pick(0.90)


def _d19_verdict(group):
    m = {k: _mean([_metrics(r)[k] for r in group]) for k in METRICS}
    missing = [
        name
        for name, value in (
            ("loss", m["never_held"]),
            ("coverage", m["coverage_p10"]),
            ("live_delta", m["live_delta"]),
            ("busy_delta", m["busy_delta"]),
        )
        if value is None
    ]
    if missing:
        return "n/a", m
    ok = (
        m["never_held"] <= 0.05
        and m["coverage_p10"] >= 0.90
        and m["live_delta"] >= -0.01
        and m["busy_delta"] <= 2.0
    )
    return "PASS" if ok else "FAIL", m


def _fmt(value, digits=3):
    if value is None:
        return "-"
    if isinstance(value, float):
        return f"{value:.{digits}f}"
    return str(value)


def _role_key(row):
    return json.dumps(row.get("roles"), sort_keys=True) if row.get("roles") else None


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dir", required=True, help="results directory (the script refuses dirty rows)")
    args = ap.parse_args(argv)
    all_rows = _load(args.dir)
    # Attach the separate SF++-off result to its on counterpart, so D19 deltas are paired.
    index = {}
    for row in all_rows:
        off_key = (
            row.get("scenario"), row.get("preset"), row.get("arm"),
            row.get("provide_transport", "dm"), row.get("bucket_mode", "local"),
            row.get("coordination", "leaderless"), row.get("n"),
            row.get("behind", 0), row.get("advert_rotation", "round-robin"),
            row.get("seed"),
        )
        index.setdefault((off_key, bool(row.get("baseline"))), row)
    for row in all_rows:
        if row.get("baseline"):
            continue
        off_key = (
            row.get("scenario"), row.get("preset"), row.get("arm"),
            row.get("provide_transport", "dm"), row.get("bucket_mode", "local"),
            row.get("coordination", "leaderless"), row.get("n"),
            row.get("behind", 0), row.get("advert_rotation", "round-robin"),
            row.get("seed"),
        )
        off = index.get((off_key, True))
        if off and row.get("d19") and off.get("d19"):
            row["d19_off"] = off["d19"]
            row["d19_delta"] = {
                "live_text_p10": (row["d19"].get("live_text_p10") or 0.0)
                - (off["d19"].get("live_text_p10") or 0.0),
                "busiest_node_channel_util_p90": (
                    row["d19"].get("busiest_node_channel_util_p90") or 0.0
                )
                - (off["d19"].get("busiest_node_channel_util_p90") or 0.0),
            }
    bad_roles = []
    for row in all_rows:
        if row.get("baseline"):
            continue
        off_key = (
            row.get("scenario"), row.get("preset"), row.get("arm"),
            row.get("provide_transport", "dm"), row.get("bucket_mode", "local"),
            row.get("coordination", "leaderless"), row.get("n"),
            row.get("behind", 0), row.get("advert_rotation", "round-robin"),
            row.get("seed"),
        )
        off = index.get((off_key, True))
        if off is None:
            continue
        on_roles, off_roles = _role_key(row), _role_key(off)
        if on_roles and off_roles and on_roles != off_roles:
            bad_roles.append((row.get("scenario"), row.get("seed"), on_roles, off_roles))
        elif on_roles and not off_roles:
            bad_roles.append((row.get("scenario"), row.get("seed"), "on has roles", "off missing"))
    if bad_roles:
        for scenario, seed, on_roles, off_roles in bad_roles[:10]:
            print(f"REFUSE roles differ: {scenario} seed {seed}: {on_roles} != {off_roles}", file=sys.stderr)
        raise SystemExit(3)
    rows = [r for r in all_rows if not r.get("baseline")]
    groups = _grouped(rows)
    print(f"# D1 summary: {args.dir}")
    print(f"{len(rows)} rows, {len(groups)} groups\n")

    print("## Groups (mean over seeds)")
    header = (
        "scenario|preset|arm|transport|bucket|coord|N|behind|seeds|"
        "M13 p50|M13 p90|sync ms|sync B|M14|M14 lag|pickups|"
        "never-held|coverage p10|live Δ|busy Δ|D19|rotation"
    )
    print(header)
    print("|".join("-" for _ in header.split("|")))
    for key in sorted(groups, key=str):
        group = groups[key]
        verdict, m = _d19_verdict(group)
        m13_p50, m13_p90 = _pooled_m13(group)
        scenario, preset, arm, transport, bucket, coord, n, behind, rotation = key
        values = [
            scenario, preset, arm, transport, bucket, coord,
            _fmt(n, 0), _fmt(behind, 0), str(len(group)),
            _fmt(m13_p50, 1), _fmt(m13_p90, 1),
            _fmt(m["sync_airtime_ms"], 1), _fmt(m["sync_bytes"], 0),
            _fmt(m["m14_share"], 3), _fmt(m["m14_lag"], 1),
            _fmt(m["pickups"], 0), _fmt(m["never_held"], 3),
            _fmt(m["coverage_p10"], 3), _fmt(m["live_delta"], 3),
            _fmt(m["busy_delta"], 3), verdict,
            rotation,
        ]
        print("|".join(values))

    print("\n## Paired 95% intervals across seeds")
    index = {_key(r): r for r in rows}
    by_group = {}
    for row in rows:
        by_group.setdefault(_group_key(row), {})[row.get("arm")] = (
            by_group.get(_group_key(row), {}).get(row.get("arm"), [])
        )
    # Build a seed-keyed index for pairing.
    paired = {}
    for row in rows:
        paired.setdefault(
            _key(row)[:6]
            + (
                row.get("n"),
                row.get("behind", 0),
                row.get("advert_rotation", "round-robin"),
                row.get("seed"),
            ),
            row,
        )

    print("scenario|preset|transport|bucket|coord|arm|against|metric|mean Δ|95% lo|95% hi|n")
    print("|".join("-" for _ in range(12)))
    seen = set()
    for row in rows:
        base_key = _key(row)
        scenario, preset, arm, transport, bucket, coord, n, behind, rotation = base_key
        group_key = base_key[:6] + (n, behind, rotation)
        for against, base_arm, base_coord in (
            ("C", "enum", coord),
            ("oracle", "enum", "authority"),
        ):
            base = paired.get(
                (
                    scenario, preset, base_arm, transport, bucket, base_coord, n, behind,
                    rotation, row.get("seed"),
                )
            )
            if base is None or arm == base_arm and against == "C":
                continue
            tag = (group_key, arm, against)
            if tag in seen:
                continue
            seen.add(tag)
            am = _metrics(row)
            bm = _metrics(base)
            for metric in METRICS:
                diffs = []
                for r in rows:
                    if (
                        r.get("scenario"), r.get("preset"), r.get("arm"),
                        r.get("provide_transport", "dm"), r.get("bucket_mode", "local"),
                        r.get("coordination", "leaderless"), r.get("n"),
                        r.get("behind", 0), r.get("advert_rotation", "round-robin"),
                    ) != (scenario, preset, arm, transport, bucket, coord, n, behind, rotation):
                        continue
                    b = paired.get(
                        (
                            scenario, preset, base_arm, transport, bucket, base_coord, n,
                            behind, rotation, r.get("seed"),
                        )
                    )
                    if b is None:
                        continue
                    a_val = _metrics(r)[metric]
                    b_val = _metrics(b)[metric]
                    if isinstance(a_val, (int, float)) and isinstance(b_val, (int, float)):
                        diffs.append(a_val - b_val)
                if not diffs:
                    continue
                mean, lo, hi = _ci(diffs)
                print(
                    f"{scenario}|{preset}|{transport}|{bucket}|{coord}|{arm}|{against}|"
                    f"{metric}|{_fmt(mean, 3)}|{_fmt(lo, 3)}|{_fmt(hi, 3)}|{len(diffs)}"
                )
    print("\nD19 gates: never-held <= 0.05, coverage p10 >= 0.90, live p10 delta >= -0.01, "
          "busiest p90 delta <= 2.0.")


if __name__ == "__main__":
    main()
