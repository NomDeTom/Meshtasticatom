#!/usr/bin/env bash
# D1 arms campaign: bench scenarios T2/T6/T16/T17/T7 for arms A/B/C/D/E, both presets, 10 seeds
# (M13/T17 get 20), plus D18, salt and window variants. Each cell is one memory-capped process,
# with a paired SF++-off run. Results are JSON under d1-arms-<sha>/ (OUT default) and each cell is
# claimed with an atomic mkdir, so PARALLEL=N can share one results directory.
#
# Run (read the estimate it prints, and the README):
#   PARALLEL=2 TIER=1 bash run-d1-arms.sh   # Tom's metrics first
#   SMOKE=1 bash run-d1-arms.sh             # one seed of every cell, on and off, clean tree
#   VERIFY=1 TIER=1 bash run-d1-arms.sh     # expected on/off cells; missing/failed list
#   ROOT=/path/to/snapshot OUT=... bash run-d1-arms.sh
# OUT defaults to d1-arms-<short sha> (or d1-arms-smoke-<sha>). It never deletes or overwrites.
set -euo pipefail

ROOT=${ROOT:-/home/user/Meshtasticatom-wt/sim-current-reality}
PY=${PY:-/home/user/Meshtasticatom/.venv/bin/python}
SHORT_SHA=$(git -C "$ROOT" rev-parse --short HEAD 2>/dev/null || echo unknown)
SMOKE=${SMOKE:-0}
PARALLEL=${PARALLEL:-1}
TIER=${TIER:-all}
PAIRED=${PAIRED:-1}
if [[ "$TIER" == "calibration" ]]; then PAIRED=0; fi
# Measured on this shape: a short T2/T16/T7-2h cell is ~2 s, a T7 24 h cell ~22 s (enum).
MEAN_SHORT_S=${MEAN_SHORT_S:-2}
MEAN_LONG_S=${MEAN_LONG_S:-22}
if [[ "$TIER" != "1" && "$TIER" != "2" && "$TIER" != "all" && "$TIER" != "calibration" ]]; then
    echo "TIER must be 1, 2, all or calibration" >&2
    exit 2
fi
if [[ "$SMOKE" == "1" ]]; then
    if [[ -n "$(git -C "$ROOT" status --porcelain)" ]]; then
        echo "smoke refuses a dirty tree: commit or use a frozen worktree" >&2
        exit 1
    fi
    OUT=${OUT:-/home/user/Meshtasticatom-sim-results/d1-arms-smoke-$SHORT_SHA}
    SEEDS=1
    PRESETS=SHORT_FAST
    EXTRA_SEEDS=""
    SMOKE_HOURS=${SMOKE_HOURS:-0.1}
    SMOKE_FLAG="--hours $SMOKE_HOURS"
else
    OUT=${OUT:-/home/user/Meshtasticatom-sim-results/d1-arms-$SHORT_SHA}
    SEEDS=${SEEDS:-"1 2 3 4 5 6 7 8 9 10"}
    PRESETS=${PRESETS:-"SHORT_FAST MEDIUM_SLOW"}
    EXTRA_SEEDS=${EXTRA_SEEDS:-"11 12 13 14 15 16 17 18 19 20"}
    SMOKE_FLAG=""
fi
FAILURES="$OUT/failures.log"
ARMS=${ARMS:-"sketch detector enum chain coded"}
LOCK="$OUT/.claims"
COUNT_ONLY=${COUNT_ONLY:-0}
ESTIMATE_ONLY=${ESTIMATE_ONLY:-0}
EST_CELLS=0
EST_SHORT=0
EST_LONG=0

mkdir -p "$OUT" "$LOCK"

CELL_TIMEOUT_S=${CELL_TIMEOUT_S:-7200}
VERIFY=${VERIFY:-0}
VERIFY_EXPECTED=0
VERIFY_MISSING=0
VERIFY_FAILED=0

_claim() {
    local lock="$1"; local out="$2"
    if [[ -s "$out" ]]; then return 1; fi
    if mkdir "$lock" 2>/dev/null; then return 0; fi
    if [[ ! -s "$out" && -d "$lock" ]]; then
        local now age
        now=$(date +%s)
        age=$(( now - $(stat -c %Y "$lock" 2>/dev/null || echo "$now") ))
        if (( age > CELL_TIMEOUT_S )); then
            rmdir "$lock" 2>/dev/null || true
            mkdir "$lock" 2>/dev/null && return 0
        fi
    fi
    return 1
}

