#!/usr/bin/env bash
# Reply hop limit run (plan step 4.4, step 2 of 4 of the link-adaptation plan).
#
# Question: how far should a reply flood? Arms: fixed 3 (today), hops used + 2, hops used + 1,
# on the MVP preset. Cells: the standard and damaged observed-v4 world, 10 paired seeds, with the
# SF++-off and no-absence controls. Metrics: SF++ relay airtime/M18 (primary), M13 tau90, M16 p90,
# M22 p50 and M14, serve-once refusals and retries, M11 busiest node.
#
# Pre-registered: +1 if relay airtime falls at least 20% against fixed with M13 tau90, M16 p90 and
# M22 p50 each within 10%; else +2 if no metric is worse than fixed; else fixed.
#
# Run only from a sim-snap-<sha> snapshot of the commit under test, with the decoder built:
#   ROOT=/home/user/Meshtasticatom-wt/sim-snap-<sha> bash sfpp/run-hop-limits.sh
#   DRY=1 ROOT=... bash sfpp/run-hop-limits.sh    # one seed, standard cell, every arm + off
# Results go to sim-hop-limits-<sha>/ (or -dry). It never deletes or overwrites a result.
set -euo pipefail

ROOT=${ROOT:-/home/user/Meshtasticatom-wt/sim-current-reality}
PY=${PY:-/home/user/Meshtasticatom/.venv/bin/python}
SLOT=${SLOT:-/home/user/Meshtasticatom-sim-results/bin/sim-slot}
TOP=${TOP:-/home/user/mesh-corpus/uk-mesh-region/derived/topology-uk-mesh-region-observed-v4.json}
REPLAY=${REPLAY:-/home/user/mesh-corpus/uk-mesh-region/derived/same-day/observed-v4/eastcoast-mesh-replay-busiest24h-unique.csv}
DRY=${DRY:-0}
PARALLEL=${PARALLEL:-2}
SEEDS=${SEEDS:-"1 2 3 4 5 6 7 8 9 10"}
ARMS=("fixed" "request-plus-2" "request-plus-1")
if [[ "$DRY" == "1" ]]; then
    SEEDS="1"
    CELLS=("standard")
else
    CELLS=("standard" "damaged")
fi
SHORT_SHA=$(git -C "$ROOT" rev-parse --short HEAD 2>/dev/null || echo unknown)
if [[ -n "$(git -C "$ROOT" status --porcelain 2>/dev/null || true)" && "${ALLOW_DIRTY:-0}" != "1" ]]; then
    echo "runner refuses a dirty tree: commit, use a frozen worktree, or set ALLOW_DIRTY=1" >&2
    exit 1
fi
SUFFIX=""; [[ "$DRY" == "1" ]] && SUFFIX="-dry"
OUT=${OUT:-/home/user/Meshtasticatom-sim-results/sim-hop-limits-$SHORT_SHA$SUFFIX}
LOG="$OUT/run.log"
mkdir -p "$OUT" "$OUT/off"
for arm in "${ARMS[@]}"; do mkdir -p "$OUT/$arm"; done

# One memory-capped process per cell; sim-slot shares the box with anything else running.
CELL_TIMEOUT_S=${CELL_TIMEOUT_S:-5400}
locked_run() {
    local log="$1"; shift
    "$SLOT" systemd-run --user --scope -q -p MemoryMax=1500M -p MemorySwapMax=512M \
        -- bash -c "cd '$ROOT' && exec nice -n 10 timeout -k 30 '$CELL_TIMEOUT_S' '$PY' -m sfpp.bench $*" \
        > "$log" 2>&1
}

BASE="--scenario T2 --arm enum --preset NARROW_SLOW --cadence production --preload-buckets 8 \
 --change-adverts --coordination leaderless --object-time stamped --window-margin-s 300 \
 --retention-rows 0 --advert-arm W --advert-window-capacity adaptive --item-dedupe \
 --elapsed-windows --retention-hours 48 --window-hours 24 --hours 24 --region EU_N_868 \
 --topology-file $TOP --replay-texts $REPLAY --first-held-out auto --away-archive 0 --away-h 6,12 \
 --servers 10 --snr-jitter --mvp"

[[ -s "$OUT/manifest.json" ]] || (cd "$ROOT" && "$PY" -m sfpp.stamp --root "$ROOT" --write "$OUT/manifest.json" >/dev/null)
export SFPP_CAMPAIGN_MANIFEST="$OUT/manifest.json"
(cd "$ROOT" && "$PY" -m sfpp.stamp --root "$ROOT" --check "$OUT/manifest.json" >/dev/null)
(cd "$ROOT" && "$PY" -m sfpp.native_sketch --build >/dev/null)

