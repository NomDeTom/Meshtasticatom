#!/usr/bin/env bash
# D1 arms campaign: bench scenarios T2/T6/T16/T7 for arms A/B/C/D/E, both presets, 10 seeds,
# plus the salted-ID and sliding-window variants. Each run is one memory-capped process; results
# are JSON under /home/user/Meshtasticatom-sim-results/d1-arms/.
#
# Run (do not launch it from a 6 GB shared box without reading the estimate in README):
#   bash /home/user/Meshtasticatom-wt/sim-current-reality/sfpp/run-d1-arms.sh
#
# It does not delete or overwrite an existing result; rerun with a different OUT if needed.
set -euo pipefail

ROOT=/home/user/Meshtasticatom-wt/sim-current-reality
PY=/home/user/Meshtasticatom/.venv/bin/python
OUT=/home/user/Meshtasticatom-sim-results/d1-arms
FAILURES="$OUT/failures.log"
SEEDS=${SEEDS:-"1 2 3 4 5 6 7 8 9 10"}
PRESETS=${PRESETS:-"SHORT_FAST MEDIUM_SLOW"}
ARMS=${ARMS:-"sketch detector enum chain coded"}

mkdir -p "$OUT"

run() {
    local scenario="$1"; shift
    local arm="$1"; shift
    local preset="$1"; shift
    local seed="$1"; shift
    local tag="$1"; shift
    local name
    name=$(printf '%s__%s__%s__s%02d__%s' "$scenario" "$arm" "$preset" "$seed" "$tag")
    local out="$OUT/$name.json"
    if [[ -s "$out" ]]; then
        echo "skip $name (exists)"
        return 0
    fi
    echo "run  $name"
    if ! systemd-run --user --scope -q \
        -p MemoryMax=1500M -p MemorySwapMax=512M \
        nice -n 10 bash -c \
        "cd '$ROOT' && exec '$PY' -m sfpp.bench --scenario '$scenario' --arm '$arm' --preset '$preset' --seed $seed --out '$out' $*"; then
        local status=$?
        printf '%s\t%s\tstatus=%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$name" "$status" \
            >> "$FAILURES"
        echo "FAIL $name (status $status; logged to $FAILURES)"
    fi
}

for preset in $PRESETS; do
    for seed in $SEEDS; do
        # T2: N = 1, 5, 20, all five arms.
        for n in 1 5 20; do
            for arm in $ARMS; do
                run T2 "$arm" "$preset" "$seed" "n$n" "--n $n"
            done
        done
        # T6: the convergence audit after a 20-text catch-up.
        for arm in $ARMS; do
            run T6 "$arm" "$preset" "$seed" "n20" "--n 20"
        done
        # T16: five writer-missed texts.
        for arm in $ARMS; do
            run T16 "$arm" "$preset" "$seed" "k5" "--k 5"
        done
        # T7: two hours of churn.
        for arm in $ARMS; do
            run T7 "$arm" "$preset" "$seed" "2h" "--hours 2"
        done
        # Salted short IDs, and the deliberate ground collision, on the arms that use short IDs.
        for arm in sketch detector enum; do
            run T2 "$arm" "$preset" "$seed" "n20-salt" "--n 20 --short-id-salt per-advert"
            run T2 "$arm" "$preset" "$seed" "n20-ground" "--n 20 --ground-collision"
        done
        # Sliding windows, 16/32/64, on the sketch arm (B/C detectors are bucket-based).
        for arm in sketch; do
            for size in 16 32 64; do
                run T2 "$arm" "$preset" "$seed" "n20-w$size" \
                    "--n 20 --bucket-mode window --window-size $size"
            done
        done
    done
done

echo "done: $(find "$OUT" -name '*.json' | wc -l) results in $OUT"
if [[ -s "$FAILURES" ]]; then
    echo "failures: $(wc -l < "$FAILURES") (see $FAILURES)"
fi