_release() { rmdir "$1" 2>/dev/null || true; }

_failed_in_log() {
    grep -Fq "$(printf '\t%s\t' "$1")" "$FAILURES" 2>/dev/null
}

_verify_cell() {
    local name="$1"; local out="$2"; local off="$3"
    VERIFY_EXPECTED=$((VERIFY_EXPECTED + 1))
    printf '%s\n' "$name" >> "$EXPECTED_FILE"
    if _failed_in_log "$name"; then
        echo "FAILED  $name"
        VERIFY_FAILED=$((VERIFY_FAILED + 1))
    elif [[ ! -s "$out" ]]; then
        echo "MISSING $name"
        VERIFY_MISSING=$((VERIFY_MISSING + 1))
    fi
    if [[ "$PAIRED" == "0" ]]; then return; fi
    VERIFY_EXPECTED=$((VERIFY_EXPECTED + 1))
    printf '%s\n' "$name-off" >> "$EXPECTED_FILE"
    if _failed_in_log "$name-off"; then
        echo "FAILED  $name-off"
        VERIFY_FAILED=$((VERIFY_FAILED + 1))
    elif [[ ! -s "$off" ]]; then
        echo "MISSING $name-off"
        VERIFY_MISSING=$((VERIFY_MISSING + 1))
    fi
}

run() {
    local scenario="$1"; shift
    local arm="$1"; shift
    local preset="$1"; shift
    local seed="$1"; shift
    local tag="$1"; shift
    local extra="$*"
    local name
    name=$(printf '%s__%s__%s__s%02d__%s' "$scenario" "$arm" "$preset" "$seed" "$tag")
    local out="$OUT/$name.json"
    local off="$OUT/$name-off.json"
    if [[ "$VERIFY" == "1" ]]; then
        _verify_cell "$name" "$out" "$off"
        return 0
    fi
    if [[ "$COUNT_ONLY" == "1" ]]; then
        EST_CELLS=$((EST_CELLS + 1))
        if [[ "$extra" == *"--hours 24"* ]]; then
            EST_LONG=$((EST_LONG + 2))
        else
            EST_SHORT=$((EST_SHORT + 2))
        fi
        return 0
    fi
    if [[ "$PAIRED" == "1" && -s "$out" ]]; then
        if [[ -s "$off" ]]; then
            echo "skip $name (exists)"
            return 0
        fi
        _claim "$LOCK/$name-off" "$off" || { echo "skip $name-off (claimed)"; return 0; }
        echo "run  $name-off"
        _off_cell "$scenario" "$arm" "$preset" "$seed" "$name" "$out" "$off" "$extra" &
        _throttle
        return 0
    fi
    if [[ "$PAIRED" == "0" && -s "$out" ]]; then
        echo "skip $name (exists)"
        return 0
    fi
    _claim "$LOCK/$name" "$out" || { echo "skip $name (claimed)"; return 0; }
    echo "run  $name"
    _cell "$scenario" "$arm" "$preset" "$seed" "$name" "$out" "$off" "$extra" &
    _throttle
}

_throttle() {
    while (( $(jobs -rp | wc -l) >= PARALLEL )); do
        wait -n || true
    done
}

_cell() {
    local scenario="$1"; local arm="$2"; local preset="$3"; local seed="$4"
    local name="$5"; local out="$6"; local off="$7"; local extra="$8"
    trap '_release "$LOCK/$name"' EXIT INT TERM
    local dirty_flag=""
    if [[ "${ALLOW_DIRTY:-0}" == "1" ]]; then
        dirty_flag="--allow-dirty"
    fi
    local status=0
    set +e
    systemd-run --user --scope -q \
        -p MemoryMax=1500M -p MemorySwapMax=512M \
        nice -n 10 bash -c \
        "cd '$ROOT' && exec '$PY' -m sfpp.bench --scenario '$scenario' --arm '$arm' --preset '$preset' --seed $seed --out '$out' $extra $SMOKE_FLAG $dirty_flag"
    status=$?
    set -e
    _release "$LOCK/$name"
    if [[ $status -ne 0 ]]; then
        printf '%s\t%s\tstatus=%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$name" "$status" \
            >> "$FAILURES"
        echo "FAIL $name (status $status; logged to $FAILURES)"
        return 0
    fi
    if [[ "$PAIRED" == "1" ]]; then
        _off_cell "$scenario" "$arm" "$preset" "$seed" "$name" "$out" "$off" "$extra"
    fi
}