runs=$(( ${#CELLS[@]} * $(echo "$SEEDS" | wc -w) ))
per=$(( ${#ARMS[@]} + 1 ))
if [[ "$DRY" != "1" ]]; then per=$(( per + ${#ARMS[@]} )); fi
est_min=$(( runs * per * 6 / PARALLEL ))
printf '%s reply hop limit run: %s cells x %s seeds x %s runs, PARALLEL=%s, about %s h, about %s MB\n' \
    "$(date -Is)" "${#CELLS[@]}" "$(echo "$SEEDS" | wc -w)" "$per" "$PARALLEL" \
    "$((est_min / 60))" "$((PARALLEL * 1500))" >> "$LOG"
echo "question: how far should a reply flood? arms fixed 3 / hops used +2 / +1; pre-registered +1 at >=20% relay-airtime fall with M13 tau90, M16 p90 and M22 p50 within 10%, else +2 if no metric is worse, else fixed." >> "$LOG"

pad() { printf '%02d' "$1"; }
cell_tag() { printf '%s' "$1"; }
cell_extra() { if [[ "$1" == "damaged" ]]; then printf ' --preload-drop 0.25'; fi; }

on_path() { printf '%s/%s/T2__enum__NARROW_SLOW__%s__s%s__%s.json' "$OUT" "$1" "$2" "$3" "$1"; }
off_path() { printf '%s/off/T2__enum__NARROW_SLOW__%s__s%s__off.json' "$OUT" "$1" "$2"; }
noabs_path() { printf '%s/%s/T2__enum__NARROW_SLOW__%s__s%s-noabs.json' "$OUT" "$1" "$2" "$3"; }

run_on() {
    local arm="$1" cell="$2" seed="$3"
    local out; out=$(on_path "$arm" "$cell" "$(pad "$seed")")
    [[ -s "$out" ]] && return 0
    local log="${out%.json}.log"
    local extra; extra=$(cell_extra "$cell")
    local arm_flag=""; [[ "$arm" != "fixed" ]] && arm_flag="--reply-hop-limit $arm"
    locked_run "$log" "$BASE$extra --seed $seed --out '$out' $arm_flag"
    printf '%s on %s %s s%s rc=%s\n' "$(date -Is)" "$arm" "$cell" "$seed" "$?" >> "$LOG"
}

run_off() {
    local cell="$1" seed="$2"
    local out; out=$(off_path "$cell" "$(pad "$seed")")
    [[ -s "$out" ]] && return 0
    local roles; roles=$(on_path "fixed" "$cell" "$(pad "$seed")")
    local log="${out%.json}.log"
    local extra; extra=$(cell_extra "$cell")
    locked_run "$log" "$BASE$extra --seed $seed --out '$out' --baseline --roles-from '$roles'"
    printf '%s off %s s%s rc=%s\n' "$(date -Is)" "$cell" "$seed" "$?" >> "$LOG"
}

run_noabs() {
    local arm="$1" cell="$2" seed="$3"
    local out; out=$(noabs_path "$arm" "$cell" "$(pad "$seed")")
    [[ -s "$out" ]] && return 0
    local log="${out%.json}.log"
    local extra; extra=$(cell_extra "$cell")
    local arm_flag=""; [[ "$arm" != "fixed" ]] && arm_flag="--reply-hop-limit $arm"
    locked_run "$log" "$BASE$extra --seed $seed --out '$out' --no-absence $arm_flag"
    printf '%s noabs %s %s s%s rc=%s\n' "$(date -Is)" "$arm" "$cell" "$seed" "$?" >> "$LOG"
}

throttle() { while (( $(jobs -rp | wc -l) >= PARALLEL )); do wait -n || true; done; }

for cell in "${CELLS[@]}"; do
    for seed in $SEEDS; do
        for arm in "${ARMS[@]}"; do
            run_on "$arm" "$cell" "$seed" &
            throttle
        done
        wait
        run_off "$cell" "$seed"
        for arm in "${ARMS[@]}"; do
            cp "$(off_path "$cell" "$(pad "$seed")")" "$OUT/$arm/$(basename "$(off_path "$cell" "$(pad "$seed")")")"
        done
        if [[ "$DRY" != "1" ]]; then
            for arm in "${ARMS[@]}"; do
                run_noabs "$arm" "$cell" "$seed" &
                throttle
            done
            wait
        fi
    done
done

for arm in "${ARMS[@]}"; do
    (cd "$ROOT" && "$PY" -m sfpp.scorecard paired "$OUT/$arm" --json "$OUT/$arm/paired.json") \
        > "$OUT/$arm/paired.txt" 2>&1 || true
done

(cd "$ROOT" && "$PY" - "$OUT" <<'PY'
import json, os, sys
from statistics import mean

out = sys.argv[1]
arms = ("fixed", "request-plus-2", "request-plus-1")
cells = ("standard", "damaged")
metrics = {}

def number(value):
    return value if isinstance(value, (int, float)) else None

def one(path):
    try:
        with open(path, encoding="utf-8") as handle:
            result = json.load(handle)
    except (OSError, ValueError):
        return None
    if result.get("baseline") is True:
        return None
    card = result.get("scorecard") or {}
    air = (card.get("airtime") or {}).get("per_node") or {}
    sfpp_s = air.get("sfpp_s")
    airtime = sum(sfpp_s) if sfpp_s else number((result.get("sr_airtime_ms") or 0) / 1000.0)
    session = card.get("session_catchup") or []
    taus = [row.get("tau_90_s") for row in session if number(row.get("tau_90_s")) is not None]
    lag = ((card.get("repair_lag") or {}).get("packet") or {}).get("p90_s")
    bonus = card.get("overhearing_bonus") or {}
    per_text = bonus.get("nodes_per_text") or {}
    sfpp = result.get("sfpp") or {}
    return {
        "seed": result.get("seed"),
        "sfpp_airtime_s": round(airtime, 1) if airtime is not None else None,
        "m18_airtime_share": (card.get("sfpp_share") or {}).get("run", {}).get("airtime_share"),
        "m13_tau90_s": round(mean(taus), 1) if taus else None,
        "m16_p90_s": lag,
        "m22_p50_nodes_per_text": per_text.get("median"),
        "m14_texts_reached": bonus.get("texts_reached"),
        "serve_once_refusals": sfpp.get("serve_once_skipped"),
        "item_retries": sfpp.get("item_retries"),
        "m11_busiest_node_channel_util_p90": (result.get("d19") or {}).get(
            "busiest_node_channel_util_p90"
        ),
    }

for cell in cells:
    for arm in arms:
        rows = []
        directory = os.path.join(out, arm)
        if not os.path.isdir(directory):
            continue
        for name in sorted(os.listdir(directory)):
            if not name.startswith(f"T2__enum__NARROW_SLOW__{cell}__") or "-noabs" in name:
                continue
            row = one(os.path.join(directory, name))
            if row is not None:
                rows.append(row)
        if rows:
            pooled = {}
            for key in rows[0]:
                if key == "seed":
                    continue
                values = [row[key] for row in rows if number(row[key]) is not None]
                pooled[key] = round(mean(values), 4) if values else None
            metrics[f"{cell}/{arm}"] = {"seeds": len(rows), "mean": pooled}

def rule(cell):
    fixed = metrics.get(f"{cell}/fixed", {}).get("mean")
    plus2 = metrics.get(f"{cell}/request-plus-2", {}).get("mean")
    plus1 = metrics.get(f"{cell}/request-plus-1", {}).get("mean")
    if not fixed or not plus1 or not plus2:
        return {"cell": cell, "decision": None, "reason": "missing an arm"}

    def drop(arm):
        base = fixed["sfpp_airtime_s"]
        return None if not base else 1.0 - arm["sfpp_airtime_s"] / base

    def within_10(arm, key, lower_is_worse=True):
        base, value = fixed.get(key), arm.get(key)
        if not number(base) or not number(value) or base == 0:
            return True
        change = value / base - 1.0
        worse = change > 0 if lower_is_worse else change < 0
        return not worse or abs(change) <= 0.10

    plus1_ok = (
        drop(plus1) is not None
        and drop(plus1) >= 0.20
        and within_10(plus1, "m13_tau90_s")
        and within_10(plus1, "m16_p90_s")
        and within_10(plus1, "m22_p50_nodes_per_text", lower_is_worse=False)
    )
    no_worse = all(
        not number(fixed.get(k)) or not number(plus2.get(k))
        or (plus2[k] <= fixed[k] if k != "m22_p50_nodes_per_text" else plus2[k] >= fixed[k])
        for k in (
            "sfpp_airtime_s",
            "m13_tau90_s",
            "m16_p90_s",
            "m22_p50_nodes_per_text",
            "m11_busiest_node_channel_util_p90",
        )
    )
    if plus1_ok:
        return {"cell": cell, "decision": "request-plus-1",
                "relay_airtime_drop_vs_fixed": round(drop(plus1), 4)}
    if no_worse:
        return {"cell": cell, "decision": "request-plus-2",
                "relay_airtime_drop_vs_fixed": round(drop(plus2), 4) if drop(plus2) is not None else None}
    return {"cell": cell, "decision": "fixed", "reason": "no arm passed the pre-registered rule"}

decisions = [rule(cell) for cell in cells]
payload = {"question": "how far should a reply flood?",
           "pre_registered": "+1 at >=20% relay-airtime fall with M13 tau90, M16 p90 and M22 p50 within 10%; else +2 if no metric worse than fixed; else fixed.",
           "dry_run": os.environ.get("DRY") == "1",
           "parallel": int(os.environ.get("PARALLEL", "2")),
           "metrics": metrics, "decisions": decisions}
with open(os.path.join(out, "hop-limits-metrics.json"), "w", encoding="utf-8") as handle:
    json.dump(payload, handle, indent=1, sort_keys=True)
with open(os.path.join(out, "decision.md"), "w", encoding="utf-8") as handle:
    handle.write("# Reply hop limits: pre-registered decision\n\n")
    handle.write(payload["pre_registered"] + "\n\n")
    for row in decisions:
        handle.write(f"- **{row['cell']}**: {row['decision']} — {row}\n")
print(json.dumps(payload, indent=1, sort_keys=True))
PY
) | tee "$OUT/analysis.txt"

printf '%s reply hop limit run done\n' "$(date -Is)" >> "$LOG"