_off_cell() {
    local scenario="$1"; local arm="$2"; local preset="$3"; local seed="$4"
    local name="$5"; local out="$6"; local off="$7"; local extra="$8"
    if [[ -s "$off" ]]; then echo "skip $name-off (exists)"; return 0; fi
    if ! _claim "$LOCK/$name-off" "$off"; then
        echo "skip $name-off (claimed)"
        return 0
    fi
    trap '_release "$LOCK/$name-off"' EXIT INT TERM
    local dirty_flag=""
    if [[ "${ALLOW_DIRTY:-0}" == "1" ]]; then
        dirty_flag="--allow-dirty"
    fi
    echo "run  $name-off"
    set +e
    systemd-run --user --scope -q \
        -p MemoryMax=1500M -p MemorySwapMax=512M \
        nice -n 10 bash -c \
        "cd '$ROOT' && exec '$PY' -m sfpp.bench --scenario '$scenario' --arm '$arm' --preset '$preset' --seed $seed --out '$off' $extra --baseline --roles-from '$out' $SMOKE_FLAG $dirty_flag"
    local status=$?
    set -e
    _release "$LOCK/$name-off"
    if [[ $status -ne 0 ]]; then
        printf '%s\t%s-off\tstatus=%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$name" "$status" \
            >> "$FAILURES"
        echo "FAIL $name-off (status $status; logged to $FAILURES)"
    fi
}

tier1_cells() {
    local preset="$1"; local seed="$2"
    # M13 at the production 60-minute interval, several archive targets.
    for n in 1 5 20; do
        for arm in $ARMS; do
            run T2 "$arm" "$preset" "$seed" "n$n-prod" \
                "--n $n --cadence production --behind 8 --hours 12 --preload-buckets 8"
        done
    done
    for arm in $ARMS; do
        run T6 "$arm" "$preset" "$seed" "n20-prod" \
            "--n 20 --cadence production --behind 8 --hours 12 --preload-buckets 8"
    done
    # Stage 8f x 8g, and the T7 24 h D19 pairs.
    for arm in sketch detector enum; do
        for rotation in round-robin 8f; do
            for busy in firmware 8g; do
                run T2 "$arm" "$preset" "$seed" "n20-prod-$rotation-$busy" \
                    "--n 20 --cadence production --behind 8 --hours 12 --preload-buckets 8 \
                     --advert-rotation $rotation --busy-adverts $busy --preload-buckets 8"
                run T7 "$arm" "$preset" "$seed" "24h-$rotation-$busy" \
                    "--hours 24 --cadence production --preload-buckets 8 \
                     --advert-rotation $rotation --busy-adverts $busy --preload-buckets 8"
            done
        done
    done
    for arm in $ARMS; do
        run T7 "$arm" "$preset" "$seed" "24h" "--hours 24 --preload-buckets 8"
    done
    # D18: content/time schemes, capacity sweep and absent busiest.
    for arm in sketch detector enum coded; do
        for scheme in content time; do
            run T2 "$arm" "$preset" "$seed" "n20-$scheme" "--n 20 --bucket-mode $scheme"
        done
    done
    for scheme in local content time; do
        for cap in 4 16 50; do
            run T2 enum "$preset" "$seed" "n20-$scheme-c$cap" \
                "--n 20 --bucket-mode $scheme --capacity $cap"
        done
    done
    for arm in sketch detector enum coded; do
        for scheme in local content time; do
            run T2 "$arm" "$preset" "$seed" "n20-$scheme-absent" \
                "--n 20 --bucket-mode $scheme --absent-busiest"
        done
    done
    # T17/M14 per transport.
    for arm in sketch detector enum coded; do
        for transport in dm broadcast; do
            run T17 "$arm" "$preset" "$seed" "n20-$transport" \
                "--n 20 --provide-transport $transport"
        done
    done
}

tier2_cells() {
    local preset="$1"; local seed="$2"
    for arm in $ARMS; do
        run T2 "$arm" "$preset" "$seed" "n20-bench" "--n 20 --cadence bench --behind 8"
        run T16 "$arm" "$preset" "$seed" "k5" "--k 5"
        run T7 "$arm" "$preset" "$seed" "2h" "--hours 2"
    done
    for arm in sketch detector enum coded; do
        run T2 "$arm" "$preset" "$seed" "n20-oracle" "--n 20 --coordination authority"
        run T6 "$arm" "$preset" "$seed" "n20-oracle" "--n 20 --coordination authority"
        run T16 "$arm" "$preset" "$seed" "k5-oracle" "--k 5 --coordination authority"
        run T7 "$arm" "$preset" "$seed" "2h-oracle" "--hours 2 --coordination authority"
    done
    for arm in sketch detector enum; do
        run T2 "$arm" "$preset" "$seed" "n20-salt" "--n 20 --short-id-salt per-advert"
        run T2 "$arm" "$preset" "$seed" "n20-salt-ground" \
            "--n 20 --short-id-salt per-advert --ground-collision"
    done
    for size in 16 32 64; do
        run T2 sketch "$preset" "$seed" "n20-w$size" \
            "--n 20 --bucket-mode window --window-size $size"
    done
    for arm in sketch detector enum; do
        run T2 "$arm" "$preset" "$seed" "n20-scratchoff" "--n 20 --scratch-promotion off"
        run T16 "$arm" "$preset" "$seed" "k5-scratchoff" "--k 5 --scratch-promotion off"
    done
    for arm in sketch detector enum coded; do
        for behind in 1 2 4 8; do
            run T2 "$arm" "$preset" "$seed" "n20-pb$behind" \
                "--n 20 --provide-transport broadcast --behind $behind --cadence bench"
        done
    done
}

tier1_extra_cells() {
    local preset="$1"; local seed="$2"
    for n in 1 5 20; do
        for arm in $ARMS; do
            run T2 "$arm" "$preset" "$seed" "n$n-prod" \
                "--n $n --cadence production --behind 8 --hours 12 --preload-buckets 8"
        done
    done
    for arm in $ARMS; do
        run T6 "$arm" "$preset" "$seed" "n20-prod" \
            "--n 20 --cadence production --behind 8 --hours 12 --preload-buckets 8"
    done
    for arm in sketch detector enum; do
        for rotation in round-robin 8f; do
            for busy in firmware 8g; do
                run T2 "$arm" "$preset" "$seed" "n20-prod-$rotation-$busy" \
                    "--n 20 --cadence production --behind 8 --hours 12 --preload-buckets 8 \
                     --advert-rotation $rotation --busy-adverts $busy --preload-buckets 8"
                run T7 "$arm" "$preset" "$seed" "24h-$rotation-$busy" \
                    "--hours 24 --cadence production --preload-buckets 8 \
                     --advert-rotation $rotation --busy-adverts $busy --preload-buckets 8"
            done
        done
    done
    for arm in sketch detector enum coded; do
        for transport in dm broadcast; do
            run T17 "$arm" "$preset" "$seed" "n20-$transport" \
                "--n 20 --provide-transport $transport"
        done
    done
}

calibration_cells() {
    local seed="$1"
    for arm in chain enum sketch; do
        run T2 "$arm" SHORT_FAST "$seed" "calib-n20" \
            "--n 20 --hours 0.3 --calibration --spacing 15"
        run T2 "$arm" SHORT_FAST "$seed" "calib-n5" \
            "--n 5 --hours 0.3 --calibration --spacing 15 --bucket-slots 3"
        run T17 "$arm" SHORT_FAST "$seed" "calib-n20" \
            "--n 20 --hours 0.3 --calibration --spacing 15 --provide-transport broadcast"
        run T17 "$arm" SHORT_FAST "$seed" "calib-n5" \
            "--n 5 --hours 0.3 --calibration --spacing 15 --provide-transport broadcast --bucket-slots 3"
        run T7 "$arm" SHORT_FAST "$seed" "calib-2h" \
            "--hours 2 --calibration --bench-load --bucket-slots 8"
    done
    run T2 chain SHORT_FAST "$seed" "calib-chain-n20-noscratch" \
        "--n 20 --hours 0.3 --calibration --spacing 15 --chain-scratch off"
    run T17 enum SHORT_FAST "$seed" "calib-t17-n20-dm" \
        "--n 20 --hours 0.3 --calibration --spacing 15 --provide-transport dm"
}

run_all() {
    if [[ "$TIER" == "calibration" ]]; then
        CALIB_SEEDS=${CALIB_SEEDS:-"1 2 3 4 5 6 7 8 9 10"}
        for seed in $CALIB_SEEDS; do
            calibration_cells "$seed"
        done
        return
    fi
    for preset in $PRESETS; do
        for seed in $SEEDS; do
            [[ "$TIER" == "2" ]] || tier1_cells "$preset" "$seed"
            if [[ "$TIER" == "all" ]]; then wait; fi
            [[ "$TIER" == "1" ]] || tier2_cells "$preset" "$seed"
        done
    done
    for preset in $PRESETS; do
        for seed in $EXTRA_SEEDS; do
            [[ "$TIER" == "2" ]] || tier1_extra_cells "$preset" "$seed"
        done
    done
}

_verify_run() {
    EXPECTED_FILE="$OUT/expected-$TIER.txt"
    : > "$EXPECTED_FILE"
    VERIFY=1
    VERIFY_EXPECTED=0
    VERIFY_MISSING=0
    VERIFY_FAILED=0
    run_all
    "$PY" - "$OUT" <<'PY' | while read -r line; do echo "DUPLICATE $line"; done
import glob, json, os, sys
seen = {}
for path in glob.glob(os.path.join(sys.argv[1], "*.json")):
    try:
        row = json.load(open(path, encoding="utf-8"))
    except Exception:
        continue
    key = (
        row.get("scenario"), row.get("arm"), row.get("preset"), row.get("seed"),
        row.get("n"), row.get("behind"), row.get("provide_transport"),
        row.get("bucket_mode"), row.get("advert_rotation"), row.get("busy_adverts"),
        row.get("chain_scratch"), row.get("chain_link_bytes"), row.get("calibration"),
        row.get("preload_buckets"), bool(row.get("baseline")),
    )
    seen.setdefault(key, []).append(os.path.basename(path))
for key, files in seen.items():
    if len(files) > 1:
        print(key, sorted(files))
PY
    echo "VERIFY tier=$TIER expected=$VERIFY_EXPECTED missing=$VERIFY_MISSING failed=$VERIFY_FAILED (list $EXPECTED_FILE)"
    if [[ $VERIFY_MISSING -gt 0 || $VERIFY_FAILED -gt 0 ]]; then
        VERIFY=0
        return 1
    fi
    VERIFY=0
    return 0
}

if [[ "$VERIFY" == "1" ]]; then
    _verify_run || exit 1
    exit 0
fi

# Estimate first: same loops, but run() only counts. Tier 1 comes first for every seed.
COUNT_ONLY=1
SAVED_TIER=$TIER
TIER=1
run_all
T1_SHORT=$EST_SHORT
T1_LONG=$EST_LONG
TIER=$SAVED_TIER
EST_CELLS=0
EST_SHORT=0
EST_LONG=0
run_all
COUNT_ONLY=0
T1_RUNS=$((T1_SHORT + T1_LONG))
T1_HOURS=$(
    "$PY" - "$T1_SHORT" "$T1_LONG" "$PARALLEL" "$MEAN_SHORT_S" "$MEAN_LONG_S" <<'PY'
import sys
short, long, parallel, ms, ml = map(float, sys.argv[1:])
seconds = (short * ms + long * ml) / max(1.0, parallel)
print(f"{seconds / 3600.0:.1f}")
PY
)
echo "estimate: ${EST_CELLS} cells (${EST_SHORT} short runs, ${EST_LONG} long runs incl. off)"
echo "estimate: tier1 ${T1_RUNS} runs at PARALLEL=$PARALLEL ~ ${T1_HOURS} h (short ${MEAN_SHORT_S}s, long ${MEAN_LONG_S}s)"
if [[ "$ESTIMATE_ONLY" == "1" ]]; then
    exit 0
fi

run_all
wait
_verify_run || true
RAN=$(find "$OUT" -maxdepth 1 -name '*.json' | wc -l)
FAILED=0
if [[ -s "$FAILURES" ]]; then
    FAILED=$(wc -l < "$FAILURES")
fi
echo "done: $RAN results in $OUT"
if [[ $FAILED -gt 0 ]]; then
    echo "failures: $FAILED (see $FAILURES)"
fi
if [[ "$SMOKE" == "1" ]]; then
    echo "SMOKE ran=$RAN failed=$FAILED"
    [[ $FAILED -eq 0 ]] || exit 1
fi
